"""Configuration: one shell-compatible main file plus simple list files.

  config/my_system.conf      KEY="value" lines (also sourced by the shell scripts)
  config/<name>.txt|.conf    one entry per line, '#' comments, ~ and $VARS expanded

Everything has a sensible default, so a missing file never breaks anything.
"""
import os
import shlex
import socket
from pathlib import Path

HOME = Path.home()
MS = Path(os.environ.get("MY_SYSTEM", HOME / "My_System"))
CONF = MS / "config"
REPORTS = MS / "reports"
STATE = MS / "state"
PLUGINS = MS / "plugins"

DEFAULTS = {
    "MACHINE_LABEL": socket.gethostname(),
    "DATA_DISKS": "",            # space separated mount points, e.g. "/mnt/data"
    "NET_SHARES": "",            # space separated mount points of network shares
    "BIG_FOLDER_DEST": "",       # where "Move to HDD" puts folders, e.g. /mnt/data/$USER
    "SSD_WARN_PCT": "93",
    "FAST_FILL_GB": "5",
    "HOT_C": "90",
    "AMD_SETUP": "",                 # e.g. "source /mnt/data/Apps/2025.2.1/Vivado/settings64.sh": put before AMD-tool jobs
    "SUSPEND_REMIND_H": "24",        # tell me when a job I paused has been waiting this many hours (0 = never)
    "MAX_TEMP_C": "",                # e.g. 80: keep the CPU below this — queue jobs here wait / pause above it (empty = off)
    "QUEUE_TEMP_MARGIN": "5",        # no new local jobs from MAX_TEMP_C minus this many degrees
    "QUEUE_TEMP_RESUME": "10",       # a job paused for heat continues at MAX_TEMP_C minus this many degrees
    "MIN_RUN": "60",
    "BATCH_QUIET": "300",
    "OVERLOAD_RATIO": "1.5",
    "OVERLOAD_MINUTES": "15",
    "REBOOT_HINT": "1",
    "REPORT_KEEP_DAYS": "60",
    "NTFY_SERVER": "https://ntfy.sh",
    # 1.6: pressure, fairness, safety
    "QUEUE_PSI_MEM_FULL": "10",     # % of time all tasks stalled on memory (avg 10 s) — no new jobs above this
    "QUEUE_PSI_IO_SOME": "80",      # % of time some task stalled on disk I/O — no new jobs above this
    "QUEUE_IO_PATIENCE_MIN": "60",  # after this long of disk pressure, jobs start again (slowly)
    "QUEUE_STARVE_MIN": "30",       # a job waiting this long for RAM/CPU gets room kept free for it
    "QUEUE_BACKFILL_MIN": "20",     # ... but jobs expected to finish within this many minutes may still use the room
    "QUEUE_CPU_PATIENCE_MIN": "60", # a job waiting this long for cores (with its RAM free) starts with half its cores free
    "QUEUE_STUCK_NOTIFY_H": "2",    # tell me when a job has waited this many hours, with what would let it start
    "QUEUE_PIN_CPUS": "0",          # 1 = give each job its own CPU cores (taskset)
    "AI_HEAVY_VIA_QUEUE": "1",      # AI assistants may start Vivado/Vitis/ISE only through the queue (0 = allow directly)
    "AI_PROCESS_NAMES": "claude codex gemini aider cursor-agent opencode",   # how AI assistant processes are recognised
    "XILINX_ALLOWED": "",           # e.g. "2025.2": only this AMD/Xilinx tool version (and its updates) may be used
    "QUEUE_OOM_SCORE_ADJ": "300",   # queue jobs are killed before your desktop / interactive tools if RAM runs out
    "QUEUE_SLOW_FACTOR": "2",       # tell me when a job runs this many times longer than usual
    "LOW_MEM_PCT": "5",             # urgent warning when available RAM drops below this
    "PSI_ALERT_MEM_FULL": "20",     # warning when the machine is thrashing (memory full pressure, % of time)
    "HISTORY_KEEP_DAYS": "14",      # per-minute record of load/RAM/top processes (ms replay)
    "AUDIT_KEEP_MONTHS": "12",
    "NOTIFY_LOG_MAX_MB": "5",
    "OSV_AUDIT": "1",               # weekly check of Python packages against the OSV vulnerability database
    "BACKUP_SPOT_FILES": "20",
    "BACKUP_COUNT_TOLERANCE_PCT": "10",
    "BACKUP_REPO_CHECK_DAYS": "90",
    "PHONE_REPORT_TIMES": "08:00 13:00 19:00",   # status report to the phone (ms brief); empty = only on request
    "PHONE_REQUESTS": "1",
    "PHONE_MIN_PRIO": "default",    # what else goes to the phone: default = problems and warnings; low = also successes          # 1 = answer "status" typed in the ntfy app with a status report
    # dead-man's-switch URLs (healthchecks.io or compatible, optional): PING_WATCH PING_DAILY PING_BACKUP PING_VERIFY
}


