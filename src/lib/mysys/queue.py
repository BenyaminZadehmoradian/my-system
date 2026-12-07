"""my-system job queue: memory-aware scheduling of long jobs on one workstation.

  state/queue/jobs/<id>.json   one file per job (written atomically)
  state/queue/logs/<id>.log    combined stdout/stderr of the job
  state/queue/daemon.json      heartbeat of the scheduler

The scheduler (`ms q daemon`, user service my-system-queue) starts a job only when the CPU
threads and RAM it needs are free right now (live load + RAM of jobs it already started that
are still growing), suspends the newest low-priority job when RAM runs low and resumes it
later, retries failed jobs (more memory after an out-of-memory kill), honours dependencies,
priorities, preconditions, idle-only jobs, GPUs, containers and remote hosts.
Each job is executed by a small runner (`ms q _exec ID`) that records the standard run log,
samples memory/CPU, enforces the timeout and, when possible, a hard memory limit (cgroup).
"""
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import capacity, config, probes, safepath

GiB = 2**30
Q = config.STATE / "queue"
JOBS = Q / "jobs"
LOGS = Q / "logs"
DAEMON = Q / "daemon.json"
LOCK = Q / "lock"
TERMINAL = {"done", "warning", "failed", "timeout", "cancelled", "skipped", "cached"}
SUCCESS = {"done", "warning", "cached"}
ACTIVE = {"running", "suspended"}
STATES = TERMINAL | ACTIVE | {"queued", "held", "approval"}

DEFAULTS = {"mem_gb": None, "cores": None, "priority": 0, "retries": 0, "retry_on": ["oom"], "timeout_s": None,
            "nice": 10, "limit_memory": True, "gpus": 0, "preempt": False, "when_idle": False, "dep_mode": "ok"}


# ---------------------------------------------------------------- storage
def _ensure():
    for d in (JOBS, LOGS):
        d.mkdir(parents=True, exist_ok=True)


class _Lock:
    def __enter__(self):
        _ensure()
        self.f = open(LOCK, "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _path(jid):
    return JOBS / f"{int(jid)}.json"


def load(jid):
    try:
        return json.loads(_path(jid).read_text())
    except (OSError, ValueError):
        return None


def save(job):
    _ensure()
    tmp = _path(job["id"]).with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=1, default=str))
    tmp.replace(_path(job["id"]))


def update(jid, **kw):
    with _Lock():
        j = load(jid)
        if j is None:
            return None
        j.update(kw)
        save(j)
        return j


_JOB_CACHE = {}                       # file name -> (mtime_ns, size, job) for finished jobs only
_NUM = {"cores": 1.0, "mem_gb": 2.0, "priority": 0, "attempt": 1, "retries": 0, "nice": 10, "gpus": 0,
        "created": 0.0, "peak_rss": 0, "cpu_s": 0.0}


def _normalize(j, fname):
    """A job file written by hand, by an older version or cut short must not stop the scheduler (a missing 'cores'
    raised KeyError in every tick and no job started). Missing numbers get their defaults; a job that cannot run
    (no command or folder, wrong id/state) is failed with a clear reason."""
    if not isinstance(j, dict):
        return None
    try:
        jid = int(j.get("id", Path(fname).stem))
    except (TypeError, ValueError):
        return None
    j["id"] = jid
    for k, d in _NUM.items():
        v = j.get(k)
        if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            try:
                j[k] = type(d)(v) if v is not None and not isinstance(v, bool) else d
            except (TypeError, ValueError):
                j[k] = d
    if not isinstance(j.get("depends"), list):
        j["depends"] = []
    j["depends"] = [int(x) for x in j["depends"] if str(x).lstrip("-").isdigit()]
    for k in ("outputs", "temp", "require", "inputs"):
        if k in j and j[k] is not None and not isinstance(j[k], (list, dict)):   # (outputs may hold reported values)
            j[k] = [j[k]] if isinstance(j[k], str) else []
    if not isinstance(j.get("env"), dict):
        j["env"] = {}
    st = j.get("state")
    broken = None
    if not isinstance(st, str) or st not in TERMINAL | ACTIVE | {"queued", "held", "approval", "waiting"}:
        broken = f"unknown state {st!r}"
    elif st not in TERMINAL and (not isinstance(j.get("cmd"), str) or not isinstance(j.get("cwd"), str)):
        broken = "the job file has no command or folder"
    if broken:
        j.update(state="failed", reason=f"damaged job file: {broken}", ended=j.get("ended") or time.time(),
                 retried=True, pid=None)
        try:
            save(j)
        except OSError:
            pass
    return j


def all_jobs():
    """Every job, by id. Finished jobs are read once and then served from memory until their file changes: with
    over a thousand jobs kept, reading and parsing each file several times per scheduler tick (and per refresh
    of the app) took a second of CPU every few seconds."""
    _ensure()
    out, seen = [], set()
    try:
        entries = list(os.scandir(JOBS))
    except OSError:
        entries = []
    for e in entries:
        if not e.name.endswith(".json"):
            continue
        seen.add(e.name)
        try:
            st = e.stat()
            c = _JOB_CACHE.get(e.name)
            if c and c[0] == st.st_mtime_ns and c[1] == st.st_size:
                out.append(dict(c[2]))
                continue
            with open(e.path) as fh:
                j = _normalize(json.loads(fh.read()), e.name)
            if j is None:
                continue
            if j.get("state") in TERMINAL:
                _JOB_CACHE[e.name] = (st.st_mtime_ns, st.st_size, j)
                out.append(dict(j))
            else:
                _JOB_CACHE.pop(e.name, None)
                out.append(j)
        except (OSError, ValueError, AttributeError):
            continue
    if len(_JOB_CACHE) > len(seen):
        for k in [k for k in _JOB_CACHE if k not in seen]:
            _JOB_CACHE.pop(k, None)
    return sorted((j for j in out if isinstance(j, dict) and "id" in j and "state" in j), key=lambda j: j["id"])


def _next_id():
    ids = [int(p.stem) for p in JOBS.glob("*.json") if p.stem.isdigit()]
    # numbers of removed jobs whose log is still kept count too: a new job never gets an old job's log
    ids += [int(p.name.split(".")[0]) for p in LOGS.glob("*.log") if p.name.split(".")[0].isdigit()]
    seq = Q / "seq"
    try:
        last = int(seq.read_text())
    except (OSError, ValueError):
        last = 0
    n = max([last] + ids) + 1
    tmp = seq.with_suffix(".tmp")
    tmp.write_text(str(n))
    os.replace(tmp, seq)                          # never a half-written number
    return n


def parse_duration(s):
    """'90', '90s', '45m', '2h', '1d' -> seconds; None/'' -> None; 'auto' -> 'auto'."""
    if s in (None, "", 0):
        return None
    if isinstance(s, (int, float)):
        return int(s)
    s = str(s).strip().lower()
    if s == "auto":
        return "auto"
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", s)
    if not m:
        raise ValueError(f"bad duration {s!r} (use 90s, 45m, 2h, 1d)")
    return int(float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)])


SETUP_WORDS = {"source", ".", "cd", "export", "set", "module", "ulimit", "umask", "conda", "unset", "pushd"}

# ---------------------------------------------------------------- command checks and AMD set-up
AMD_RX = re.compile(r"(?<![\w-])(vivado|vitis_hls|vitis-run|v\+\+|xsim|xelab|xvlog|xvhdl|xsc|vivado_hls|bootgen|updatemem)(?![\w-])"
                    r"|XILINX_(VIVADO|VITIS|HLS)")
FILE_FLAGS = {"-source", "-f", "--tcl", "-tclbatch", "--source"}
INTERPRETERS = {"bash", "sh", "python", "python3", "tclsh", "perl", "source", ".", "make"}


def _segments(cmd):
    return [x for x in re.split(r"&&|\|\||;|\||\n", cmd or "") if x.strip()]


def _words(seg):
    try:
        w = shlex.split(seg)
    except ValueError:
        w = seg.split()
    while w and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", w[0]):     # VAR=value prefix
        w = w[1:]
    return w


def referenced_files(cmd):
    """Files a command line needs to exist: the script given to bash/sh/python/tclsh/source, ./script, and the file
    after -source / -f / --tcl / -tclbatch (Vivado, vitis_hls, vitis-run, xsim). `make` -> its Makefile.
    Quote-aware (cmdparse): the text after bash -c / python -c is code, not a file name, and a `cd sub` earlier on the
    line makes the later files relative to sub."""
    from . import cmdparse
    base = "/__job__"
    out = []
    for cm in cmdparse.commands(cmd or "", base):
        w = cm.argv
        if not w:
            continue
        prog = w[0]
        rel = "" if cm.cwd in (None, base) else os.path.relpath(cm.cwd, base) if cm.cwd.startswith(base) else None
        found = []
        code = any(re.fullmatch(r"-[a-zA-Z]*[ce]", x) or x in ("-m", "--command", "--eval") for x in w[1:])
        if prog == "make":
            if "-f" not in w and "-C" not in w:
                found.append("Makefile")
        elif prog in INTERPRETERS and not code:
            args = [x for x in w[1:] if not x.startswith("-")]
            if args and prog not in ("python", "python3") or (args and args[0].endswith(".py")):
                found.append(args[0])
        elif prog.startswith("./"):
            found.append(prog)
        if prog != "make":
            for k, x in enumerate(w[:-1]):
                if x in FILE_FLAGS:
                    found.append(w[k + 1])
        for f in found:
            if rel is None:
                continue                                  # after cd to an absolute or unknown folder: not checked
            out.append(f if not rel or rel == "." or os.path.isabs(f) else os.path.normpath(os.path.join(rel, f)))
    return [f for f in dict.fromkeys(out) if f and not any(c in f for c in "$`*?{}")]


CD_RX = re.compile(r"^\s*cd\s+(\"[^\"]+\"|'[^']+'|[^\s;&|]+)\s*&&\s*(.+)$", re.S)


def leading_cd(cmd, cwd):
    """'cd /abs/dir && rest' (also inside bash -c '...') -> ('rest', '/abs/dir'): the job then runs in that folder,
    so its files, the checks before queueing and a server run all use the right folder. Otherwise unchanged."""
    c = (cmd or "").strip()
    try:
        w = shlex.split(c)
    except ValueError:
        w = []
    if len(w) == 3 and w[0] in ("bash", "sh") and w[1] == "-c":   # bash -c 'cd X && ...'
        c = w[2].strip()
    m = CD_RX.match(c)
    if not m:
        return cmd, cwd
    d = m.group(1).strip("'\"")
    d = os.path.expanduser(d)
    d = d if os.path.isabs(d) else os.path.join(cwd, d)
    if not os.path.isdir(d) or "$" in d or "`" in d:
        return cmd, cwd
    return m.group(2).strip(), os.path.normpath(d)


def preflight(cmd, cwd):
    """Problems that would make the job fail or leave its files in the wrong place, before it is queued."""
    probs = []
    c = os.path.realpath(cwd)
    home = os.path.realpath(os.path.expanduser("~"))
    ms = os.path.realpath(str(config.MS))
    if c == home:
        probs.append("it would run in your home folder (its output files land there): cd to the project folder first")
    elif c == ms or c.startswith(ms + "/"):
        probs.append("it would run inside ~/My_System: cd to the project folder first")
    elif os.path.isfile(os.path.join(c, "install.sh")) and os.path.isdir(os.path.join(c, "src", "lib", "mysys")):
        probs.append("it would run inside the my-system source folder: cd to the project folder first")
    for f in referenced_files(cmd):
        p = os.path.expanduser(f)
        if not os.path.exists(p if os.path.isabs(p) else os.path.join(cwd, p)):
            probs.append(f"{f} does not exist" + ("" if os.path.isabs(p) else f" in {cwd}"))
    return probs


def needs_amd(cmd, cwd, max_bytes=262144):
    """Does the job use AMD tools — in its command line, or in the script / Makefile it runs?"""
    if AMD_RX.search(cmd or ""):
        return True
    for f in referenced_files(cmd):
        p = os.path.expanduser(f)
        p = p if os.path.isabs(p) else os.path.join(cwd, p)
        try:
            with open(p, "rb") as fh:
                if AMD_RX.search(fh.read(max_bytes).decode(errors="replace")):
                    return True
        except OSError:
            pass
    return False


