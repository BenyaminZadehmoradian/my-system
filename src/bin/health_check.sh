#!/usr/bin/env bash
# Read-only health check. Writes $1 (default reports/<today>/health.txt), prints the summary.
# Exit 0 = all OK, 1 = warnings.
# shellcheck source=common.sh
. "$(dirname "$(readlink -f "$0")")/common.sh"
OUT="${1:-$MS/reports/$(date +%F)/health.txt}"
DAYDIR="$(dirname "$OUT")"
mkdir -p "$DAYDIR"
WARN=()
warn() { WARN+=("$1"); echo "  !! $1"; }
ok()   { echo "  ok $1"; }
info() { echo "  -- $1"; }
pyq() { "$PY" -c "import sys; sys.path.insert(0, '$MS/lib'); $1" 2>/dev/null; }
# whole number from a config value or reading: "92.5" -> 92, "93%" -> 93, "" or junk -> the default ($2)
int_or() { local v="${1%%%*}"; v="${v%%.*}"; v="${v//[^0-9-]/}"; [[ "$v" =~ ^-?[0-9]+$ ]] && echo "$v" || echo "$2"; }

{
echo "# Health — $MACHINE_LABEL — $(date '+%F %T')"

echo; echo "## Disks"
# shellcheck disable=SC2086
df -h / $DATA_DISKS $NET_SHARES 2>/dev/null
pct=$(df --output=pcent / | tail -1 | tr -dc 0-9)
pct=$(int_or "$pct" 0)
if [ "$pct" -ge "$(int_or "$SSD_WARN_PCT" 90)" ]; then warn "root disk ${pct}% full"; else ok "root disk ${pct}%"; fi
for m in $DATA_DISKS $NET_SHARES; do
  mountpoint -q "$m" && ok "$m mounted" || warn "$m NOT mounted"
done
echo "forecast: $("$PY" "$MS/bin/ms" forecast)" || true
"$PY" "$MS/bin/ms" forecast >/dev/null || warn "root disk forecast: $("$PY" "$MS/bin/ms" forecast)"

echo; echo "## Biggest folders (today)"
head -15 "$DAYDIR/sizes.txt" 2>/dev/null || info "not measured yet"

echo; echo "## Memory / swap"
free -h; swapon --show 2>/dev/null
avail=$(awk '/MemAvailable/{print int($2/1048576)}' /proc/meminfo)
total=$(awk '/MemTotal/{print int($2/1048576)}' /proc/meminfo)
avail=$(int_or "$avail" 0); total=$(int_or "$total" 0)
if [ "$avail" -lt $(( total / 10 + 1 )) ]; then warn "only ${avail} GB RAM available"; else ok "${avail} GB RAM available"; fi

echo; echo "## CPU"
t=$(pyq "from mysys import probes; print(probes.cpu_temp() or '')")
if [ -n "$t" ]; then
  t=$(int_or "$t" 0)
  if [ "$t" -ge "$(int_or "${HOT_C:-90}" 90)" ]; then warn "CPU ${t}°C"; else ok "CPU ${t}°C"; fi
fi
echo "load: $(cut -d' ' -f1-3 /proc/loadavg) on $(nproc) threads"
th_out=$("$PY" "$MS/bin/ms" thermal check 2>/dev/null)          # cooling limits lost after a reboot, too hot today
[ -n "$th_out" ] && echo "$th_out"
while IFS= read -r l; do WARN+=("${l#  !! }"); done < <(grep '^  !! ' <<< "$th_out")

echo; echo "## Services"
ign="${IGNORE_UNITS:-}"
# units whose file no longer exists (leftovers of removed software) are only noted
stale=$(systemctl --failed --no-legend --plain 2>/dev/null | awk '$2=="not-found"{print $1}')
failed=$(systemctl --failed --no-legend --plain 2>/dev/null | awk '$2!="not-found"{print $1}' | while read -r u; do
  case " $ign " in *" $u "*) ;; *) echo "$u";; esac; done)
