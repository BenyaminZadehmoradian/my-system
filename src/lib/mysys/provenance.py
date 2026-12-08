"""Which AI made which file: exact time, model and effort for every file an AI session writes.

Claude Code hooks call `hook()` (src/ai/claude/hooks/provenance.py):
  SessionStart / PostModelSwitch  remember the session's model
  PreToolUse (Bash)               remember when the command started
  PostToolUse                     record the files the call wrote:
      Write / Edit / MultiEdit / NotebookEdit  the file itself
      Bash   files the command names as output (> f, cp, -o, tee, ...) and new or changed files in its folder
             (not those inside a running queue job's folder, which the job may have written)
      ms q add / ms flow run / MCP queue tools  the queued jobs get the model and effort too
Each record goes to reports/ai_files/YYYY-MM.jsonl (an AI session cannot write there: my-system is protected) and
onto the file itself as extended attributes user.ai.* (getfattr -d FILE; kept while the file stays on this disk).

`ms ai files` lists them, `ms ai who FILE` tells the whole story of one file.
"""
import datetime
import hashlib
import json
import os
import re
import sys
import time

from . import config

LEDGER = config.MS / "reports" / "ai_files"
SESS = config.STATE / "ai_sessions"
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".Xil", ".venv", "venv", ".cache", ".ipynb_checkpoints",
             ".mypy_cache", ".pytest_cache"}
READ_ONLY = {"ls", "cat", "head", "tail", "less", "grep", "rg", "find", "wc", "du", "df", "stat", "file", "echo",
             "printf", "pwd", "cd", "which", "type", "date", "env", "ps", "top", "free", "uptime", "sensors", "diff",
             "cmp", "sort", "uniq", "cut", "awk", "sed", "tr", "jq", "nvidia-smi", "true", "false", "test", "[",
             "sleep", "id", "whoami", "hostname", "uname", "tree", "md5sum", "sha256sum", "realpath", "readlink",
             "basename", "dirname", "getfattr", "ms", "git"}
SCAN_FILES = 20000                  # entries looked at per command, at most
SCAN_SECONDS = 2.0


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


# ------------------------------------------------------------------ model and effort
def _sess_file(sid):
    return SESS / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', str(sid))[:80]}.json"


def _sess_load(sid):
    try:
        return json.loads(_sess_file(sid).read_text())
    except (OSError, ValueError):
        return {}


def _sess_save(sid, d):
    try:
        SESS.mkdir(parents=True, exist_ok=True)
        tmp = _sess_file(sid).with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        os.replace(tmp, _sess_file(sid))
    except OSError:
        pass