def amd_setup(cmd, cwd):
    """AMD_SETUP (my_system.conf) put in front of a job that uses AMD tools and does not set them up itself."""
    setup = (config.get("AMD_SETUP") or "").strip()
    if not setup or "settings64" in (cmd or "") or not needs_amd(cmd, cwd):
        return cmd
    return f"{setup} && {cmd}"


def _default_name(cmd, tool=None):
    """A job's name when none is given: the detected tool, else the first program that is not set-up
    ('source settings64.sh && vivado ...' is 'vivado', not 'source')."""
    if tool:
        return tool
    for seg in re.split(r"&&|\|\||;|\n", cmd or ""):
        try:
            words = shlex.split(seg)
        except ValueError:
            words = seg.split()
        words = [w for w in words if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", w)]   # VAR=value
        if words and words[0] not in SETUP_WORDS:
            return Path(words[0]).name or "job"
    return "job"


def guess_tool(cmd):
    from . import plugins
    try:
        argv = shlex.split(cmd)
    except ValueError:
        argv = cmd.split()
    for i in range(len(argv)):
        plug, tool = plugins.match(argv[i:])
        if plug:
            return tool
    return None


def parse_when(s, now=None):
    """'16:00', '+2h', '2026-11-01 08:00', epoch -> epoch seconds."""
    if s in (None, ""):
        return None
    if isinstance(s, (int, float)):
        return float(s)
    now = now or time.time()
    s = str(s).strip()
    if s.startswith("+"):
        return now + parse_duration(s[1:])
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        lt = time.localtime(now)
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, int(m.group(1)), int(m.group(2)), 0, 0, 0, -1))
        return t if t > now else t + 86400
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except ValueError:
            pass
    raise ValueError(f"bad time {s!r} (use 16:00, +2h or 2026-11-01 08:00)")


def resolve_timeout(val, prof):
    """seconds | 'auto' (3x usual) | 'N%' of the tool's usual duration -> seconds or None."""
    if val in (None, "", 0):
        return None
    if isinstance(val, str) and val.strip().endswith("%"):
        m = capacity.typical_minutes(prof)
        return int(max(600, float(val.strip()[:-1]) / 100 * m * 60)) if m else None
    v = parse_duration(val) if isinstance(val, str) else val
    if v == "auto":
        m = capacity.typical_minutes(prof)
        return int(max(1800, 3 * m * 60)) if m else None
    return v