[ -n "$failed" ] && warn "failed system units: $(echo "$failed" | tr '\n' ' ')" || ok "no failed system units"
[ -n "$stale" ] && info "leftover failed units of removed software: $(echo "$stale" | tr '\n' ' ')(clear with: sudo systemctl reset-failed)"
ufailed=$(systemctl --user --failed --no-legend --plain 2>/dev/null | awk '{print $1}')
[ -n "$ufailed" ] && warn "failed user units: $(echo "$ufailed" | tr '\n' ' ')" || ok "no failed user units"
for tmr in my-system-watch.timer my-system-daily.timer; do
  systemctl --user is-active -q "$tmr" && ok "$tmr" || warn "$tmr inactive"
done
if command -v docker >/dev/null; then
  if systemctl is-active -q docker; then
    root=$(timeout 10 docker info --format '{{.DockerRootDir}}' 2>/dev/null)
    ok "docker${root:+ (data in $root)}"
  else
    info "docker not running"
  fi
fi
[ -f /var/run/reboot-required ] && warn "reboot required ($(uname -r) running)"

echo; echo "## Hardware"
hw_out=$(pyq "from mysys import hw; hw.health_lines()")
echo "${hw_out:-  -- no hardware data}"
while IFS= read -r l; do WARN+=("${l#  !! }"); done < <(grep '^  !! ' <<< "$hw_out")

echo; echo "## Toolchains and known paths"
pyq "
import json
from mysys import config, detect
d = detect.load_state()
for l, p in d.get('tools', []) + config.pairs('paths.conf'):
    import os
    print(('  ok ' if os.path.exists(p) else '  !! MISSING ') + l + ' -> ' + p)
"

