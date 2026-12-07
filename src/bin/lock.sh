#!/usr/bin/env bash
# Make code, rules and config root-owned and read-only (nothing running as you — including
# any AI — can change them), and (re)install the Claude Code managed policy.
# Reports and state stay writable. Undo with: ms unlock
# shellcheck source=common.sh
. "$(dirname "$(readlink -f "$0")")/common.sh"
set -e
DIRS=()
for d in bin lib plugins gui ai runlog root tests config systemd README.md; do [ -e "$MS/$d" ] && DIRS+=("$MS/$d"); done
"$PY" -c "import sys; sys.path.insert(0, '$MS/lib'); from mysys import policy; policy.write('$MS/state/managed-settings.json')"
# numbers in the config that are not numbers: locked anyway (an unlocked system is worse), but said loudly
"$PY" -I -c "
import sys; sys.path.insert(0, '$MS/lib')
from mysys import config
c = config.load()
for k, d in config.DEFAULTS.items():
    try:
        float(str(d).strip().rstrip('%'))
    except ValueError:
        continue
    if k in c and str(c[k]).strip():
        config.num(k)
for k, v in sorted(config.BAD_VALUES.items()):
    print(f'WARNING: {k}={v!r} in the config is not a number; the default is used. Fix it: ms unlock; edit; ms lock')
" || true
sudo install -d -m 755 /etc/claude-code
# a policy that is not ours (an organisation's) is kept: saved once, and put back by uninstall.sh
MSET=/etc/claude-code/managed-settings.json
if [ -f "$MSET" ] && ! grep -q "guard.py" "$MSET" && [ ! -f /etc/claude-code/managed-settings.json.before-my-system ]; then
  sudo cp -p "$MSET" /etc/claude-code/managed-settings.json.before-my-system
  echo "note: an existing Claude Code policy was saved as $MSET.before-my-system (restored by uninstall.sh)"
fi
sudo install -m 644 -o root -g root "$MS/state/managed-settings.json" "$MSET"
sudo chown -R root:root "${DIRS[@]}"
sudo chmod -R a-w,a+rX "${DIRS[@]}"
sudo chmod a+x "$MS"/bin/* "$MS"/ai/claude/hooks/guard.py "$MS"/gui/*.py
echo "locked. Claude Code policy: /etc/claude-code/managed-settings.json"