def submit(cmd, cwd=None, name=None, **opt):
    """Add a job; returns it. `cmd` is a shell command line."""
    cwd = os.path.abspath(os.path.expanduser(cwd or os.getcwd()))
    c2, d2 = leading_cd(cmd, cwd)
    if (c2, d2) != (cmd, cwd):                         # cd X && ...: the job's folder is X
        opt.setdefault("cmd_typed", cmd)
        cmd, cwd = c2, d2
    tool = opt.pop("tool", None) or guess_tool(cmd)
    if opt.pop("auto_setup", True):                  # AMD_SETUP: Vivado/Vitis jobs need no "source settings64.sh &&"
        full = amd_setup(cmd, cwd)
        if full != cmd:
            opt.setdefault("cmd_typed", cmd)
            cmd = full
    prof = capacity.profiles().get(tool or "", {})
    j = dict(DEFAULTS)
    j.update({k: v for k, v in opt.items() if v is not None})
    if j.get("remote") == "auto":          # may run on a remote server when this machine is busy
        j["remote"], j["remote_ok"] = None, True
    elif j.get("remote") in ("here", "local"):   # never on a server, even with offload = prefer
        j["remote"], j["remote_never"] = None, True
    if j.get("mem_gb") is None:
        j["mem_gb"] = prof.get("peak_gb", 2.0)
    if j.get("cores") is None:
        j["cores"] = prof.get("cores") or 1.0
    # a job that uses a program listed in the server's missing_tools (for example a simulator that must be the
    # version on this machine) runs here even when it was sent to the server explicitly (--on NAME)
    if j.get("remote") not in (None, "", "here", "local", "auto") and not j.get("probe"):
        try:
            from . import remote as _rm
            r_ = _rm.get(j["remote"])
            miss = set((r_.get("missing_tools") or "").split())
            if miss and _rm._uses(dict(j, cmd=cmd, cwd=cwd, tool=tool), miss):
                used = sorted(m for m in miss if _rm._uses(dict(j, cmd=cmd, cwd=cwd, tool=tool), {m}))
                j.update(remote=None, remote_never=True,
                         start_note=f"kept here: it uses {', '.join(used)}, which must run on this machine "
                                    f"(missing_tools of {r_['name']})")
        except Exception:
            pass
    # never ask for more than the machine has (Nextflow resourceLimits)
    for_server = j.get("remote") not in (None, "", "here", "local", "auto")
    total = probes.meminfo().get("MemTotal", 0)
    if total and not for_server:         # a job for a server may ask for more than this machine has
        cap_gb = (total - capacity.reserve_bytes(total)) / GiB
        if float(j["mem_gb"]) > cap_gb:
            j["mem_gb"], j["clamped"] = round(cap_gb, 1), True
    if not for_server:
        j["cores"] = min(float(j["cores"]), float(probes.threads()))
    j["timeout_s"] = resolve_timeout(j.get("timeout_s"), prof)
    if isinstance(j.get("idle_timeout_s"), str):
        j["idle_timeout_s"] = parse_duration(j["idle_timeout_s"])
    for k in ("begin", "deadline"):
        if j.get(k) is not None:
            j[k] = parse_when(j[k])
    nm = re.sub(r"[^A-Za-z0-9_.+-]", "_", name or _default_name(cmd, tool))[:60]
    with _Lock():
        # collapse: a newer request with the same key replaces older ones that have not started
        if j.get("collapse_key"):
            for old in all_jobs():
                if old.get("collapse_key") == j["collapse_key"] and old["state"] in ("queued", "held") and not (
                        (os.environ.get("CLAUDECODE") or os.environ.get("MS_BY_AI") or j.get("submitted_by") == "ai")
                        and old.get("submitted_by") != "ai"):        # an assistant never replaces the user's job
                    old.update(state="cancelled", reason="replaced by a newer request", ended=time.time())
                    save(old)
        jid = _next_id()
        state = opt.get("state") or ("approval" if j.get("approval") else "queued")
        j.update({"id": jid, "name": nm, "cmd": cmd, "cwd": cwd, "tool": tool, "state": state,
                  "created": time.time(), "attempt": 1, "started": None, "ended": None, "rc": None, "reason": "",
                  "pid": None, "peak_rss": 0, "cpu_s": 0.0, "env": opt.get("env") or {},
                  "depends": [int(x) for x in (opt.get("depends") or [])], "user": os.environ.get("USER", "")})
        if os.environ.get("CLAUDECODE") or os.environ.get("MS_BY_AI"):     # added by an AI coding session
            j.setdefault("submitted_by", "ai")
        refuse = safepath.check_patterns(j.get("outputs"), "outputs") + safepath.check_patterns(j.get("temp"), "temp")
        if j.get("host") and not HOST_RX.match(str(j["host"])):
            refuse.append(f"invalid host {j['host']!r} (a host name or user@host, not an ssh option)")
        if j.get("container") and not IMAGE_RX.match(str(j["container"])):
            refuse.append(f"invalid container image {j['container']!r}")
        if j.get("submitted_by") == "ai":     # an assistant's jobs never go ahead of the user's or leave the queue's control
            j["priority"] = min(int(j.get("priority") or 0), 0)
            j["preempt"] = False
            if j.get("host"):
                refuse.append("an AI assistant may not run a job on another host (--host); servers are chosen by the queue")
            if j.get("container"):
                refuse.append("an AI assistant may not run a job in a container (--container)")
            if str(config.get("AI_JOBS_NEED_APPROVAL") or "0") == "1" and state == "queued":
                state = "approval"
                j.update(state=state, approval="added by an AI assistant (AI_JOBS_NEED_APPROVAL = 1)")
        if refuse:
            j.update(state="failed", reason="refused: " + "; ".join(refuse), ended=time.time(), retried=True)
        if j["state"] == "approval":
            j["reason"] = f"waiting for your approval: {j['approval']}"
        try:                                    # XILINX_ALLOWED: refused at once, not after waiting in the queue
            from . import versions
            bad = versions.check_text(cmd, cwd)
        except Exception:
            bad = None
        if bad and j["state"] != "failed":
            j.update(state="failed", reason=versions.message(bad, cwd), ended=time.time(), retried=True)
        save(j)
    if j["state"] == "approval":
        try:
            subprocess.Popen([str(config.MS / "bin" / "notify.sh"), f"Approval needed: {nm}",
                              f"#{jid} {j['approval']} — approve with: ms q approve {jid}", "high", "raising_hand"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
    return j


def runtime(j):
    if not j.get("started"):
        return 0
    return (j.get("ended") or time.time()) - j["started"]


# ---------------------------------------------------------------- process helpers
def pid_info(pid):
    """(pid, rss bytes, cpu ticks) of one process, or None."""
    try:
        st = Path(f"/proc/{pid}/stat").read_text()
        f = st[st.rfind(")") + 2:].split()
        return (int(pid), int(f[21]) * os.sysconf("SC_PAGE_SIZE"), int(f[11]) + int(f[12]))
    except (OSError, ValueError, IndexError):
        return None


def _session_procs(sid):
    out = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            st = (p / "stat").read_text()
            f = st[st.rfind(")") + 2:].split()
            if int(f[3]) == sid:            # session id
                out.append((int(p.name), int(f[21]) * os.sysconf("SC_PAGE_SIZE"), int(f[11]) + int(f[12])))
        except (OSError, ValueError, IndexError):
            continue
    return out


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def proc_start(pid):
    """Start time of a process (clock ticks since boot, /proc/PID/stat field 22), or None."""
    try:
        st = Path(f"/proc/{int(pid)}/stat").read_text()
        return int(st[st.rfind(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def proc_tag(pid):
    """What identifies this process beyond its number: the boot and its start time (a PID is reused later)."""
    return {"boot_id": boot_id(), "pid_start": proc_start(pid)}


def _same_proc(pid, j):
    """Is `pid` still the process the job recorded (not a new process that got the same number)?"""
    if not j:
        return True
    if j.get("boot_id") and j["boot_id"] != boot_id():
        return False                            # recorded before a reboot: that process is gone
    want = j.get("pid_start")
    return want is None or proc_start(pid) == want


def _alive(pid, j=None):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        st = Path(f"/proc/{pid}/stat").read_text()
        return st[st.rfind(")") + 2] != "Z" and _same_proc(pid, j)
    except (OSError, IndexError):
        return False


def signal_job(j, sig):
    """Send `sig` to the job's whole process session (the runner is the session leader)."""
    sid = j.get("sid") or j.get("pid")
    if not sid:
        return False
    if j.get("pid") and not _same_proc(j["pid"], j):
        return False                            # the runner is gone and its number belongs to someone else now
    sent = False
    for pid, _, _ in _session_procs(sid):
        if pid == j.get("pid") and sig != signal.SIGKILL:
            continue                          # the runner stays: it finishes the job's log and cleans up (e.g. scancel)
        try:
            os.kill(pid, sig)
            sent = True
        except OSError:
            pass
    return sent


def job_rss(j):
    sid = j.get("sid") or j.get("pid")
    return sum(r for _, r, _ in _session_procs(sid)) if sid else 0


# ---------------------------------------------------------------- preconditions
_REQ = {}                  # (command, folder) -> {"p": Popen, "t": started, "rc": exit code, "done": time}


def _require_cmd(arg, cwd, wait=False):
    """Run a 'cmd ...' precondition without blocking the scheduler: it starts in the background and its result is
    used (and kept for REQUIRE_CMD_CACHE_S seconds, default 30) once it has finished. Returns True/False, or None
    while it still runs."""
    key = (arg, cwd)
    now = time.time()
    e = _REQ.get(key)
    ttl = float(config.num("REQUIRE_CMD_CACHE_S") or 30)
    if e and e.get("rc") is not None and now - e["done"] < ttl:
        return e["rc"] == 0
    if e and e.get("p") is not None:
        rc = e["p"].poll()
        if rc is None and now - e["t"] > 60:
            try:
                os.killpg(e["p"].pid, signal.SIGKILL)
            except OSError:
                pass
            rc = -9
        if rc is None and not wait:
            return None
        if rc is None:
            try:
                rc = e["p"].wait(timeout=max(1, 60 - (now - e["t"])))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(e["p"].pid, signal.SIGKILL)
                except OSError:
                    pass
                rc = -9
        _REQ[key] = {"p": None, "rc": rc, "done": time.time()}
        return rc == 0
    try:
        p = subprocess.Popen(arg, shell=True, cwd=cwd if os.path.isdir(cwd) else None, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        _REQ[key] = {"p": None, "rc": 127, "done": now}
        return False
    _REQ[key] = {"p": p, "t": now, "rc": None}
    if len(_REQ) > 500:                              # forget old results
        for k in [k for k, v in _REQ.items() if v.get("p") is None and now - v.get("done", now) > ttl][:250]:
            _REQ.pop(k, None)
    return _require_cmd(arg, cwd, wait) if wait else None


def check_require(req, cwd, wait=False):
    """(ok, reason). Forms: 'mounted PATH', 'exists PATH', 'free_gb PATH N', 'cmd SHELL'."""
    for r in req or []:
        kind, _, arg = str(r).strip().partition(" ")
        arg = os.path.expanduser(arg.strip())
        if kind == "mounted":
            if not os.path.ismount(arg):
                return False, f"{arg} is not mounted"
        elif kind == "exists":
            p = arg if os.path.isabs(arg) else os.path.join(cwd, arg)
            if not glob.glob(p):
                return False, f"{arg} does not exist"
        elif kind == "free_gb":
            path, _, n = arg.rpartition(" ")
            d = probes.disk(path) or probes.disk(os.path.dirname(path) or "/")
            try:
                if d and d[1] < float(n) * GiB:
                    return False, f"less than {n} GB free on {path}"
            except ValueError:
                return False, f"bad require: {r}"
        elif kind == "cmd":
            r_ = _require_cmd(arg, cwd, wait)
            if r_ is None:
                return False, f"checking: {arg}"
            if not r_:
                return False, f"check failed: {arg}"
        else:
            return False, f"unknown require: {r}"
    return True, ""


# ---------------------------------------------------------------- GPUs (only when nvidia-smi works)
def free_gpus():
    if not shutil.which("nvidia-smi"):
        return []
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=index,memory.used,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, errors="replace", timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    res = []
    for line in out.splitlines():
        try:
            i, used, tot = [x.strip() for x in line.split(",")]
            if float(used) / max(1.0, float(tot)) < 0.1:
                res.append(int(i))
        except ValueError:
            continue
    return res


# ---------------------------------------------------------------- the runner (one per job)
HOST_RX = re.compile(r"^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.:-]*$")
IMAGE_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:@-]*$")


def build_command(j):
    """argv that runs the job's command with nice, memory limit, container or remote host."""
    if j.get("remote"):                    # Slurm cluster: a small local process uploads, follows and downloads
        return [sys.executable, str(config.MS / "bin" / "ms"), "remote", "_run", str(j["id"])]
    cmd = j["cmd"]
    if j.get("container"):
        if not IMAGE_RX.match(str(j["container"])):
            raise ValueError(f"invalid container image {j['container']!r}")
        uid, gid = os.getuid(), os.getgid()
        mem = f"--memory={int(float(j['mem_gb']) * 1.25 * 1024)}m" if j.get("limit_memory") else ""
        cmd = (f"docker run --rm --init -u {uid}:{gid} -v {shlex.quote(j['cwd'])}:{shlex.quote(j['cwd'])} "
               f"-w {shlex.quote(j['cwd'])} {mem} {shlex.quote(j['container'])} bash -c {shlex.quote(j['cmd'])}")
    if j.get("host"):
        envs = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in (j.get("env") or {}).items())
        remote = "cd " + shlex.quote(j["cwd"]) + " && " + (envs + " " if envs else "") + cmd
        if not HOST_RX.match(str(j["host"])):         # never an ssh option (-oProxyCommand=...)
            raise ValueError(f"invalid host {j['host']!r}")
        cmd = "ssh -o BatchMode=yes -- " + shlex.quote(j["host"]) + " " + shlex.quote(remote)
    argv = ["nice", "-n", str(int(j.get("nice", 10)))] if j.get("nice") else []
    if j.get("cpus") and shutil.which("taskset") and not j.get("host") and not j.get("container"):
        argv += ["taskset", "-c", ",".join(map(str, j["cpus"]))]
    argv += ["/bin/bash", "-c", cmd]
    if j.get("limit_memory") and not j.get("container") and not j.get("host") and cgroup_ok():
        lim = f"{max(1, int(float(j['mem_gb']) * 1.25 * 1024))}M"
        argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=msq-{j['id']}-{j['attempt']}",
                "-p", f"MemoryMax={lim}", "-p", "MemorySwapMax=0"] + argv
    return argv


def allow_swap(j, on):
    """Jobs run with MemorySwapMax=0 (a job that swaps slows the whole machine). While the queue has paused a job
    because RAM ran low, its scope may use swap, so the kernel can move the stopped job's memory out and the RAM is
    really freed (a stopped process otherwise keeps every page). Without swap on the machine this changes nothing."""
    if not j.get("limit_memory", True) or j.get("container") or j.get("host") or j.get("remote") or not cgroup_ok():
        return False
    unit = f"msq-{j['id']}-{j.get('attempt', 1)}.scope"
    try:
        return subprocess.run(["systemctl", "--user", "set-property", "--runtime", unit,
                               f"MemorySwapMax={'infinity' if on else '0'}"],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def cgroup_ok():
    """Can we put a job in its own memory-limited scope? (checked once, remembered for a day)"""
    if os.environ.get("MS_NO_CGROUP") == "1" or not shutil.which("systemd-run"):
        return False
    f = Q / "cgroup_ok"
    try:
        if time.time() - f.stat().st_mtime < 86400:
            return f.read_text().strip() == "1"
    except OSError:
        pass
    try:
        ok = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", "MemoryMax=64M", "true"],
                            capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    try:
        f.write_text("1" if ok else "0")
    except OSError:
        pass
    return ok


def provenance(j):
    """What exactly ran: tool binary and version string, input file fingerprints, environment."""
    p = {"host": socket.gethostname(), "attempt": j["attempt"], "queue_id": j["id"], "mem_gb": j["mem_gb"],
         "cores": j["cores"], "kernel": os.uname().release}
    try:
        exe = shlex.split(j["cmd"])[0]
    except (ValueError, IndexError):
        exe = ""
    w = shutil.which(exe, path=(j.get("env") or {}).get("PATH") or os.environ.get("PATH")) if exe else None
    if w:
        p["tool_path"] = os.path.realpath(w)
        m = re.search(r"/(\d{4}\.\d(?:\.\d)?)/", p["tool_path"])
        if m:
            p["tool_version"] = m.group(1)
    fp = {}
    for pat in j.get("inputs") or []:
        for f in sorted(glob.glob(os.path.join(j["cwd"], pat), recursive=True))[:200]:
            try:
                st = os.stat(f)
                fp[os.path.relpath(f, j["cwd"])] = f"{st.st_size}:{int(st.st_mtime)}"
            except OSError:
                pass
    if fp:
        p["inputs"] = fp
    keep = ("XILINX_VIVADO", "XILINX_VITIS", "XILINX_HLS", "LM_LICENSE_FILE", "XILINXD_LICENSE_FILE", "PATH",
            "OMP_NUM_THREADS", "PYTHONPATH", "VIRTUAL_ENV", "CONDA_PREFIX")
    env = dict(os.environ, **(j.get("env") or {}))
    p["env"] = {k: env[k][:300] for k in keep if k in env}
    return p


def execute(jid):
    from . import jobrun
    return jobrun.execute(jid)


def _cgroup_oom(j):
    for f in glob.glob(f"/sys/fs/cgroup/user.slice/**/msq-{j['id']}-{j['attempt']}.scope/memory.events", recursive=True):
        try:
            for line in open(f):
                if line.startswith("oom_kill ") and int(line.split()[1]) > 0:
                    return True
        except (OSError, ValueError):
            pass
    return False


# ---------------------------------------------------------------- incremental / resume markers
def key_parts(j):
    """Hashes of what makes a job "the same": command, parameters, inputs (by mode), software."""
    import hashlib

    def h(x):
        return hashlib.sha256(x.encode()).hexdigest()[:16]
    mode = j.get("cache_mode", "standard")          # standard: size+mtime, lenient: size, deep: content
    inp = []
    for pat in sorted(j.get("inputs") or []):
        for f in sorted(glob.glob(os.path.join(j["cwd"], pat), recursive=True)):
            try:
                st = os.stat(f)
                rel = os.path.relpath(f, j["cwd"])
                if mode == "deep" and os.path.isfile(f):
                    from . import lineage
                    inp.append(f"{rel}:{lineage.fingerprint(f)}")
                elif mode == "lenient":
                    inp.append(f"{rel}:{st.st_size}")
                else:
                    inp.append(f"{rel}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                pass
    tool = ""
    try:
        exe = shutil.which(shlex.split(j["cmd"])[0])
        tool = os.path.realpath(exe) if exe else ""
    except (ValueError, IndexError):
        pass
    return {"cmd": h(j["cmd"]), "params": h(json.dumps(j.get("params") or {}, sort_keys=True, default=str)),
            "inputs": h("\n".join(inp)), "software": h(tool), "inputs_list": inp[:200]}


def job_key(j, parts=None):
    import hashlib
    parts = parts or key_parts(j)
    use = j.get("rerun_on") or ["cmd", "params", "inputs"]
    return hashlib.sha256("|".join(parts[k] for k in sorted(use) if k in parts).encode()).hexdigest()[:20]


def why_rerun(j):
    """Explain whether a job is up to date, and if not, what changed (Snakemake --list-changes / Nextflow -dump-hashes)."""
    try:
        e = json.loads(_marker(j).read_text()).get(j.get("step_key") or j["name"])
    except (OSError, ValueError):
        e = None
    if not e:
        return ["never finished successfully here"]
    cur = key_parts(j)
    old = e.get("parts") or {}
    out = [f"{k} changed" for k in ("cmd", "params", "inputs", "software")
           if k in (j.get("rerun_on") or ["cmd", "params", "inputs"]) and old.get(k) and old.get(k) != cur[k]]
    if "inputs" in [x.split()[0] for x in out]:
        before = set(old.get("inputs_list") or [])
        after = set(cur["inputs_list"])
        out += [f"  input changed: {x.split(':')[0]}" for x in sorted(after - before)][:20]
    missing = [p for p in j.get("outputs") or [] if not glob.glob(os.path.join(j["cwd"], p))]
    out += [f"output missing: {p}" for p in missing]
    return out


def _marker(j):
    return Path(j["cwd"]) / ".msq_done.json"


def mark_done(j):
    try:
        m = json.loads(_marker(j).read_text())
    except (OSError, ValueError):
        m = {}
    parts = key_parts(j)
    m[j.get("step_key") or j["name"]] = {"key": job_key(j, parts), "t": int(time.time()), "parts": parts,
                                         "job": j.get("id")}
    try:
        _marker(j).write_text(json.dumps(m, indent=1))
    except OSError:
        pass


def up_to_date(j):
    """True when this exact job (same command, parameters and inputs) already succeeded and its outputs exist."""
    try:
        m = json.loads(_marker(j).read_text())
    except (OSError, ValueError):
        return False
    e = m.get(j.get("step_key") or j["name"])
    if not e or e.get("key") != job_key(j):
        return False
    for pat in j.get("outputs") or []:
        if not glob.glob(os.path.join(j["cwd"], pat)):
            return False
    return True


# ---------------------------------------------------------------- scheduler
def _launch(j, gpu_ids=None, keep_start=False):
    upd = {"state": "running", "started": (j.get("started") if keep_start else None) or time.time(), "reason": "",
           "gpu_ids": gpu_ids}
    update(j["id"], **upd)
    devnull = open(os.devnull, "w")
    p = subprocess.Popen([sys.executable, str(config.MS / "bin" / "ms"), "q", "_exec", str(j["id"])],
                         stdin=subprocess.DEVNULL, stdout=devnull, stderr=devnull, start_new_session=True,
                         env=dict(os.environ, MY_SYSTEM=str(config.MS)))
    update(j["id"], pid=p.pid, sid=p.pid, **proc_tag(p.pid))
    return p.pid


FALLBACK_BURST = 8                     # this many server-side failures within 10 minutes pause sending for an hour
# exit codes of the link to the server, not of the job's own command: 3 upload, 4 sbatch, 5 no results came back,
# 90-92 the node could not prepare the job (remote.EARLY_EXIT), 126/127 program not found or not runnable there
SERVER_SIDE_RC = {3, 4, 5, 90, 91, 92, 93, 126, 127}


def server_side_failure(j):
    """True when a job sent to a server failed because of the server or the way there, not its own command."""
    if j.get("rc") in SERVER_SIDE_RC:
        return True
    d = j.get("diagnosis") or {}
    txt = " ".join(str(x or "") for x in (j.get("reason"), j.get("last_line"), d.get("name"), d.get("line")))
    return bool(re.search(r"command not found|No such file or directory|Missing file|not installed|"
                          r"cannot open shared object|license", txt, re.I))


# ---------------------------------------------------------------- 1.6 helpers: pressure, groups, fairness, pinning
def temp_limits():
    """(limit, start_below, resume_below) in °C from MAX_TEMP_C, or None when off."""
    try:
        lim = config.num("MAX_TEMP_C")
    except (TypeError, ValueError):
        lim = 0
    if lim <= 0:
        return None
    m = float(config.num("QUEUE_TEMP_MARGIN") or 5)
    r = float(config.num("QUEUE_TEMP_RESUME") or 10)
    return lim, lim - m, lim - max(r, m)


def temp_block(t=None):
    """Reason not to start a job HERE because the CPU is (nearly) too hot, or ''. Jobs for servers still go."""
    tl = temp_limits()
    if not tl:
        return ""
    t = probes.cpu_temp() if t is None else t
    if t is not None and t >= tl[1]:
        return f"waiting: CPU at {t:.0f}°C (kept below {tl[0]:.0f}°C, MAX_TEMP_C)"
    return ""


def pressure_block(cap, io_since=None, now=None):
    """Reason not to start anything now (kernel pressure stall information), or ''. Only sustained pressure counts
    (10-second and 1-minute averages). Disk pressure caused by your own runs can last for hours: after
    QUEUE_IO_PATIENCE_MIN of it, jobs start again (slowly, see QUEUE_START_DELAY)."""
    mf = float(config.num("QUEUE_PSI_MEM_FULL"))
    io = float(config.num("QUEUE_PSI_IO_SOME"))
    if mf > 0 and cap.get("psi_mem_full", 0) >= mf and cap.get("psi_mem_full60", mf) >= mf / 2:
        return f"waiting: the machine is short of memory (stalled {cap['psi_mem_full']:.0f}% of the time)"
    if io > 0 and cap.get("psi_io_some60", cap.get("psi_io_some", 0)) >= io and cap.get("psi_io_some", 0) >= io / 2:
        pat = float(config.num("QUEUE_IO_PATIENCE_MIN")) * 60
        if not (pat and io_since and (now or time.time()) - io_since >= pat):
            return f"waiting: the disks are overloaded (I/O stalls {cap['psi_io_some60']:.0f}% of the time)"
    return ""


def groups():
    """config/groups.conf: 'NAME LIMIT' per line — at most LIMIT jobs of that group run at once (pueue groups)."""
    out = {}
    for line in config.lst("groups.conf"):
        parts = line.split()
        if len(parts) >= 2:
            try:
                out[parts[0]] = max(0, int(parts[1]))
            except ValueError:
                pass
    return out


def _wait_start(j):
    return max(j.get("created") or 0, j.get("not_before") or 0, j.get("begin") or 0, j.get("released_at") or 0)


_DUR = {}


def _durations():
    """Index of successful run durations by (name, folder) and (flow, step); rebuilt at most once a minute."""
    if time.time() - _DUR.get("t", 0) < 60:
        return _DUR
    by_name, by_step = {}, {}
    for x in all_jobs():
        if x["state"] not in ("done", "warning") or not x.get("started") or not x.get("ended"):
            continue
        d = x["ended"] - x["started"]
        by_name.setdefault((x.get("name"), x.get("cwd")), []).append((x["id"], d))
        fx = x.get("flow") or {}
        if fx:
            by_step.setdefault((fx.get("name"), fx.get("step")), []).append((x["id"], d))
    _DUR.update(t=time.time(), name=by_name, step=by_step)
    return _DUR


def usual_seconds(j):
    """Typical duration of this kind of job: median of earlier successful runs with the same name and folder,
    else of the same flow step, else the tool's measured profile (when consistent); 0 when unknown."""
    idx = _durations()
    fj = j.get("flow") or {}
    for lst_ in (idx["name"].get((j.get("name"), j.get("cwd")), []),
                 idx["step"].get((fj.get("name"), fj.get("step")), []) if fj else []):
        ds = sorted(d for i, d in lst_ if i != j.get("id"))
        if len(ds) >= 2:
            return ds[len(ds) // 2]
    m = capacity.typical_minutes(capacity.profiles().get(j.get("tool") or "", {}))
    return float(m) * 60 if m else 0


def pick_cpus(need_t, running):
    """Whole physical cores not used by other pinned jobs (hyper-thread siblings together)."""
    used = {c for r in running for c in (r.get("cpus") or [])}
    want = max(1, int(round(need_t)))
    got = []
    for core in probes.cpu_siblings():
        if any(c in used for c in core):
            continue
        got += core
        if len(got) >= want:
            break
    if len(got) < want:                                # not enough whole cores: take single free threads
        got += [c for core in probes.cpu_siblings() for c in core if c not in used and c not in got][:want - len(got)]
    if len(got) < want:
        return None                                    # never lock a job onto fewer threads than it needs
    return sorted(got[:want])


def explain(jid):
    """HTCondor-style analysis: every condition for starting job `jid`, as [(ok, check, detail)]."""
    from . import resources
    j = load(jid)
    if not j:
        return [(False, "job", f"no job {jid}")]
    now = time.time()
    jobs = all_jobs()
    byid = {x["id"]: x for x in jobs}
    sch = Scheduler()
    cap = sch.capacity(jobs)
    out = [(j["state"] in ("queued",), "state", j["state"] + (f" — {j['reason']}" if j.get("reason") else ""))]
    if j.get("remote"):
        out.append((True, "runs on", f"{j['remote']}" + (f" (Slurm job {j['remote_job']})" if j.get("remote_job") else "")
                    + " — local CPU and RAM do not matter"))
    elif j.get("remote_ok"):
        try:
            from . import remote as RM
            modes = {r["offload"] for r in RM.remotes().values()}
        except Exception:
            modes = set()
        out.append((True, "may run on a server", "the server first, this machine as fallback (offload = prefer)"
                    if "prefer" in modes else "when this machine stays busy (offload in config/remotes.conf)"))
    if not j.get("remote") and j.get("prefer_note") and j["state"] != "queued":
        # it ran (or runs) here: say why it was not sent, also after the fact
        out.append((False, "not sent to a server", j["prefer_note"].replace("not sent: ", "", 1)))
    if not j.get("remote") and j["state"] == "queued":
        try:
            from . import remote as RM
            for n, r in RM.remotes().items():
                if r["offload"] == "prefer":
                    wn = RM.why_not(j, r)
                    out.append((True, f"server first ({n})", "allowed: it goes there when the server has room"
                                if not wn else f"not for this job: {wn}"))
        except Exception:
            pass
    if j["state"] in TERMINAL | ACTIVE:
        return out
    out.append(((j.get("begin") or 0) <= now and (j.get("not_before") or 0) <= now, "start time",
                "now" if max(j.get("begin") or 0, j.get("not_before") or 0) <= now else
                time.strftime("not before %F %T", time.localtime(max(j.get("begin") or 0, j.get("not_before") or 0)))))
    if j.get("depends"):
        st = {d: (byid.get(d) or {}).get("state", "missing") for d in j["depends"]}
        out.append((sch.deps_ready(j, byid), "dependencies", ", ".join(f"#{d} {v}" for d, v in st.items())))
    if j.get("require"):
        ok, why = check_require(j["require"], j["cwd"], wait=True)
        out.append((ok, "preconditions", why or "all met"))
    if j.get("when_idle"):
        out.append((sch.idle(), "idle machine", "idle" if sch.idle() else "not idle (load or tracked jobs)"))
    g = j.get("group")
    if g:
        lim = groups().get(g)
        n = len([x for x in jobs if x.get("group") == g and x["state"] in ACTIVE])
        out.append((lim is None or n < lim, "group " + g, f"{n} running, limit {lim if lim is not None else 'none'}"))
    ok, why = resources.fits(j, jobs, resources.load())
    out.append((ok, "resources / licenses / tool caps", why or "available"))
    pb = pressure_block(cap)
    if pb and "disks" in pb and float(config.num("QUEUE_IO_PATIENCE_MIN")):
        pb += f" (after {config.num('QUEUE_IO_PATIENCE_MIN'):.0f} min of this, jobs start one every 5 minutes)"
    out.append((not pb, "system pressure", pb or f"memory stalls {cap['psi_mem_full']:.0f}%, I/O stalls {cap['psi_io_some']:.0f}%"))
    out.append((not resources.swapping(), "swapping", "swapping heavily" if resources.swapping() else "no"))
    out.append((not cap["no_new"], "reserved time window", "a reservation blocks new jobs" if cap["no_new"] else "none active"))
    running = len([x for x in jobs if x["state"] == "running" and not x.get("remote")])
    out.append((running < cap["max_slots"] or bool(j.get("remote")), "job slots",
                f"{running} of {int(cap['max_slots'])} used on this machine"
                + (" (server jobs do not need one)" if j.get("remote") else "")))
    need_t = min(max(1.0, float(j["cores"])), cap["threads"] * 0.75)
    need_m = float(j["mem_gb"]) * GiB
    out.append((cap["free_threads"] >= need_t, "CPU", f"needs {need_t:.1f} threads, {max(0, cap['free_threads']):.1f} free"
                + (f" (at most {j['max_free_t']:.0f} free while it waited)" if j.get("max_free_t") is not None else "")))
    pat = float(config.num("QUEUE_CPU_PATIENCE_MIN") or 0)
    if pat and cap["free_threads"] < need_t:
        w = (now - _wait_start(j)) / 60
        out.append((True, "CPU patience", f"after {pat:.0f} min of waiting it starts once {max(1.0, need_t * 0.5):.0f} threads "
                                          f"are free and its RAM fits (waited {w:.0f} min)"))
    out.append((cap["free_mem"] >= need_m, "RAM", f"needs {need_m / GiB:.1f} GB, {max(0, cap['free_mem']) / GiB:.1f} GB free "
                                                 f"(after the {cap['reserve'] / GiB:.0f} GB safety reserve and what running jobs may still grow)"))
    if need_m > cap["total"] - cap["reserve"]:
        out.append((False, "suggestion", "the memory request is larger than this machine can ever give — lower --mem"))
    elif cap["free_mem"] < need_m:
        out.append((True, "suggestion", "it starts when running jobs finish; ms q edit ID --mem N lowers the request "
                                         "if the job really needs less"))
    return out


def by_ai():
    """True inside an AI coding session (Claude Code sets CLAUDECODE; MS_BY_AI for others)."""
    return bool(os.environ.get("CLAUDECODE") or os.environ.get("MS_BY_AI"))


def ai_refusal(j, what="change"):
    """Why an AI session may not touch job `j` (None when it may): only jobs an assistant added itself."""
    if by_ai() and j and j.get("submitted_by") != "ai":
        return (f"job {j['id']} was added by the user: an AI assistant may only {what} jobs it added itself "
                f"(ask the user to do it)")
    return None


def _refuse(j, what):
    why = ai_refusal(j, what)
    if why:
        print(f"refused: {why}", file=sys.stderr)
    return why


def edit(jid, **kw):
    """Change a job that has not started yet (pueue edit). Returns (ok, message)."""
    allowed = {"cmd", "name", "mem_gb", "cores", "priority", "timeout_s", "cwd", "env", "group", "labels", "retries", "nice",
               "depends"}
    bad = set(kw) - allowed
    if bad:
        return False, "cannot change: " + ", ".join(sorted(bad))
    with _Lock():
        j = load(jid)
        if not j:
            return False, f"no job {jid}"
        if j["state"] not in ("queued", "held", "approval"):
            return False, f"job {jid} is {j['state']} — only waiting jobs can be edited (use ms q clone)"
        why = ai_refusal(j, "edit")
        if why:
            return False, why
        if by_ai() and "priority" in kw:            # never ahead of the user's jobs
            kw["priority"] = min(int(kw["priority"]), 0)
        if "env" in kw:
            kw["env"] = dict(j.get("env") or {}, **kw["env"])
        if "timeout_s" in kw:
            kw["timeout_s"] = resolve_timeout(kw["timeout_s"], capacity.profiles().get(j.get("tool") or "", {}))
        for k in ("mem_gb", "cores"):
            if k in kw:
                kw[k] = float(kw[k])
        if "priority" in kw:
            kw["priority"] = int(kw["priority"])
        if "depends" in kw:                            # --after: new dependencies (checked: they exist, no cycle)
            deps = [int(x) for x in kw["depends"]]
            for d in deps:
                if d == jid or not load(d):
                    return False, f"cannot wait for job {d}: " + ("itself" if d == jid else "no such job")
                seen, todo = set(), [d]
                while todo:
                    x = todo.pop()
                    if x == jid:
                        return False, f"cannot wait for job {d}: it (indirectly) waits for {jid}"
                    if x in seen:
                        continue
                    seen.add(x)
                    todo += [int(y) for y in (load(x) or {}).get("depends") or []]
            kw["depends"] = deps
        j.update(kw)
        j["edited"] = time.time()
        if j["state"] == "queued" and ({"mem_gb", "cores"} & set(kw)):
            # what it waited for no longer describes it: the next scheduler pass says why it still waits, if it does
            j.update(reason="", max_free_t=None, max_free_gb=None, waiting_told=False)
        save(j)
    return True, f"job {jid} updated: " + ", ".join(sorted(kw))


def in_group(g):
    return [x["id"] for x in all_jobs() if x.get("group") == g]


def mark_flaky(j):
    """A job that failed and then passed on retry without any change is flaky (Jenkins/Buildbot)."""
    f = config.STATE / "flaky.json"
    try:
        d = json.loads(f.read_text())
    except (OSError, ValueError):
        d = {}
    fl = j.get("flow") or {}
    key = f"{fl.get('name')}:{fl.get('step')}" if fl else f"{j['name']}@{short(j['cwd'])}"
    e = d.setdefault(key, {"count": 0, "jobs": []})
    e["count"] += 1
    e["last"] = time.time()
    e["jobs"] = (e["jobs"] + [j["id"]])[-20:]
    try:
        f.write_text(json.dumps(d, indent=1))
    except OSError:
        pass
    return key, e["count"]


def flaky():
    try:
        return json.loads((config.STATE / "flaky.json").read_text())
    except (OSError, ValueError):
        return {}


class Scheduler:
    def __init__(self):
        self.last_action = 0
        self.last_start = 0
        self.delay = None
        self.told = set()
        self.last_retention = 0

    def notify(self, title, msg, prio="default", tag="computer"):
        try:
            subprocess.Popen([str(config.MS / "bin" / "notify.sh"), title, msg[:400], prio, tag],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def capacity(self, jobs):
        from . import resources
        th = probes.threads()
        m = probes.meminfo()
        total, avail = m.get("MemTotal", 0), m.get("MemAvailable", 0)
        res = capacity.reserve_bytes(total)
        l1 = probes.loadavg()[0]
        now = time.time()
        grow = 0
        recent_cores = 0.0
        settle = float(config.num("QUEUE_MEM_SETTLE_MIN") or 20) * 60
        for j in jobs:
            if j["state"] == "running" and not j.get("remote"):   # a server job uses the server's CPU/RAM
                rss = j.get("rss") or 0
                want = float(j["mem_gb"]) * GiB
                # after the job has settled, expect it to grow only a little above its peak so far (Slurm --mem-update)
                if now - (j.get("started") or now) > settle and j.get("peak_rss"):
                    want = min(want, j["peak_rss"] * 1.15)
                grow += max(0, want - rss)
                if now - (j.get("started") or now) < 90:
                    recent_cores += float(j["cores"])
        keep = float(config.num("QUEUE_KEEP_THREADS") or 0)
        r = resources.active_reservation()
        if r and r.get("keep_threads") is not None:
            keep = max(keep, r["keep_threads"])
        max_slots = config.num("QUEUE_MAX_JOBS") or th
        ps = probes.psi()
        return {"psi_mem_full": ps.get("memory", {}).get("full", 0), "psi_io_some": ps.get("io", {}).get("some", 0),
                "psi_mem_full60": ps.get("memory", {}).get("full60", 0), "psi_io_some60": ps.get("io", {}).get("some60", 0),
                "threads": th, "free_threads": th - keep - l1 - recent_cores, "free_mem": avail - res - grow,
                "avail": avail, "reserve": res, "max_slots": max_slots, "total": total,
                "no_new": bool(r and r.get("no_new_jobs")), "reservation": r}

    def refresh_servers(self, RM, rms, now):
        """Read each server's free CPUs again when the reading is over 10 minutes old (in the background: ssh must
        not hold up the scheduler). It was only read when a job could go there, so it could be a week old."""
        import threading
        busy = getattr(self, "_refreshing", set())
        self._refreshing = busy
        for name, r in rms.items():
            if r.get("offload", "never") == "never" or name in busy or now - RM._cache(name).get("t", 0) < 600:
                continue
            busy.add(name)

            def go(r=r, name=name):
                try:
                    RM.status(r, fresh=True)
                except Exception:
                    pass
                finally:
                    busy.discard(name)
            threading.Thread(target=go, daemon=True).start()

    @staticmethod
    def served_recently(j, need_t, need_m, running, now, window):
        """A job is not starved while jobs at least as big keep starting here: room that frees up goes to jobs of its
        size, it only waits its turn (a long sweep). Keeping room for it then blocks every smaller job for days."""
        for r in running:
            if (r.get("remote") or r["state"] != "running" or r["id"] == j["id"]
                    or now - (r.get("started") or 0) > window):
                continue
            if float(r.get("mem_gb") or 0) * GiB >= need_m * 0.9 and float(r.get("cores") or 0) >= min(need_t, 1.0):
                return True
        return False

    @staticmethod
    def backfill_ok(j, short, running, now):
        """May `j` use the room kept for a starved job? Yes when it is expected to end soon (QUEUE_BACKFILL_MIN), or
        before the first running job here is expected to end — the starved job cannot start before that anyway."""
        mine = usual_seconds(j)
        if mine <= 0:
            return False                       # unknown length: it might hold the room for hours
        if short and mine <= short:
            return True
        ends = []
        for r in running:
            if r.get("remote") or r["state"] != "running":
                continue
            u = usual_seconds(r)
            if u > 0:
                ends.append(max(0.0, u - (now - (r.get("started") or now))))
        return bool(ends) and mine <= min(ends)

    def waiting_advice(self, jobs):
        """Tell once when ready jobs have waited long (QUEUE_STUCK_NOTIFY_H) for CPU/RAM, and what would let them
        start. Jobs that wait on purpose (dependencies, start time, groups, licenses, idle machine) are left out.
        All of them in one message."""
        hours = float(config.num("QUEUE_STUCK_NOTIFY_H") or 0)
        if not hours:
            return
        now = time.time()
        byid = {j["id"]: j for j in jobs}
        tips = []
        for j in jobs:
            r = j.get("reason") or ""
            if (j["state"] != "queued" or j.get("waiting_told") or now - _wait_start(j) < hours * 3600
                    or (j.get("not_before") or 0) > now or (j.get("begin") or 0) > now or not self.deps_ready(j, byid)
                    or not (r.startswith("waiting for RAM") or r.startswith("waiting for CPU")
                            or "short of memory" in r or "disks are overloaded" in r or "keeping room" in r)):
                continue
            h = int((now - _wait_start(j)) / 3600)
            if "CPU" in r and j.get("max_free_t") is not None:
                tip = (f"#{j['id']} {j['name']} ({h} h): needs {r.split('GB, ')[-1].split(' cores')[0]} free cores, at most "
                       f"{j['max_free_t']:.0f} were free. Sooner: ms q edit {j['id']} --cores {max(1, int(j['max_free_t']))}")
            elif "RAM" in r and j.get("max_free_gb") is not None:
                tip = (f"#{j['id']} {j['name']} ({h} h): needs {j['mem_gb']} GB, at most {j['max_free_gb']:.0f} GB were free. "
                       f"If it needs less: ms q edit {j['id']} --mem N")
            else:
                tip = f"#{j['id']} {j['name']} ({h} h): {r} — ms q explain {j['id']}"
            update(j["id"], waiting_told=True)
            tips.append(tip)
        if tips:
            more = f"\n+ {len(tips) - 3} more (ms q)" if len(tips) > 3 else ""
            self.notify(f"{len(tips)} job{'s' if len(tips) > 1 else ''} waiting a long time",
                        "\n".join(tips[:3]) + more + "\nThey start by themselves when CPU/RAM frees up.", "default", "hourglass")

    def idle(self):
        from . import watcher
        return probes.loadavg()[0] < probes.threads() * 0.2 and not watcher.jobs()

    # ---------------------------------------------------------------- retries
    def handle_failures(self, jobs, now):
        for j in jobs:
            if j["state"] not in ("failed", "timeout") or j.get("retried"):
                continue
            if j["state"] == "failed" and j.get("remote_auto") and not j.get("fell_back") and j.get("remote") \
                    and server_side_failure(j):
                # sent to a server automatically and it could not run there (upload or sbatch problem, missing
                # program or file, node could not fetch the job...): run it here once before calling it a failure.
                # A job whose own command failed there (a real error in the design or script) is NOT run again:
                # it would fail here too and only load this machine.
                srv = j["remote"]
                recent = [t for t in getattr(self, "fallbacks", []) if now - t < 600] + [now]
                self.fallbacks = recent
                if len(recent) >= FALLBACK_BURST and not getattr(self, "fallback_told", 0) > now - 3600:
                    self.fallback_told = now
                    try:
                        from . import pause
                        pause.DIR.mkdir(parents=True, exist_ok=True)
                        (pause.DIR / "remote").write_text(str(int(now + 3600)) + "\n")
                    except Exception:
                        pass
                    self.notify(f"{srv}: {len(recent)} jobs could not run there in 10 minutes",
                                f"Last: #{j['id']} {j['name']}: {j.get('reason') or 'failed'}. Sending jobs to servers is "
                                f"paused for 1 hour so they do not all pile onto this machine "
                                f"(ms resume remote to continue now; ms remote check {srv} shows what is wrong).",
                                "high", "warning")
                update(j["id"], state="queued", attempt=j["attempt"] + 1, started=None, ended=None, rc=None,
                       remote=None, remote_auto=False, remote_never=True, fell_back=True, remote_job=None,
                       remote_dir=None, remote_state=None, remote_node=None, cpus=None, waiting_told=False,
                       start_note=f"failed on {srv} (exit {j.get('rc')}: {j.get('reason') or 'failed'}); running it here instead",
                       reason=f"failed on {srv}; running it here instead")
                continue
            why = "oom" if j.get("oom") else "timeout" if j["state"] == "timeout" else "fail"
            on = j.get("retry_on") or ["oom"]
            codes = j.get("retry_exit_codes")
            code_ok = codes is None or j.get("rc") in [int(c) for c in codes]
            if j["attempt"] <= int(j.get("retries") or 0) and (why in on or "any" in on) and code_ok:
                mem, to = float(j["mem_gb"]), j.get("timeout_s")
                scale = j.get("retry_scale") or {}
                if why == "oom":
                    peak = (j.get("peak_rss") or 0) / GiB
                    mem = max(mem * float(scale.get("mem", 1.5)), peak * 1.3)
                if why == "timeout" and to:
                    to = int(to * float(scale.get("time", 1.5)))
                sched = j.get("retry_delays")
                if sched:
                    delay = float(parse_duration(sched[min(j["attempt"] - 1, len(sched) - 1)]))
                else:
                    base = float(parse_duration(j.get("retry_delay") or 30))
                    delay = min(base * float(j.get("retry_backoff") or 1) ** (j["attempt"] - 1),
                                float(parse_duration(j.get("retry_max_delay") or 3600)))
                update(j["id"], state="queued", attempt=j["attempt"] + 1, mem_gb=round(mem, 1), timeout_s=to,
                       started=None, ended=None, rc=None, not_before=now + delay, oom=False, prev_fail=why,
                       cpus=None, waiting_told=False, max_free_t=None, max_free_gb=None, start_note=None,
                       reason=f"retry {j['attempt']}/{j['retries']} in {int(delay)} s after {why}"
                              + (f", memory {mem:.1f} GB" if why == "oom" else ""))
                if self.delay is not None and now - (j.get("started") or now) < 120:
                    self.delay = min(600.0, max(self.delay, 1.0) * 1.3)
                continue
            update(j["id"], retried=True)
            if not j.get("flow") and j["id"] not in self.told and j.get("notify", "failure") != "never":
                self.told.add(j["id"])
                self.notify(f"Job failed: {j['name']}", f"#{j['id']} · {j['reason']} · {short(j['cwd'])}", "high", "x")
        for j in jobs:          # successful single jobs: notify only when asked
            if j["state"] in ("done", "warning") and not j.get("flow") and j.get("notify") == "always" \
                    and not j.get("told_done") and f"ok{j['id']}" not in self.told:
                self.told.add(f"ok{j['id']}")
                update(j["id"], told_done=True)      # kept in the job: a restart of the scheduler must not tell it again
                if j.get("ended") and now - j["ended"] > 6 * 3600:
                    continue                         # finished long ago (before this was remembered): say nothing
                self.notify(f"Job {j['state']}: {j['name']}", f"#{j['id']} · {short(j['cwd'])} {j.get('reason', '')}",
                            "default", "white_check_mark")

    # ---------------------------------------------------------------- dependencies and deadlines
    def resolve_deps(self, jobs, byid, now):
        for j in jobs:
            if j["state"] != "queued":
                continue
            if j.get("deadline") and now > j["deadline"]:
                update(j["id"], state="skipped", reason="deadline passed before it could start", ended=now)
                continue
            if j.get("deadline"):
                m = capacity.typical_minutes(capacity.profiles().get(j.get("tool") or "", {}))
                if m and now + m * 60 > j["deadline"]:
                    update(j["id"], state="skipped", reason=f"cannot finish before the deadline (usually {m} min)", ended=now)
                    continue
            if not j.get("depends"):
                continue
            deps = [byid.get(d) for d in j["depends"]]
            if any(d is None for d in deps):
                update(j["id"], state="skipped", reason="dependency missing", ended=now)
                continue
            mode = j.get("dep_mode", "ok")
            if mode == "ok" and any(d["state"] in TERMINAL - SUCCESS for d in deps):
                bad = next(d for d in deps if d["state"] in TERMINAL - SUCCESS)
                if (bad.get("flow") or {}).get("ignore_failure"):
                    continue
                update(j["id"], state="skipped", reason=f"dependency #{bad['id']} {bad['state']}", ended=now,
                       cond_skip=bool(bad.get("cond_skip")))
            elif mode == "notok" and all(d["state"] in TERMINAL for d in deps) and not any(d["state"] in TERMINAL - SUCCESS for d in deps):
                update(j["id"], state="skipped", reason="dependencies succeeded (this job runs only after a failure)", ended=now)

    def deps_ready(self, j, byid):
        if not j.get("depends"):
            return True
        mode = j.get("dep_mode", "ok")
        st = [byid.get(d, {}).get("state") for d in j["depends"]]
        if mode == "any":
            return all(x in TERMINAL for x in st)
        if mode == "notok":
            return all(x in TERMINAL for x in st) and any(x in TERMINAL - SUCCESS for x in st)
        ign = [(byid.get(d, {}).get("flow") or {}).get("ignore_failure") for d in j["depends"]]
        return all(x in SUCCESS or (g and x in TERMINAL) for x, g in zip(st, ign))

    # ---------------------------------------------------------------- memory pressure and preemption
    def heat(self, jobs, now):
        """MAX_TEMP_C: over the limit for 20 s -> pause the lowest-priority job running HERE (server jobs do not heat
        this machine); below MAX_TEMP_C - QUEUE_TEMP_RESUME -> continue one paused job. One action per 30 s."""
        tl = temp_limits()
        t = probes.cpu_temp() if tl else None
        if not tl or t is None:
            self.hot_since = None
            return False
        lim, _, resume_below = tl
        self.hot_since = (getattr(self, "hot_since", None) or now) if t >= lim else None
        if now - self.last_action <= 30:
            return False
        local = [j for j in jobs if j["state"] == "running" and not j.get("remote")]
        if self.hot_since and now - self.hot_since >= 20 and local:
            victim = sorted(local, key=lambda j: (int(j.get("priority") or 0), -(j.get("started") or 0)))[0]
            signal_job(victim, signal.SIGSTOP)
            update(victim["id"], state="suspended", suspended_at=now,
                   reason=f"paused: CPU too hot ({t:.0f}°C, limit {lim:.0f}°C)")
            told = self.__dict__.setdefault("_hot_told", {})
            if now - told.get("any", 0) > 1800:
                told["any"] = now
                self.notify("Job paused (CPU hot)", f"#{victim['id']} {victim['name']} paused at {t:.0f}°C to keep the "
                                                    f"CPU below {lim:.0f}°C; it continues below {resume_below:.0f}°C.",
                            "default", "thermometer")
            self.last_action = now
            return True
        hot = sorted([j for j in jobs if j["state"] == "suspended" and j.get("reason", "").startswith("paused: CPU too hot")],
                     key=lambda j: (-int(j.get("priority") or 0), j.get("started") or 0))
        if hot and t < resume_below:
            s = hot[0]
            signal_job(s, signal.SIGCONT)
            update(s["id"], state="running", reason="resumed (CPU cooled down)")
            self.last_action = now
            return True
        return False

    def pressure(self, jobs, cap, now):
        if self.heat(jobs, now):
            return True
        # only jobs running on this machine: pausing the link to a server job frees no memory here
        running = [j for j in jobs if j["state"] == "running" and not j.get("remote")]
        exempt = float(config.num("QUEUE_PREEMPT_EXEMPT_MIN") or 0) * 60
        lim = float(config.num("QUEUE_PSI_MEM_FULL"))
        thrash = lim > 0 and cap.get("psi_mem_full", 0) >= 2 * lim and cap.get("psi_mem_full60", 0) >= lim
        if (cap["avail"] < cap["reserve"] * 0.6 or thrash) and running and now - self.last_action > 30:
            cands = [j for j in running if now - (j.get("started") or now) >= exempt] or running
            victim = sorted(cands, key=lambda j: (int(j.get("priority") or 0), -(j.get("started") or 0)))[0]
            if len(running) > 1 or cap["avail"] < cap["reserve"] * 0.3:
                signal_job(victim, signal.SIGSTOP)
                allow_swap(victim, True)          # a stopped job keeps its RAM; with swap allowed it can be paged out
                update(victim["id"], state="suspended", suspended_at=now,
                       reason="paused: RAM almost full" + (" (the machine was thrashing)" if thrash else ""))
                told = self.__dict__.setdefault("_paused_told", {})
                if now - told.get(victim["id"], 0) > 1800:
                    told[victim["id"]] = now
                    self.notify("Job paused (RAM low)", f"#{victim['id']} {victim['name']} paused to protect the machine; "
                                                        "it continues when memory frees up.", "default", "pause_button")
                self.last_action = now
                return True
        susp = sorted([j for j in jobs if j["state"] == "suspended" and j.get("reason", "").startswith("paused: ")
                       and not j.get("reason", "").startswith("paused: CPU too hot")
                       or (j["state"] == "suspended" and "higher-priority" in j.get("reason", ""))],
                      key=lambda j: (-int(j.get("priority") or 0), j.get("started") or 0))
        if susp and now - self.last_action > 30:
            s = susp[0]
            if s.get("reason", "").startswith("paused: RAM"):
                ok = cap["avail"] - cap["reserve"] > (s.get("rss") or 0) * 0.2 + cap["reserve"] * 0.5
                lim = float(config.num("QUEUE_PSI_MEM_FULL"))
                if "thrashing" in s.get("reason", "") and lim > 0:
                    ok = ok and cap.get("psi_mem_full60", 0) < lim / 2 and cap.get("psi_mem_full", 0) < lim / 2
            else:
                ok = cap["free_threads"] >= float(s["cores"]) and not any(
                    x["state"] == "queued" and x.get("preempt") and int(x.get("priority") or 0) > int(s.get("priority") or 0)
                    for x in jobs)
            if ok:
                allow_swap(s, False)
                signal_job(s, signal.SIGCONT)
                update(s["id"], state="running", reason="resumed")
                self.last_action = now
                return True
        return False

    # ---------------------------------------------------------------- start what fits
    def start_jobs(self, jobs, byid, cap, now):
        from . import flow, pause, resources
        running = [j for j in jobs if j["state"] in ACTIVE]
        if pause.paused("queue"):            # ms pause queue: running jobs continue, nothing new starts
            msg = f"waiting: the queue is paused {pause.describe(pause.until('queue'))} (ms resume queue)"
            for j in jobs:
                if j["state"] == "queued" and j.get("reason") != msg:
                    update(j["id"], reason=msg)
            return
        if cap["no_new"]:
            for j in jobs:
                if j["state"] == "queued" and j.get("reason") != "waiting: reserved time window":
                    update(j["id"], reason="waiting: reserved time window")
            return
        if resources.swapping():
            return
        if config.num("QUEUE_DISK_BUSY_PCT"):
            b = resources.disk_busy(config.get("BIG_FOLDER_DEST") or "/")
            if b is not None and b > config.num("QUEUE_DISK_BUSY_PCT"):
                return
        io_hi = cap.get("psi_io_some60", 0) >= float(config.num("QUEUE_PSI_IO_SOME") or 101)
        self.io_since = (getattr(self, "io_since", None) or now) if io_hi else None
        why_p = pressure_block(cap, self.io_since, now) or temp_block()
        base_delay = float(config.num("QUEUE_START_DELAY") or 0)
        if self.delay is None:
            self.delay = base_delay
        if self.delay and now - self.last_start < self.delay:
            return
        ready = [j for j in jobs if j["state"] == "queued" and (j.get("not_before") or 0) <= now
                 and (j.get("begin") or 0) <= now and self.deps_ready(j, byid)]
        ready.sort(key=lambda j: (-int(j.get("order") or 0), -int(j.get("priority") or 0), j["id"]))
        # local job slots: jobs running on a server do not take one (max_jobs / max_cores limit those)
        slots = cap["max_slots"] - len([j for j in running if j["state"] == "running" and not j.get("remote")])
        free_t, free_m = cap["free_threads"], cap["free_mem"]
        res_def = resources.load()
        next_res = resources.minutes_to_next_reservation(now)
        disk_reserved = {}
        for r in running:
            if r.get("disk_gb"):
                disk_reserved[r.get("disk_path") or r["cwd"]] = disk_reserved.get(r.get("disk_path") or r["cwd"], 0) + float(r["disk_gb"])
        gpus = None
        glim = groups()
        gcount = {}
        for r in running:
            if r.get("group"):
                gcount[r["group"]] = gcount.get(r["group"], 0) + 1
        try:
            from . import remote as RM
            rms = RM.remotes()
            self.refresh_servers(RM, rms, now)
        except Exception:
            rms = {}
        protect = None                    # (job, need_t, need_m): room kept free for a job that waited too long
        waiting_ahead = False             # a job earlier in the order already waits for CPU/RAM here
        starve = float(config.num("QUEUE_STARVE_MIN") or 0) * 60
        short = float(config.num("QUEUE_BACKFILL_MIN") or 0) * 60
        prefer_on = bool(rms) and not pause.paused("remote") and any(r["offload"] == "prefer" for r in rms.values())
        for j in ready:
            try:
                if slots <= 0 and not j.get("remote") and not prefer_on:
                    continue                   # no local slot; a server job (or one that may go to one) can still start
                g = j.get("group")
                if g and g in glim and gcount.get(g, 0) >= glim[g]:
                    msg = f"waiting: group {g} already runs {glim[g]} job(s)"
                    if j.get("reason") != msg:
                        update(j["id"], reason=msg)
                    continue
                # late binding: placeholders from earlier steps, conditions, fan-out, sub-flows, shared cache
                act = flow.before_start(self, j, byid)
                if act != "go":
                    continue
                j = load(j["id"])
                if (j.get("inputs") or j.get("outputs")) and j.get("incremental", True) and not j.get("force") and up_to_date(j):
                    update(j["id"], state="cached", reason="up to date (same command, parameters and inputs)", ended=now)
                    continue
                if (not j.get("remote") and rms and not pause.paused("remote")
                        and any(r["offload"] == "prefer" for r in rms.values())):
                    from . import remote as RM     # offload = prefer: the server first, this machine as fallback
                    target, note = RM.prefer_target(j, all_jobs())
                    if target:
                        update(j["id"], remote=target, remote_auto=True, start_note=note)
                        j = load(j["id"])
                    elif note and j.get("prefer_note") != f"not sent: {note}":
                        update(j["id"], prefer_note=f"not sent: {note}")
                if slots <= 0 and not j.get("remote"):
                    continue
                if j.get("remote") and pause.paused("remote"):
                    msg = "waiting: sending jobs to servers is paused (ms resume remote)"
                    if j.get("reason") != msg:
                        update(j["id"], reason=msg)
                    continue
                if j.get("remote"):                # runs on a server: local CPU/RAM/pressure do not matter
                    from . import remote as RM
                    try:
                        rmt = RM.get(j["remote"])
                    except KeyError as e:
                        update(j["id"], state="failed", ended=now, reason=str(e).strip("'\""))
                        continue
                    ok, why = check_require(j.get("require"), j["cwd"])
                    if not ok:
                        if j.get("reason") != f"waiting: {why}":
                            update(j["id"], reason=f"waiting: {why}")
                        continue
                    fw = RM.full(j["remote"], rmt, j, all_jobs())
                    if fw:
                        msg = f"waiting: {fw}"
                        if j.get("reason") != msg:
                            update(j["id"], reason=msg)
                        continue
                    _launch(load(j["id"]))
                    self.last_start = now
                    continue
                if not why_p and self.io_since and now - self.last_start < 300:
                    why_p = "waiting: the disks are still overloaded — starting one job every 5 minutes"
                if why_p:                      # under pressure: only work that needs no CPU/RAM gets through (above)
                    if j.get("reason") != why_p:
                        update(j["id"], reason=why_p)
                    continue
                ok, why = check_require(j.get("require"), j["cwd"])
                if not ok:
                    if j.get("reason") != f"waiting: {why}":
                        update(j["id"], reason=f"waiting: {why}")
                    continue
                if j.get("when_idle") and not self.idle():
                    if j.get("reason") != "waiting for an idle machine":
                        update(j["id"], reason="waiting for an idle machine")
                    continue
                ok, why = resources.fits(j, jobs + [x for x in running if x not in jobs], res_def)
                if not ok:
                    if j.get("reason") != why:
                        update(j["id"], reason=why)
                    continue
                if next_res is not None and j.get("respect_reservations", True):
                    m = capacity.typical_minutes(capacity.profiles().get(j.get("tool") or "", {}))
                    if m and m > next_res:
                        msg = f"waiting: would run into a reserved window in {int(next_res)} min"
                        if j.get("reason") != msg:
                            update(j["id"], reason=msg)
                        continue
                if j.get("disk_gb"):
                    path = j.get("disk_path") or j["cwd"]
                    d = probes.disk(path) or probes.disk(os.path.dirname(path)) or probes.disk("/")
                    if d and d[1] - disk_reserved.get(path, 0) * GiB < float(j["disk_gb"]) * GiB:
                        update(j["id"], reason=f"waiting for {j['disk_gb']} GB free disk on {path}")
                        continue
                need_t = min(max(1.0, float(j["cores"])), cap["threads"] * 0.75)
                need_m = float(j["mem_gb"]) * GiB
                gpu_ids = None
                if int(j.get("gpus") or 0):
                    gpus = free_gpus() if gpus is None else gpus
                    if len(gpus) < int(j["gpus"]):
                        update(j["id"], reason="waiting for a free GPU" if shutil.which("nvidia-smi") else "no usable GPU on this machine")
                        continue
                    gpu_ids, gpus = gpus[:int(j["gpus"])], gpus[int(j["gpus"]):]
                # CPU is shared gracefully (jobs run niced, just slower); RAM is not. A job that has waited long enough
                # for cores while its memory is free starts once half of its cores are free.
                patience = float(config.num("QUEUE_CPU_PATIENCE_MIN") or 0) * 60
                waited = now - _wait_start(j)
                patient = (patience and free_m >= need_m and free_t < need_t and waited >= patience
                           and free_t >= max(1.0, need_t * 0.5))
                if protect and (free_t >= need_t or patient) and free_m >= need_m:
                    pj, pt, pm = protect
                    fits_beside = free_t - need_t >= pt and free_m - need_m >= pm
                    if not fits_beside and not self.backfill_ok(j, short, running, now):
                        msg = f"waiting: keeping room for #{pj['id']} (waiting {int((now - _wait_start(pj)) / 60)} min)"
                        if j.get("reason") != msg:
                            update(j["id"], reason=msg)
                        continue
                if (free_t >= need_t or patient) and free_m >= need_m:
                    upd = {"slot": resources.free_slot(all_jobs())}
                    if patient:
                        upd["start_note"] = (f"started with {free_t:.0f} of {need_t:.0f} cores free after waiting "
                                             f"{waited / 60:.0f} min (its RAM was free; it runs niced, only slower)")
                    if config.num("QUEUE_PIN_CPUS"):
                        upd["cpus"] = pick_cpus(need_t, running)
                    update(j["id"], **upd)
                    _launch(load(j["id"]), gpu_ids)
                    running.append(load(j["id"]))
                    slots -= 1
                    free_t -= need_t
                    free_m -= need_m
                    if g:
                        gcount[g] = gcount.get(g, 0) + 1
                    if j.get("disk_gb"):
                        disk_reserved[j.get("disk_path") or j["cwd"]] = disk_reserved.get(j.get("disk_path") or j["cwd"], 0) + float(j["disk_gb"])
                    self.last_start = now
                    if self.delay:
                        return            # one start per delay period
                    continue
                why = "RAM" if free_m < need_m else "CPU"
                msg = f"waiting for {why} ({need_m / GiB:.1f} GB, {need_t:.1f} cores needed)"
                if j.get("reason") != msg:
                    update(j["id"], reason=msg)
                if rms and not pause.paused("remote"):   # busy here: may it run on a remote server instead?
                    from . import remote as RM
                    target = RM.offload_target(j, all_jobs(), waited, cap)
                    if target:
                        update(j["id"], remote=target, remote_auto=True,
                               start_note=f"sent to {target}: this machine had no room ({why}) after {waited / 60:.0f} min")
                        _launch(load(j["id"]))
                        self.last_start = now
                        continue
                key, val = ("max_free_t", free_t) if why == "CPU" else ("max_free_gb", free_m / GiB)
                if val > float(j.get(key) if j.get(key) is not None else -1) + 0.5:
                    update(j["id"], **{key: round(max(0.0, val), 1)})
                # keep room only where it helps: when the missing CPU/RAM is held by other queue jobs that will finish.
                # Missing cores used by programs outside the queue would block the whole queue for nothing.
                q_run = [r for r in running if r["state"] == "running" and not r.get("remote")]
                q_t = sum(float(r.get("cores") or 0) for r in q_run)
                q_m = sum(float(r.get("mem_gb") or 0) * GiB for r in q_run)
                helps = (q_m >= need_m - free_m) if why == "RAM" else (q_t >= need_t - free_t)
                # Room kept for a job only helps when no job ahead of it in the order also waits: freed room goes to the
                # jobs ahead first, so holding it back from the jobs behind would only leave it empty (after `ms q edit
                # --priority 0` a big job behind a long sweep blocked every small job for the whole sweep).
                if (protect is None and not waiting_ahead and starve and waited >= starve and helps
                        and not self.served_recently(j, need_t, need_m, running, now, starve)):
                    protect = (j, need_t, need_m)
                waiting_ahead = True
                if j.get("preempt") and why == "CPU" and now - self.last_action > 30:
                    exempt = float(config.num("QUEUE_PREEMPT_EXEMPT_MIN") or 0) * 60
                    low = sorted([r for r in running if r["state"] == "running" and not r.get("remote")
                                  and int(r.get("priority") or 0) < int(j.get("priority") or 0)
                                  and now - (r.get("started") or now) >= exempt],
                                 key=lambda r: (int(r.get("priority") or 0), -(r.get("started") or 0)))
                    if low:
                        v = low[0]
                        signal_job(v, signal.SIGSTOP)
                        update(v["id"], state="suspended", reason=f"paused for higher-priority job #{j['id']}")
                        self.last_action = now
                        return
            except Exception as e:        # one bad job never stops the others from starting
                self.job_error(j, e)

    def job_error(self, j, e):
        """An error while looking at one job: log it, and after 3 in a row fail that job with the reason."""
        jid = j.get("id") if isinstance(j, dict) else None
        errs = getattr(self, "_job_errs", {})
        self._job_errs = errs
        errs[jid] = errs.get(jid, 0) + 1
        try:
            with open(Q / "scheduler-errors.log", "a") as f:
                f.write(f"{time.strftime('%F %T')} job {jid}: {type(e).__name__}: {e}\n")
        except OSError:
            pass
        if jid is not None and errs[jid] >= 3:
            errs.pop(jid, None)
            try:
                update(jid, state="failed", ended=time.time(), retried=True,
                       reason=f"the scheduler could not start it: {type(e).__name__}: {e}")
            except Exception:
                pass

    def remind_paused(self, jobs, now):
        """A job you paused (ms q suspend) keeps its RAM: say so after SUSPEND_REMIND_H hours, then once a day."""
        h = float(config.num("SUSPEND_REMIND_H") or 0)
        if h <= 0:
            return
        for j in jobs:
            if j["state"] != "suspended" or j.get("reason") != "paused by user":
                continue
            since = j.get("suspended_at")
            if not since:                     # paused by an older version: count from now on
                update(j["id"], suspended_at=now)
                continue
            last = j.get("reminded_at") or 0
            if now - since >= h * 3600 and now - last >= max(h, 24) * 3600:
                gb = (j.get("rss") or 0) / GiB
                hours = (now - since) / 3600
                self.notify("Job still paused", f"#{j['id']} {j['name']} has been paused for {hours:.0f} h"
                            + (f" and holds {gb:.1f} GB RAM" if gb >= 0.1 else "")
                            + f". Continue: ms q resume {j['id']} · or end it: ms q cancel {j['id']}",
                            "default", "pause_button")
                update(j["id"], reminded_at=now)

    def tick(self):
        while True:                       # reap finished runners (they are our children)
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                break
        now = time.time()
        for j in all_jobs():              # runners that died without writing a result
            if j["state"] in ACTIVE and j.get("pid") and not _alive(j["pid"], j):
                time.sleep(0.3)
                k = load(j["id"])
                if k and k["state"] in ACTIVE:
                    if k.get("remote") and str(k.get("remote_job") or "").isdigit() and int(k.get("reattached") or 0) < 5:
                        # its Slurm job is still on the server (this computer or the scheduler restarted):
                        # follow it again instead of failing it and running everything a second time here
                        update(j["id"], reattached=int(k.get("reattached") or 0) + 1, state="running", reason="",
                               start_note=f"followed again after a restart (Slurm job {k['remote_job']})")
                        _launch(load(j["id"]), k.get("gpu_ids"), keep_start=True)
                    elif k.get("remote") and not k.get("remote_job"):
                        # it was still being packed/uploaded: nothing runs there yet — simply queue it again
                        update(j["id"], state="queued", pid=None, started=None, reason="queued again after a restart "
                                                                                       "(it had not been submitted yet)")
                    else:
                        update(j["id"], state="failed", ended=now, reason="runner stopped unexpectedly")
            elif j["state"] == "cancelled" and not j.get("ended") and j.get("pid") and not _alive(j["pid"], j):
                update(j["id"], ended=now)
        jobs = all_jobs()
        if self.delay and jobs:           # successes slowly shrink an automatically raised start delay
            base = float(config.num("QUEUE_START_DELAY") or 0)
            if any(j["state"] == "done" and now - (j.get("ended") or 0) < 10 for j in jobs):
                self.delay = max(base, self.delay * 0.9)
        self.handle_failures(jobs, now)
        jobs = all_jobs()
        from . import flow
        flow.react(self, jobs)            # on_error strategies, halt rules, temp cleanup after consumers
        jobs = all_jobs()
        byid = {j["id"]: j for j in jobs}
        self.resolve_deps(jobs, byid, now)
        jobs = all_jobs()
        byid = {j["id"]: j for j in jobs}
        cap = self.capacity(jobs)
        try:
            busy = self.pressure(jobs, cap, now)
        except Exception as e:            # a fault in the RAM/heat guard must not stop new jobs for ever
            self.job_error({"id": None}, e)
            busy = False
        if not busy:
            self.start_jobs(jobs, byid, cap, now)
        check_stuck = time.time() - getattr(self, "_stuck_t", 0) >= 60
        if check_stuck:
            self._stuck_t = time.time()
            self.waiting_advice(jobs)
            self.remind_paused(jobs, now)
        for j in jobs:                    # stuck detection when no explicit timeout
            if j["state"] != "running" or not check_stuck:
                continue
            if f"stuck{j['id']}" in self.told or j.get("timeout_s"):
                continue
            u = usual_seconds(j)
            if u and runtime(j) > max(1800, 3 * u):
                self.told.add(f"stuck{j['id']}")
                self.notify(f"Job may be stuck: {j['name']}", f"#{j['id']} has run {runtime(j) / 3600:.1f} h; "
                                                               f"jobs like it usually take {u / 60:.0f} min.", "default", "hourglass")
        flow.finish_flows(self)
        if now - self.last_retention > 3600:
            self.last_retention = now
            days = config.num("QUEUE_KEEP_DAYS") or 30
            clear(days)

    def loop(self):
        _ensure()
        last_sched = 0
        try:                                   # upload archives left by runners that were killed mid-way
            from . import remote as _RM
            for f in list(_RM.STATE.glob("in-*.tar.gz")) + list(_RM.STATE.glob("out-*.tar.gz")):
                if time.time() - f.stat().st_mtime > 6 * 3600:
                    f.unlink(missing_ok=True)
        except Exception:
            pass

        def stopping(signum, frame):     # a clean shutdown/logout stops this service: remember it (crash detection)
            try:
                from . import history
                history.mark_clean_stop()
            except OSError:
                pass
            sys.exit(0)
        signal.signal(signal.SIGTERM, stopping)
        while True:
            try:
                self.tick()
            except Exception as e:  # keep scheduling whatever happens
                err = f"{type(e).__name__}: {e}"
                DAEMON.write_text(json.dumps({"pid": os.getpid(), "t": time.time(), "error": err}))
                self._tick_errs = getattr(self, "_tick_errs", 0) + 1
                if self._tick_errs == 20:          # about a minute of failing ticks: tell the user once
                    self.notify("Queue scheduler error", f"every scheduler round fails: {err[:200]} "
                                "(see ms q, ~/My_System/state/queue/daemon.json)", "high", "warning")
            else:
                self._tick_errs = 0
                DAEMON.write_text(json.dumps({"pid": os.getpid(), "t": time.time()}))
            if time.time() - last_sched > 55:
                last_sched = time.time()
                try:
                    from . import flow
                    flow.run_schedules(self)
                    export_prometheus()
                except Exception:
                    pass
            time.sleep(float(os.environ.get("MSQ_TICK", "3")))


def short(p, n=3):
    parts = Path(p).parts
    return "/".join(parts[-n:]) if len(parts) > n else str(p)


def daemon_state():
    try:
        d = json.loads(DAEMON.read_text())
    except (OSError, ValueError):
        return "stopped", None
    # The heartbeat decides: the scheduler rewrites it every few seconds. Its pid alone does not: inside a sandbox
    # (an AI assistant's shell) other processes are invisible, and it looked "stopped" while it ran.
    if time.time() - d.get("t", 0) > 30:
        return "stopped", d
    return ("error" if d.get("error") else "running"), d


# ---------------------------------------------------------------- control
def cancel(jid, reason="cancelled by user"):
    j = load(jid)
    if not j or j["state"] in TERMINAL or _refuse(j, "cancel"):
        return False
    if j["state"] in ACTIVE:
        update(jid, state="cancelled", reason=reason, cancel_reason=reason)
        signal_job(j, signal.SIGCONT)
        signal_job(j, signal.SIGTERM)
    else:
        update(jid, state="cancelled", reason=reason, ended=time.time())
    return True


def hold(jid):
    j = load(jid)
    if j and j["state"] == "queued":
        update(jid, state="held", reason="held by user")
        return True
    return False


def release(jid):
    j = load(jid)
    if j and j["state"] == "held":
        update(jid, state="queued", reason="", released_at=time.time())
        return True
    return False


def suspend(jid):
    j = load(jid)
    if j and j["state"] == "running" and not _refuse(j, "pause"):
        signal_job(j, signal.SIGSTOP)
        update(jid, state="suspended", reason="paused by user", suspended_at=time.time(), reminded_at=None)
        return True
    return False


def resume(jid):
    j = load(jid)
    if j and j["state"] == "suspended" and not _refuse(j, "resume"):
        signal_job(j, signal.SIGCONT)
        update(jid, state="running", reason="resumed by user")
        return True
    return False


def retry(jid):
    j = load(jid)
    if j and j["state"] in TERMINAL and not _refuse(j, "retry"):
        update(jid, state="queued", attempt=j["attempt"] + 1, started=None, ended=None, rc=None, reason="retried by user",
               retried=False, oom=False)
        return True
    return False


def clone(jid, **changes):
    """Run a job again as a new job with the same settings (evQueue relaunch / Jenkins replay)."""
    j = load(jid)
    if not j:
        return None
    keep = {k: v for k, v in j.items() if k not in ("id", "state", "created", "attempt", "started", "ended", "rc", "reason",
                                                    "pid", "sid", "peak_rss", "rss", "cpu_s", "run_id", "outputs", "retried",
                                                    "oom", "cores_used", "issues", "diagnosis", "slot", "gpu_ids", "cmd", "cwd",
                                                    "name", "depends", "last_line", "progress", "junit", "io_read", "io_write")}
    keep.update(changes)
    return submit(changes.get("cmd", j["cmd"]), cwd=j["cwd"], name=j["name"], **keep)


def approve(jid, ok=True):
    j = load(jid)
    if by_ai():
        print("refused: only the user approves jobs", file=sys.stderr)
        return False
    if j and j["state"] == "approval":
        if ok:
            update(jid, state="queued", reason="approved", approved_at=time.time())
        else:
            update(jid, state="cancelled", reason="rejected", ended=time.time())
        return True
    return False


def top(jid):
    """Move a waiting job to the front of the queue (task-spooler -u, scontrol top)."""
    if by_ai():
        print("refused: an AI assistant cannot move jobs to the front of the queue", file=sys.stderr)
        return False
    mx = max([int(j.get("order") or 0) for j in all_jobs()] + [0])
    return update(jid, order=mx + 1) is not None


def requeue(jid):
    j = load(jid)
    if not j or _refuse(j, "re-queue"):
        return False
    if j["state"] in ACTIVE:
        cancel(jid)
        for _ in range(60):
            if load(jid)["state"] in TERMINAL:
                break
            time.sleep(1)
    update(jid, state="queued", attempt=load(jid)["attempt"] + 1, started=None, ended=None, rc=None,
           reason="requeued by user", retried=False, oom=False)
    return True


def wait(jid, timeout=None):
    t0 = time.time()
    while True:
        j = load(jid)
        if not j:
            return None
        if j["state"] in TERMINAL:
            return j
        if timeout and time.time() - t0 > timeout:
            return j
        time.sleep(2)


def history(days=7, state=None, name=None):
    out = []
    for j in all_jobs():
        t = j.get("ended") or j.get("started") or j["created"]
        if time.time() - t > days * 86400:
            continue
        if state and j["state"] != state:
            continue
        if name and not re.search(name, j["name"]):
            continue
        out.append(j)
    return out


def set_priority(jid, p):
    j = load(jid)
    if not j or _refuse(j, "re-prioritise"):
        return False
    return update(jid, priority=min(int(p), 0) if by_ai() else int(p)) is not None


def clear(older_than_days=0):
    n = 0
    if by_ai():                                  # the job history is the user's record
        print("refused: an AI assistant cannot clear the job history", file=sys.stderr)
        return 0
    for j in all_jobs():
        if j["state"] in TERMINAL and time.time() - (j.get("ended") or j["created"]) >= older_than_days * 86400:
            if (j.get("flow") or {}).get("id") and older_than_days == 0 and time.time() - (j.get("ended") or 0) < 60:
                continue
            _path(j["id"]).unlink(missing_ok=True)
            for p in (LOGS / f"{j['id']}.log", LOGS / f"{j['id']}.log.1", Q / "series" / f"{j['id']}.csv",
                      Q / "outputs" / f"{j['id']}.env", Q / "issues" / f"{j['id']}.json"):
                p.unlink(missing_ok=True)
            n += 1
    return n


# ---------------------------------------------------------------- reports
def efficiency(j):
    """seff-like numbers: memory used vs reserved, CPU used vs reserved."""
    req_m = float(j.get("mem_gb") or 0)
    secs = runtime(j)
    if j.get("remote_job"):              # ran on a server: what this machine saw is only the ssh link
        peak = j.get("remote_peak_gb") or 0
        cu = j.get("remote_cores_used")
        req_c = float(j.get("remote_cores") or j.get("cores") or 0)
        return {"mem_req_gb": req_m, "mem_peak_gb": round(peak, 2),
                "mem_eff": round(peak / req_m * 100) if peak and req_m else None, "cores_req": req_c,
                "cores_used": round(cu, 2) if cu is not None else None,
                "cpu_eff": round(cu / req_c * 100) if cu is not None and req_c else None,
                "seconds": round(j.get("remote_elapsed_s") or secs), "remote": True}
    peak = (j.get("peak_rss") or 0) / GiB
    cu = j.get("cores_used")
    if cu is None and j.get("cpu_s") and secs:
        cu = j["cpu_s"] / secs
    return {"mem_req_gb": req_m, "mem_peak_gb": round(peak, 2), "mem_eff": round(peak / req_m * 100) if req_m else None,
            "cores_req": float(j.get("cores") or 0), "cores_used": round(cu, 2) if cu else None,
            "cpu_eff": round(cu / float(j["cores"]) * 100) if cu and j.get("cores") else None, "seconds": round(secs)}


def export_prometheus():
    """reports/metrics.prom for node_exporter's textfile collector (or any scraper)."""
    jobs = all_jobs()
    m = probes.meminfo()
    d = probes.disk("/")
    L = ["# HELP msq_jobs Jobs in the my-system queue by state", "# TYPE msq_jobs gauge"]
    for st in sorted(STATES):
        L.append(f'msq_jobs{{state="{st}"}} {sum(1 for j in jobs if j["state"] == st)}')
    L += ["# TYPE ms_load1 gauge", f"ms_load1 {probes.loadavg()[0]:.2f}",
          "# TYPE ms_mem_available_bytes gauge", f"ms_mem_available_bytes {m.get('MemAvailable', 0)}",
          "# TYPE ms_root_free_bytes gauge", f"ms_root_free_bytes {d[1] if d else 0}"]
    t = probes.cpu_temp()
    if t is not None:
        L += ["# TYPE ms_cpu_temp_celsius gauge", f"ms_cpu_temp_celsius {t}"]
    try:
        tmp = config.REPORTS / "metrics.prom.tmp"
        tmp.write_text("\n".join(L) + "\n")
        tmp.replace(config.REPORTS / "metrics.prom")
    except OSError:
        pass