def model_from_transcript(path, tail=400_000):
    """The model of the last assistant message in the session's transcript (what really answered)."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - tail))
            text = f.read().decode(errors="replace")
    except (OSError, TypeError):
        return None
    for line in reversed(text.splitlines()):
        if '"model"' not in line or '"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        m = (d.get("message") or {}).get("model") if isinstance(d, dict) else None
        if m and m != "<synthetic>":
            return m
    return None


def who(data):
    """{model, effort, session} for a hook call."""
    sid = data.get("session_id") or ""
    s = _sess_load(sid) if sid else {}
    model = model_from_transcript(data.get("transcript_path")) or s.get("model") or os.environ.get("ANTHROPIC_MODEL")
    eff = data.get("effort")
    effort = (eff.get("level") if isinstance(eff, dict) else eff) or os.environ.get("CLAUDE_EFFORT") or s.get("effort")
    if sid and (model != s.get("model") or effort != s.get("effort")):
        _sess_save(sid, dict(s, model=model, effort=effort, t=time.time()))
    return {"model": model or "unknown", "effort": effort or "unknown", "session": sid[:36]}


# ------------------------------------------------------------------ recording
def _sha(p, limit=64 * 2**20):
    try:
        if os.path.getsize(p) > limit:
            return None
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        return h.hexdigest()
    except OSError:
        return None


def _xattr(p, rec):
    if not hasattr(os, "setxattr"):
        return
    vals = {"user.ai.time": rec["t"], "user.ai.model": rec["model"], "user.ai.effort": rec["effort"],
            "user.ai.session": rec["session"], "user.ai.tool": rec["tool"]}
    try:
        os.getxattr(p, "user.ai.first", follow_symlinks=False)
    except OSError:
        vals["user.ai.first"] = f"{rec['t']} {rec['model']} {rec['effort']}"
    for k, v in vals.items():
        try:
            os.setxattr(p, k, str(v).encode()[:250], follow_symlinks=False)
        except OSError:
            return                                  # a file system without user xattrs (NFS, vfat): ledger only


def record(paths, data, tool, how):
    """Write one ledger line per existing regular file."""
    w = who(data)
    out = []
    for p in dict.fromkeys(paths):
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if not os.path.isfile(p) or os.path.islink(p):
            continue
        new = _is_new(p, dict(data, _how=how))
        rec = {"t": now_iso(), "path": os.path.abspath(p), "action": "created" if new else "changed",
               "tool": tool, "how": how, "model": w["model"], "effort": w["effort"], "session": w["session"],
               "cwd": data.get("cwd") or "", "size": st.st_size, "sha256": _sha(p)}
        out.append(rec)
        _xattr(p, rec)
    if out:
        try:
            LEDGER.mkdir(parents=True, exist_ok=True)
            with open(LEDGER / time.strftime("%Y-%m.jsonl"), "a") as f:
                for r in out:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return out


def _birth(p):
    """When the file was created (statx birth time; None when the file system does not keep it)."""
    try:
        import subprocess
        out = subprocess.run(["stat", "-c", "%.9W", p], capture_output=True, text=True, timeout=5).stdout.strip()
        return float(out) if out and float(out or 0) > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _is_new(p, data):
    """Created by this call: it did not exist when the call started or was born after the call started."""
    pre = data.get("_pre") or {}
    if data.get("_how") == "changed while it ran":
        b = _birth(p)
        if b is not None:
            return b >= pre.get("t", 0) - 0.01
    if "existed" in pre:
        return os.path.abspath(p) not in pre["existed"]
    try:
        os.getxattr(p, "user.ai.first", follow_symlinks=False)
        return False
    except OSError:
        return True


# ------------------------------------------------------------------ Bash: which files did the command write
def _guard():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ms_guard", str(config.MS / "ai" / "claude" / "hooks" / "guard.py"))
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    return g


def named_targets(cmd, cwd):
    """Files the command line names as output (redirections, cp/mv/tee/-o/...), resolved against its folders."""
    try:
        g = _guard()
        g.CWD = cwd
        out = []
        for cm in g.parsed(g.strip_heredocs(g.expand(cmd))) or []:
            if not cm.argv:
                continue
            for t in g.write_targets(cm):
                r = g._resolve(t, cm.cwd or cwd)
                if r and r not in ("/dev/null",):
                    if os.path.isdir(r):
                        continue
                    out.append(r)
        return out
    except Exception:
        return []


def read_only(cmd):
    """True for commands that only look (ls, grep, git status, ms q ...)."""
    try:
        g = _guard()
        cmds = g.parsed(g.strip_heredocs(g.expand(cmd))) or []
    except Exception:
        return False
    if not cmds:
        return True
    for cm in cmds:
        if not cm.argv:
            continue
        prog = os.path.basename(cm.argv[0])
        if prog == "git" and len(cm.argv) > 1 and cm.argv[1] not in ("status", "log", "diff", "show", "branch",
                                                                       "rev-parse", "ls-files", "remote"):
            return False
        if prog == "sed" and any(a.startswith("-i") for a in cm.argv[1:]):
            return False
        if prog not in READ_ONLY:
            return False
        if any(a.startswith(">") or re.match(r"^\d?>", a) for a in cm.argv[1:]):
            return False
    return True


def busy_job_dirs():
    """Folders of queue jobs running right now (their files are the job's, not this command's)."""
    try:
        from . import queue
        return [os.path.realpath(j["cwd"]) for j in queue.all_jobs()
                if j.get("state") in queue.ACTIVE and j.get("cwd") and not j.get("remote")]
    except Exception:
        return []


def changed_since(root, t0, skip_under=()):
    """Regular files under `root` modified at or after t0 (a bounded walk)."""
    out, n, deadline = [], 0, time.time() + SCAN_SECONDS
    skip = [s.rstrip("/") + "/" for s in skip_under]
    root = os.path.realpath(root)
    if root in ("/", os.path.realpath(os.path.expanduser("~"))):
        return out                                  # never walk the whole home folder
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        if any((d + "/").startswith(s) for s in skip):
            dirs[:] = []
            continue
        for f in files:
            n += 1
            p = os.path.join(d, f)
            try:
                if os.lstat(p).st_mtime >= t0:
                    out.append(p)
            except OSError:
                pass
        if n > SCAN_FILES or time.time() > deadline:
            break
    return out


def _pre_file(tuid):
    return SESS / "pending" / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', str(tuid))[:80]}.json"


def _clean_pending():
    """Notes of calls the guard blocked (no PostToolUse follows) are removed after a day."""
    try:
        for e in os.scandir(SESS / "pending"):
            if time.time() - e.stat().st_mtime > 86400:
                os.unlink(e.path)
    except OSError:
        pass


def pre_bash(data):
    """Before a Bash command: remember when it started and which named outputs already existed."""
    if int(time.time()) % 50 == 0:
        _clean_pending()
    tuid = data.get("tool_use_id")
    if not tuid:
        return
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if read_only(cmd):
        return
    cwd = data.get("cwd") or os.getcwd()
    names = named_targets(cmd, cwd)
    try:
        (SESS / "pending").mkdir(parents=True, exist_ok=True)
        _pre_file(tuid).write_text(json.dumps({"t": time.time(), "existed": [p for p in names if os.path.exists(p)]}))
    except OSError:
        pass


EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")


def _edit_path(data):
    ti = data.get("tool_input") or {}
    p = ti.get("file_path") or ti.get("notebook_path")
    if not p:
        return None
    return os.path.abspath(p if os.path.isabs(p) else os.path.join(data.get("cwd") or "", p))


def pre_edit(data):
    tuid, p = data.get("tool_use_id"), _edit_path(data)
    if not tuid or not p:
        return
    try:
        (SESS / "pending").mkdir(parents=True, exist_ok=True)
        _pre_file(tuid).write_text(json.dumps({"t": time.time(), "existed": [p] if os.path.exists(p) else []}))
    except OSError:
        pass


def _take_pre(data):
    tuid = data.get("tool_use_id")
    if not tuid:
        return {}
    try:
        pre = json.loads(_pre_file(tuid).read_text())
        _pre_file(tuid).unlink()
        return pre
    except (OSError, ValueError):
        return {}


def post_bash(data):
    cmd = (data.get("tool_input") or {}).get("command") or ""
    cwd = data.get("cwd") or os.getcwd()
    pre = _take_pre(data)
    if not pre:                                     # read-only command, or no start time known
        return []
    data = dict(data, _pre=pre)
    t0 = pre["t"] - 0.01
    named = [p for p in named_targets(cmd, cwd) if os.path.exists(p)]
    seen = [p for p in changed_since(cwd, t0, busy_job_dirs()) if p not in named]
    return record(named, data, "Bash", "named in the command") + record(seen, data, "Bash", "changed while it ran")


def tag_jobs(data, t0=None):
    """Queue jobs an AI session just added get its model and effort."""
    try:
        from . import queue
    except Exception:
        return
    w = who(data)
    since = (t0 or time.time() - 120) - 2
    try:
        ents = [e for e in os.scandir(queue.JOBS) if e.name.endswith(".json") and e.stat().st_mtime >= since]
    except OSError:
        return
    for e in ents:
        try:
            j = json.loads(open(e.path).read())
        except (OSError, ValueError):
            continue
        if j.get("submitted_by") == "ai" and not j.get("ai_model") and j.get("created", 0) >= since:
            try:
                queue.update(j["id"], ai_model=w["model"], ai_effort=w["effort"], ai_session=w["session"],
                             ai_time=now_iso())
            except Exception:
                pass


def hook(data):
    ev = data.get("hook_event_name")
    tool = data.get("tool_name") or ""
    if ev == "SessionStart":
        sid = data.get("session_id")
        if sid:
            s = _sess_load(sid)
            _sess_save(sid, dict(s, model=data.get("model") or s.get("model"), t=time.time()))
        return
    if ev in ("PostModelSwitch", "PreModelSwitch"):
        sid = data.get("session_id")
        if sid and data.get("to_model"):
            _sess_save(sid, dict(_sess_load(sid), model=data["to_model"], t=time.time()))
        return
    if ev == "PreToolUse" and tool == "Bash":
        pre_bash(data)
        return
    if ev == "PreToolUse" and tool in EDIT_TOOLS:
        pre_edit(data)
        return
    if ev != "PostToolUse":
        return
    ti = data.get("tool_input") or {}
    if tool in EDIT_TOOLS:
        p = _edit_path(data)
        if p:
            pre = _take_pre(data)
            record([p], dict(data, _pre=pre) if pre else data, tool, "written by the tool")
        return
    if tool == "Bash":
        t0 = time.time()
        post_bash(data)
        cmd = ti.get("command") or ""
        if re.search(r"\bms\s+(q\s+(add|clone|submit)|flow\s+run)\b", cmd):
            tag_jobs(data, t0 - 3600)
        return
    if re.search(r"(^|__)(queue_submit|flow_run|flow_submit)$", tool):
        tag_jobs(data)


def main():
    """Entry for the hook script: never blocks and never fails the tool call."""
    try:
        data = json.loads(sys.stdin.read() or "{}")
        if isinstance(data, dict):
            hook(data)
    except Exception:
        pass
    return 0


# ------------------------------------------------------------------ ms ai files / ms ai who
def entries(days=None):
    out = []
    cut = time.time() - days * 86400 if days else 0
    for f in sorted(LEDGER.glob("*.jsonl")):
        for line in open(f, errors="replace"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if cut:
                try:
                    if datetime.datetime.fromisoformat(r["t"]).timestamp() < cut:
                        continue
                except (KeyError, ValueError):
                    continue
            out.append(r)
    return out


def xattrs(p):
    out = {}
    try:
        for k in os.listxattr(p):
            if k.startswith("user.ai."):
                out[k[8:]] = os.getxattr(p, k).decode(errors="replace")
    except OSError:
        pass
    return out


def who_text(path):
    p = os.path.abspath(os.path.expanduser(path))
    L = [p]
    hist = [r for r in entries() if r.get("path") == p]
    for r in hist:
        L.append(f"  {r['t']}  {r['action']:<8} by {r['model']} (effort {r['effort']}) via {r['tool']}"
                 f" — {r.get('how', '')}; session {r.get('session', '')[:8]}, {r.get('size', '?')} bytes")
    cur = _sha(p)
    if hist and cur and hist[-1].get("sha256") and cur != hist[-1]["sha256"]:
        L.append("  changed after the last AI write (by you or a program): the content is no longer what the AI wrote")
    x = xattrs(p)
    if x:
        L.append("  on the file: " + ", ".join(f"{k}={v}" for k, v in sorted(x.items())))
    if not hist and not x:
        job = _job_for(p)
        L.append(job or "  no AI record: not written by an AI session since this was installed (or moved here)")
    return "\n".join(L)


def _job_for(p):
    """A queued AI job that was running in this file's folder when the file was last changed."""
    try:
        from . import queue
        mt = os.path.getmtime(p)
    except Exception:
        return None
    best = None
    for j in queue.all_jobs():
        if j.get("submitted_by") != "ai" or not j.get("cwd") or not j.get("started"):
            continue
        cwd = os.path.realpath(j["cwd"])
        if not os.path.realpath(p).startswith(cwd + "/"):
            continue
        if j["started"] - 5 <= mt <= (j.get("ended") or time.time()) + 300:
            best = j
    if best:
        return (f"  written by queue job #{best['id']} {best.get('name', '')}, added by an AI session: "
                f"{best.get('ai_model', 'model not recorded')} (effort {best.get('ai_effort', '?')}), "
                f"added {time.strftime('%Y-%m-%d %H:%M', time.localtime(best.get('created', 0)))}")
    return None


def files_text(args):
    days, model, under = 7, None, None
    a = list(args)
    while a:
        x = a.pop(0)
        if x == "--days" and a:
            days = float(a.pop(0))
        elif x == "--all":
            days = None
        elif x == "--model" and a:
            model = a.pop(0)
        else:
            under = os.path.abspath(os.path.expanduser(x))
    rows = [r for r in entries(days) if (not model or model in r.get("model", ""))
            and (not under or r.get("path", "").startswith(under.rstrip("/") + "/") or r.get("path") == under)]
    if not rows:
        return "no files written by AI sessions" + (f" in the last {days:g} days" if days else "")
    L = [f"{'time':<29} {'action':<8} {'model':<20} {'effort':<7} file"]
    for r in rows[-500:]:
        L.append(f"{r['t']:<29} {r['action']:<8} {r['model'][:20]:<20} {r['effort'][:7]:<7} {r['path']}")
    if len(rows) > 500:
        L.append(f"... {len(rows) - 500} earlier ones (narrow it: ms ai files FOLDER --days N)")
    return "\n".join(L)