def _expand(v):
    return os.path.expandvars(os.path.expanduser(v))


_CACHE = {"key": None, "conf": None}


def _stamp():
    out = []
    for f in (CONF / "my_system.conf", CONF / "queue.conf"):
        try:
            st = f.stat()
            out.append((st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            out.append(None)
    return (str(CONF), tuple(out))


def load():
    """The settings (DEFAULTS + config files). Parsed once and kept until a file changes (mtime/size): the
    scheduler asked for them about 70 times per round."""
    key = _stamp()
    if _CACHE["key"] == key and _CACHE["conf"] is not None:
        return dict(_CACHE["conf"])
    conf = _load()
    _CACHE.update(key=key, conf=conf)
    return dict(conf)


def _load():
    conf = dict(DEFAULTS)
    lines = []
    for f in (CONF / "my_system.conf", CONF / "queue.conf"):
        try:
            lines += f.read_text().splitlines()
        except OSError:
            pass
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip().removeprefix("export ").strip()
        try:
            parts = shlex.split(v, comments=True)
            v = parts[0] if parts else ""
        except ValueError:
            v = v.strip().strip('"\'')
        conf[k] = _expand(v)
    return conf


def get(key, default=None):
    return load().get(key, default)


BAD_VALUES = {}               # key -> value that is not a number (reported by ms doctor and the daily report)


def to_num(v):
    """'93', '93.5', ' 93% ', '4G' -> float; ValueError otherwise."""
    t = str(v).strip().rstrip("%").strip()
    if t[-1:].upper() in ("G", "M", "K") and t[:-1].strip():
        t = t[:-1]
    return float(t)


def num(key, default=None):
    """A number from the config. A value that is not a number (SSD_WARN_PCT="93%" is read as 93) falls back to the
    default instead of stopping the caller, and is remembered in BAD_VALUES."""
    v = load().get(key, DEFAULTS.get(key, "0" if default is None else default))
    try:
        return to_num(v) if str(v).strip() else float(DEFAULTS.get(key, default or 0) or 0)
    except (ValueError, TypeError):
        BAD_VALUES[key] = v
        try:
            return to_num(DEFAULTS.get(key, default if default is not None else "0"))
        except (ValueError, TypeError):
            return 0.0


def words(key):
    return [w for w in load().get(key, "").split() if w]


def lst(name):
    """Entries of config/<name> (one per line), comments stripped, paths expanded."""
    f = CONF / name
    out = []
    try:
        for line in f.read_text().splitlines():
            line = line.split(" #")[0].strip()
            if line and not line.startswith("#"):
                out.append(_expand(line))
    except OSError:
        pass
    return out


def pairs(name):
    """label|path files."""
    out = []
    for e in lst(name):
        label, _, path = e.partition("|")
        if path:
            out.append((label.strip(), _expand(path.strip())))
    return out


def kv_file(path):
    out = {}
    try:
        for line in Path(path).read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip():
                out[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return out


def backup_repo():
    """Repository path: config/backup.conf REPO, else state/backup_repo (set by backup_setup)."""
    r = kv_file(CONF / "backup.conf").get("REPO", "")
    if not r:
        try:
            r = (STATE / "backup_repo").read_text().strip()
        except OSError:
            r = ""
    return _expand(r)


def backup_running():
    """True while a backup holds state/backup.lock (works for runs started by any version)."""
    import fcntl
    try:
        with open(STATE / "backup.lock") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
    except OSError:
        pass
    return False


def backup_state():
    """(state, text) with state in ok | running | first | failed | stale | off."""
    import time
    b = kv_file(STATE / "backup_status")
    last = float(b.get("last_success", 0) or 0)
    if backup_running():
        try:
            start = (STATE / "backup.lock").stat().st_mtime
            since = time.strftime("%H:%M", time.localtime(start))
        except OSError:
            since = "?"
        first = "first backup " if not last else ""
        return "running", f"{first}running (since {since})"
    if b.get("last_result"):
        res = b["last_result"]
        if res.startswith("failed"):
            return "failed", res
        if last and time.time() - last > 48 * 3600:
            return "stale", f"last success {(time.time() - last) / 86400:.0f} days ago"
        return "ok", res
    if backup_repo():
        return "first", "configured, first backup not finished yet"
    return "off", "not set up (ms backup-setup)"


def ping(name, what=""):
    """Healthchecks-style ping: PING_<NAME> url [+ /start | /fail | /<exit code>]. Never raises, never blocks long."""
    url = (load().get(f"PING_{name.upper()}") or "").strip()
    if not url.startswith(("https://", "http://")):
        return False
    if what and what not in ("ok", "0"):
        url = url.rstrip("/") + "/" + str(what)
    try:
        import urllib.request
        urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "my-system"}), timeout=10).read(64)
        return True
    except Exception:
        return False