echo; echo "## Python environments"
venv_out=$(pyq "
import subprocess
from mysys import detect
for v in detect.load_state().get('venvs', []):
    py = v['path'] + '/bin/python'
    try:
        r = subprocess.run([py, '-m', 'pip', 'check'], capture_output=True, text=True, timeout=60)
        last = (r.stdout.strip().splitlines() or [''])[-1]
        state = 'ok' if r.returncode == 0 else 'issues: ' + last[:80]
    except Exception as e:
        state = 'BROKEN (' + type(e).__name__ + ')'
    print('  ' + ('ok ' if state == 'ok' else '?? ') + v['path'] + ' (' + (v.get('python') or '?') + ') ' + ('' if state == 'ok' else state))
")
echo "${venv_out:-  -- none detected}"
grep -q 'BROKEN' <<< "$venv_out" && warn "a Python environment is broken (interpreter missing)"

echo; echo "## Projects (git)"
if [ -s "$DAYDIR/git.txt" ]; then
  n=$(grep -c '^!!' "$DAYDIR/git.txt")
  grep '^!!' "$DAYDIR/git.txt" | head -15
  info "$n project(s) need attention (uncommitted / unpushed / no remote / not in backup)"
else
  info "no git projects found"
fi

echo; echo "## Watched files"
db="$MS/state/watched.sha256"
if [ -f "$db" ]; then
  while read -r sum file; do
    [ -e "$file" ] || { warn "removed: $file"; continue; }
    [ "$(sha256sum "$file" 2>/dev/null | cut -d' ' -f1)" = "$sum" ] || warn "CHANGED: $file"
  done < "$db"
  ok "fingerprints compared"
else
  info "no baseline yet (ms accept)"
fi

echo; echo "## Backup"
st="$MS/state/backup_status"
if [ -f "$st" ]; then
  ls_=$(grep -s '^last_success=' "$st" | cut -d= -f2); ls_=${ls_:-0}
  echo "last result: $(grep -s '^last_result=' "$st" | cut -d= -f2-)"
  if [ "$ls_" -gt 0 ]; then
    age=$(( ($(date +%s) - ls_) / 3600 ))
    echo "last success: $(date -d "@$ls_" '+%F %T') (${age} h ago)"
    if [ "$(int_or "$age" 9999)" -le 48 ]; then ok "backup fresh"; else warn "last successful backup ${age} h ago"; fi
  else
    warn "no successful backup yet"
  fi
  vst="$MS/state/verify_status"
  if [ -f "$vst" ]; then
    vr=$(grep -s '^last_run=' "$vst" | cut -d= -f2); vres=$(grep -s '^last_result=' "$vst" | cut -d= -f2)
    vage=$(( ($(date +%s) - ${vr:-0}) / 86400 ))
    if [ "$vres" = ok ] && [ "$(int_or "$vage" 9999)" -le 40 ]; then ok "restore test ($vage days ago)"
    else warn "restore test: $vres ($vage days ago)"; fi
  else
    info "restore test not run yet (1st of the month)"
  fi
else
  info "backup not set up (ms backup-setup)"
fi

echo; echo "## AI activity (last 24 h)"
aud="$MS/reports/ai_audit/$(date +%Y-%m).jsonl"
if [ -f "$aud" ]; then
  since=$(date -d '24 hours ago' '+%F %T')
  recent=$(awk -v s="$since" -F'"t": "' 'NF>1 && substr($2,1,19)>=s' "$aud")
  echo "tool calls: $(printf '%s' "$recent" | grep -c .), blocked: $(printf '%s' "$recent" | grep -c '"decision": "blocked"')"
else
  info "no AI activity logged"
fi

echo; echo "## Stability"
if [ -s "$MS/reports/crashes.log" ]; then
  recent=$(awk -F'\t' -v d="$(date -d '-1 day' '+%F %R')" '$1 >= d' "$MS/reports/crashes.log")
  if [ -n "$recent" ]; then while IFS=$'\t' read -r t c w; do warn "unexpected stop at $t: $c (running: $w) — ms replay '$t'"; done <<< "$recent"
  else ok "no unexpected stop in the last 24 h ($(wc -l < "$MS/reports/crashes.log") recorded in total)"; fi
else ok "no unexpected stop recorded"; fi

echo; echo "## Notifications"
[ -s "$MS/state/ntfy_topic" ] && [ ! -f "$MS/state/ntfy_off" ] && ok "phone notifications on" || info "phone notifications off"

echo; echo "## Software (ms software)"
sw_out=$(pyq "
from mysys import software as S
d = S.load()
if not d:
    print('  -- not scanned yet')
else:
    rows = S.advise(d)
    sec = [u for u in d['updates'] if u.get('security')]
    print(f'  -- {len(d[\"updates\"])} package update(s), {len(sec)} security; ' + str(sum(len(v.get('outdated') or []) for v in d['venvs'].values())) + ' Python package update(s)')
    for v, i in d['venvs'].items():
        if i.get('broken'):
            print(f'  !! Python environment broken (interpreter missing): {v}')
        elif i.get('eol'):
            print(f'  -- Python {i[\"python\"]} in {v} no longer gets security fixes')
    if d.get('restart_needed'):
        print(f'  -- {len(d[\"restart_needed\"])} program(s) still use replaced libraries (restart them)')
    for f in (S.load_audit() or {}).get('findings', [])[:10]:
        print(f'  !! {f[\"package\"]} {f[\"version\"]} has a known vulnerability ({f[\"ids\"][0]})' + (f', fixed in {f[\"fixed\"]}' if f.get('fixed') else '') + (f' — used by {\", \".join(f[\"projects\"][:3])}' if f.get('projects') else ''))
")
echo "${sw_out:-  -- no data}"
while IFS= read -r l; do WARN+=("${l#  !! }"); done < <(grep '^  !! ' <<< "$sw_out")

echo; echo "## Updates"
command -v apt >/dev/null && echo "apt upgradable: $(apt list --upgradable 2>/dev/null | grep -c upgradable)"

echo; echo "## Errors this boot (top sources)"
journalctl -b -p err --no-pager -o cat --output-fields=SYSLOG_IDENTIFIER 2>/dev/null | sort | uniq -c | sort -rn | head -8

echo; echo "## SUMMARY"
if [ ${#WARN[@]} -eq 0 ]; then echo "ALL OK"; else printf 'WARN: %s\n' "${WARN[@]}"; fi
} > "$OUT" 2>&1

sed -n '/## SUMMARY/,$p' "$OUT" | tail -n +2
grep -q '^WARN' "$OUT" && exit 1 || exit 0
