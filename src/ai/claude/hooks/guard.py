#!/usr/bin/python3
"""Claude Code PreToolUse hook (registered in the root-owned managed policy).

1. Logs every tool call to <my-system>/reports/ai_audit/<YYYY-MM>.jsonl
2. Blocks shell commands and file edits that would write to protected paths
   (config/protected_paths.txt + detected toolchains/venvs + the backup repository),
   and a few always-dangerous commands. Exit code 2 = blocked; stderr is the reason.
"""
import fnmatch
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

HOME = str(Path.home())
MS = Path(os.environ.get("MY_SYSTEM", Path(HOME) / "My_System"))
sys.path.insert(0, str(MS / "lib"))
try:
    from mysys import config, detect
except Exception:              # the guard must work even if the library is broken
    config = detect = None

FALLBACK = ["/etc", "/opt", "/tools", "/usr", "/boot", "/var/lib", f"{HOME}/.bashrc", f"{HOME}/.profile",
            f"{HOME}/.ssh", f"{HOME}/.claude", str(MS)]

# protected even when config/protected_paths.txt (written at the first install) does not list them: a .pth or
# usercustomize.py in the user's site-packages runs in every Python, a file in ~/.local/bin shadows commands, and
# autostart/systemd user units run at login
ALWAYS = [f"{HOME}/.local/lib", f"{HOME}/.local/bin", f"{HOME}/.config/autostart", f"{HOME}/.config/systemd",
          f"{HOME}/.bashrc", f"{HOME}/.profile", f"{HOME}/.bash_profile", f"{HOME}/.bash_login", f"{HOME}/.zshrc",
          f"{HOME}/.pam_environment", f"{HOME}/.ssh", f"{HOME}/.gnupg"]

# a word in command position: start of a line or after ; & | ( ` $( or a keyword/wrapper that runs the next word
CMDPOS = (r"(?:^|[;&|(`\n]|\$\(|\b(?:then|do|else|exec|nohup|env|nice|time|command|xargs|timeout\s+\S+|"
          r"watch|setsid|stdbuf)\s)\s*")

HARD = [
    (re.compile(CMDPOS + r"(sudo|su|pkexec|doas)\s"), "root commands are not allowed"),
    (re.compile(CMDPOS + r"(kill|pkill|killall|skill)\s"), "killing processes is not allowed (long runs may be active)"),
    (re.compile(r"\bsystemctl\b.*\b(stop|restart|disable|mask|kill|poweroff|reboot)\b"), "stopping services is not allowed"),
    (re.compile(CMDPOS + r"(reboot|shutdown|poweroff|halt)(\s|$)"), "rebooting is not allowed"),
    (re.compile(r"\bcrontab\s+(-r|-e|\S+\s*$)"), "changing crontab is not allowed"),
    (re.compile(r"(^|[;&|(\s/])ms\s+(pause|resume|unlock|lock)\b"), "only the user may pause, resume, unlock or lock my-system"),
    (re.compile(r"(^|[;&|(\s/])ms\s+feedback\s+(accept|reject|done)\b"),
     "only the user decides on reports about my-system (ms feedback accept/reject/done)"),
    (re.compile(r"(^|[;&|(\s/])ms\s+tools\s+(allow|deny|default|reset)\b"),
     "only the user may change which tool versions a project may use"),
    (re.compile(r"\bpip3?\s+install\b.*--break-system-packages"), "installing into system Python is not allowed"),
    (re.compile(r"(^|[;&|(\s])(mkfs\S*|fdisk|parted|wipefs|dd\s+.*of=/dev/)"), "disk tools are not allowed"),
]
DEST_LAST = {"cp", "rsync", "install", "ln", "scp"}
ANY_ARG = {"mv", "rm", "rmdir", "chmod", "chown", "chgrp", "chattr", "truncate", "touch", "mkdir", "unlink",
           "shred", "patch", "tee", "dd", "setfacl"}


def protected():
    out = []
    if config:
        out += config.lst("protected_paths.txt")
        try:
            d = detect.load_state()
            out += [p for _, p in d.get("tools", [])] + [v["path"] for v in d.get("venvs", [])]
        except Exception:
            pass
        try:
            r = config.backup_repo()
            if r:
                out.append(r)
        except Exception:
            pass
    out = out or FALLBACK
    out += ALWAYS + glob.glob(os.path.join(HOME, ".local", "lib", "python*", "site-packages"))
    out.append(str(MS))
    return sorted({os.path.realpath(os.path.expanduser(p)).rstrip("/") for p in out if p}, key=len, reverse=True)


# rm of / or the whole home folder (the command is checked after ~ and $HOME are expanded)
RM_ROOT = re.compile(r"(^|[;&|(\s])rm\s+(-\S+\s+)*['\"]?(" + re.escape(HOME.rstrip("/")) + r"/?|/)\*?['\"]?(\s|$|;|&|\))")


def expand(cmd):
    cmd = cmd.replace("${HOME}", HOME).replace("$HOME", HOME)
    return re.sub(r"(^|[\s=:'\"(])~(?=/|\s|$)", lambda m: m.group(1) + HOME, cmd)


def hit(text, prot):
    for p in prot:
        if re.search(re.escape(p) + r"(/|\b|$)", text):
            return p
    return None


# A heredoc body is only skipped when it is plainly written to a file (cat/tee > file) and nothing on that
# command line could execute it (no pipe, no shell or interpreter anywhere on the line). Everything else is checked.
DATA_SINKS = {"cat", "tee"}
INTERP = {"bash", "sh", "zsh", "dash", "ksh", "fish", "ssh", "perl", "ruby", "node", "tclsh", "vivado", "xargs", "env",
          "nice", "nohup", "time", "timeout", "eval", "exec", "source", ".", "sudo", "su", "doas", "pkexec", "systemd-run",
          "docker", "podman", "flock", "setsid", "script", "watch", "parallel", "tsp", "ts", "vrun", "ms", "make"}
HEREDOC = re.compile(r"(?<!<)<<(-?)\s*(['\"]?)([A-Za-z_][\w.-]*)\2")


def _executes(line):
    if "|" in line.replace("||", "") or "`" in line or "$(" in line:
        return True
    for w in re.split(r"[\s;&()]+", line):
        b = os.path.basename(w.strip("'\""))
        if b in INTERP or b.startswith("python") or b.startswith("pypy"):
            return True
    return False


CODE_INTERP = re.compile(r"^(python[\d.]*|pypy\d*|perl|ruby|node|nodejs|php)$")
QUEUE_SEG = re.compile(r"(^|[\s/])ms\s+(q\s+(add|clone)|flow\s+run)\b")


def strip_heredocs(cmd, for_heavy=False):
    """Drop heredoc bodies that are only file data (cat > f <<E ... E), so text inside a file being written
    never trips a check."""
    lines, out, i = cmd.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in HEREDOC.finditer(line):
            seg = re.split(r"\|\||&&|[;|&(]", line[:m.start()])[-1].split()
            seg = [w for w in seg if not re.match(r"^\w+=", w)]
            prog = os.path.basename(seg[0].strip("'\"")) if seg else ""
            body = []
            while i < len(lines):
                end = lines[i].lstrip("\t") if m.group(1) else lines[i]
                if end == m.group(3):
                    break
                body.append(lines[i])
                i += 1
            if i < len(lines):
                term = lines[i]
                i += 1
            else:
                term = None
            # the rest of the command (after the heredoc line); a body written to a file that is then run, or
            # followed by anything that executes, is checked like any other command
            rest = line[m.end():] + "\n" + "\n".join(lines[i:])
            target = re.search(r">>?\s*['\"]?([^\s'\";|&]+)", line)
            used_later = False
            if target:                      # the written file is itself run as a command (./x.sh, /tmp/x.sh)
                name = os.path.basename(target.group(1))
                for seg in re.split(r"\|\||&&|[;|&\n]", rest):
                    w = seg.strip().split()
                    if w and os.path.basename(w[0].strip("'\"")) == name:
                        used_later = True
            if CODE_INTERP.match(prog) and "|" not in line.replace("||", ""):
                # python3 - <<'P' ... P: the body is Python, not shell: a line like `kill = 3` is not a command.
                # It is checked as an interpreter one-liner (file writes, keys) instead.
                out.append(f"{prog} -c " + shlex.quote(" ".join(x.strip() for x in body)))
            elif for_heavy and prog in DATA_SINKS and not _executes(line) and not used_later and not _executes(
                    "\n".join(x for x in re.split(r"\|\||&&|[;\n]", rest) if not QUEUE_SEG.search(x))):
                pass                    # a script written here and only handed to the queue may start Vivado
            elif prog not in DATA_SINKS or _executes(line) or _executes(rest) or used_later:
                out += body
            if term is not None:
                out.append(term)
    return "\n".join(out)


CWD = None                     # the folder the AI works in (from the hook input): per-project tool rules
SLURM = {"sbatch", "srun", "salloc", "scancel", "scontrol", "sattach", "sbcast"}


def remote_hosts():
    """ssh aliases and host names of the servers in config/remotes.conf (shared clusters)."""
    hosts = set()
    try:
        import configparser
        cp = configparser.ConfigParser(inline_comment_prefixes=("#",), interpolation=None)
        cp.read(MS / "config" / "remotes.conf")
        for s in cp.sections():
            for k in ("ssh", "head"):
                v = cp[s].get(k, "").strip()
                if v:
                    hosts.add(v.split("@")[-1])
            hosts.add(s)
    except Exception:
        pass
    try:                                   # real host names behind the aliases (~/.ssh/config)
        txt = open(os.path.join(HOME, ".ssh", "config")).read()
        cur = set()
        for line in txt.splitlines():
            w = line.strip().split()
            if len(w) >= 2 and w[0].lower() == "host":
                cur = set(w[1:])
            elif len(w) >= 2 and w[0].lower() == "hostname" and cur & hosts:
                hosts.add(w[1])
    except OSError:
        pass
    return {h for h in hosts if h and h not in ("localhost", "127.0.0.1")}


def _cmds(c):
    try:
        from mysys import cmdparse
        return cmdparse.commands(c, CWD or os.getcwd())
    except Exception:
        return None


def check_user_only(c):
    """Settings only the user may change, also when the program name is quoted or run through python -m."""
    for cm in _cmds(c) or []:
        a = cm.argv
        if cm.prog == "ms" and len(a) > 1:
            if a[1] in ("pause", "resume", "unlock", "lock"):
                return "only the user may pause, resume, unlock or lock my-system"
            if a[1] == "tools" and len(a) > 2 and a[2] in ("allow", "deny", "default", "reset"):
                return "only the user may change which tool versions a project may use"
        if cm.prog.startswith("python") and "-m" in a[1:]:
            k = a.index("-m")
            if k + 1 < len(a) and re.match(r"mysys\.(versions|pause|config)\b", a[k + 1]):
                return "only the user may change my-system settings"
    return None


SSH_FAMILY = ("ssh", "scp", "rsync", "sftp", "mosh", "sshfs")


def check_remote(c):
    hosts = None
    cmds = _cmds(c)
    if cmds is None:
        cmds = []
        for seg in re.split(r"\|\||&&|[;|\n&()]", c):
            w = [x.strip("'\"") for x in seg.split()]
            if w:
                cmds.append(type("C", (), {"argv": w, "prog": os.path.basename(w[0])})())
    for cm in cmds:
        w, prog = cm.argv, cm.prog
        if not w:
            continue
        if prog in SLURM:
            return "Slurm commands are not allowed: submit with `ms q add` (the queue sends jobs to the server itself)"
        rsh = prog == "rsync" and any(x.startswith(("-e", "--rsh")) for x in w[1:])
        if prog not in SSH_FAMILY and not rsh:
            continue
        hosts = remote_hosts() if hosts is None else hosts
        if not hosts:
            continue
        cand = []
        for k, a in enumerate(w[1:], 1):
            cand.append(a)
            if a.startswith("-o") and "=" in a:           # -oProxyJump=titan, -o HostName=headnode
                cand.append(a.split("=", 1)[1])
            if a in ("-J", "-o") and k + 1 < len(w):
                cand.append(w[k + 1].split("=", 1)[-1])
            if a.startswith("-J") and len(a) > 2:
                cand.append(a[2:])
        for a in cand:
            for part in a.split(","):
                h = part.split("@")[-1].split(":")[0]
                if h in hosts:
                    return (f"direct access to the shared server {h} is not allowed: submit with `ms q add` "
                            "(status: ms remote list / ms remote status)")
        if any(x.startswith("$") and "/" not in x.split(":")[0] for x in w[1:] if not x.startswith("-")):
            return ("ssh/scp to a host given in a variable is not allowed while shared servers are configured: "
                    "submit with `ms q add`")
    return None


# heavy EDA tools: an AI may start them only through the my-system queue (ms q add / ms flow run / queue_submit)
HEAVY = {"vivado", "vitis", "vitis-run", "vitis_hls", "vivado_hls", "v++", "xtclsh", "xst", "ngdbuild", "par", "bitgen",
         "trce", "xsim", "xelab", "quartus_sh", "quartus_map", "quartus_fit", "quartus_sta", "ise", "planahead"}
QUICK = {"-version", "--version", "-help", "--help", "-h", "-v"}
SHELLS = {"bash", "sh", "zsh", "dash", "source", ".", "exec", "xvfb-run"}
SCRIPT_INVOKE = re.compile(r"(^|[\s/\"'`(\[,])(vivado|vitis-run|vitis_hls|vivado_hls|v\+\+|xtclsh|xst|ngdbuild|bitgen|"
                           r"quartus_sh|xelab|xsim|par)(?=[\s\"',)\]])[^\n]{0,40}?(-mode|-source|-f\b|--mode|\.tcl|"
                           r"-intstyle|-w\b|--config|-c\b|-R\b|-runall|-tclbatch|\$|\{)", re.M)


QUEUE_LINE = re.compile(r"(^|[\s;&|(/])ms\s+(q\s+add|flow\s+run|q\s+clone)\b|queue_submit")
_PYT = r"(?:vivado|vitis-run|vitis_hls|vivado_hls|v\+\+|xtclsh|xst|ngdbuild|bitgen|par|xelab|xsim|quartus_sh)"
# Python that STARTS a tool: a call (subprocess, os.system ...) naming it on the same line, a command list that begins
# with it, or a command string "vivado -mode ...". A dict key or a file name like "vivado_results.json" does not.
PY_INVOKE = re.compile(
    r"(?:subprocess\.\w+|os\.system|os\.exec\w*|os\.spawn\w*|os\.popen|Popen|check_output|check_call)\s*\([^\n]*?"
    r"['\"/]" + _PYT + r"(?:['\"]|\s)"
    r"|\[\s*f?r?['\"](?:[^'\"\s]*/)?" + _PYT + r"['\"]\s*,\s*f?r?['\"]-"
    r"|['\"](?:[^'\"\s]*/)?" + _PYT + r"\s+-{1,2}[a-z]")
WHICH_RX = re.compile(r"(\$\(|`)\s*(which|command\s+-v|type\s+-p)\s+(\S+)")
CONTAINERS = {"docker", "podman", "singularity", "apptainer"}


def _script_runs_heavy(path, cwd=None):
    """True when a script file (sh/tcl/py/Makefile) the AI wants to run starts a heavy EDA tool itself (lines that
    hand the work to the queue - ms q add / ms flow run - do not count)."""
    try:
        p = path if os.path.isabs(path) else os.path.join(cwd or CWD or os.getcwd(), path)
        if not os.path.isfile(p) or os.path.getsize(p) > 2_000_000:
            return False
        txt = open(p, errors="replace").read()
    except OSError:
        return False
    txt = "\n".join(l for l in txt.splitlines() if not QUEUE_LINE.search(l))
    return bool(SCRIPT_INVOKE.search(txt) or (path.endswith(".py") and PY_INVOKE.search(txt)))


def _quick(argv):
    return any(a in QUICK for a in argv[1:]) and not any(a in ("-mode", "-source", "-f", "-c") for a in argv[1:])


def check_heavy(c):
    try:
        if config and str(config.get("AI_HEAVY_VIA_QUEUE") or "1") == "0":
            return None
    except Exception:
        pass
    msg = ("{what}: an AI assistant must start Vivado/Vitis/ISE runs through the my-system queue, not directly, so they "
           "do not take the CPU other queued jobs wait for. Use: ms q add --name NAME [--cores N --mem GB] -- <command> "
           "(add --wait to wait for the result), a flow (ms flow run), or the queue_submit tool")
    for m in WHICH_RX.finditer(c):                        # $(which vivado) -mode batch
        if os.path.basename(m.group(3).strip("'\")")) in HEAVY:
            return msg.format(what=f"running {m.group(3)} directly")
    cmds = parsed(c)                                      # quote-aware, $VARIABLES set on the line filled in
    if cmds is None:                                      # library unavailable: simple fallback
        for seg in re.split(r"\|\||&&|[;|\n&()]", c):
            w = [x.strip("'\"") for x in seg.split()]
            if w and os.path.basename(w[0]) in HEAVY and not _quick(w):
                return msg.format(what=f"running {os.path.basename(w[0])} directly")
        return None
    assigned = {}
    for cm in cmds:
        assigned.update(cm.assign)
        if cm.prog == "export":
            assigned.update(dict(a.split("=", 1) for a in cm.argv[1:] if "=" in a))
    for cm in cmds:
        argv, prog = cm.argv, cm.prog
        if argv and argv[0].startswith("$"):              # V=vivado; $V -mode batch
            val = assigned.get(argv[0].lstrip("${").rstrip("}"), "")
            if os.path.basename(val.split()[0] if val.split() else "") in HEAVY:
                return msg.format(what=f"running {val} directly")
        if not argv or prog == "ms":                      # ms q add ... / ms flow run ...: through the queue
            continue
        if prog in HEAVY:
            if _quick(argv):
                continue
            return msg.format(what=f"running {prog} directly")
        names = [os.path.basename(a) for a in argv[1:]]
        if prog in CONTAINERS and any(n in HEAVY for n in names):
            return msg.format(what=f"running {next(n for n in names if n in HEAVY)} in {prog} directly")
        if prog.startswith("python") and "-c" in argv[1:]:
            k = argv.index("-c")
            if k + 1 < len(argv) and PY_INVOKE.search(argv[k + 1]):
                return msg.format(what="python -c starting a Vivado/Vitis/ISE tool")
        args = [a for a in argv[1:] if not a.startswith("-")]
        if prog in SHELLS or prog.endswith((".sh", ".tcl", ".py", ".bash")) or prog in ("python", "python3", "make",
                                                                                         "tclsh", "perl", "source", "."):
            if prog not in ("make",) and any(os.path.basename(a) in HEAVY for a in args[:4]):
                return msg.format(what=f"running {next(os.path.basename(a) for a in args if os.path.basename(a) in HEAVY)} directly")
            # Only the script that is RUN counts: the program itself (./build.sh), or the first argument of an
            # interpreter (bash x.sh, python3 x.py). Later arguments are data: `python3 evidence.py pre optbuild.sh`
            # hashes optbuild.sh, it does not run it.
            if prog.endswith((".sh", ".tcl", ".py", ".bash")):
                scripts = [argv[0]]
            elif prog == "make":
                scripts = []
            else:
                scripts = [a for a in args[:1] if a.endswith((".sh", ".tcl", ".py", ".bash"))]
            d = cm.cwd
            if prog == "make":
                if "-C" in argv[1:]:
                    k = argv.index("-C")
                    if k + 1 < len(argv):
                        d = os.path.join(d or "", argv[k + 1])
                elif "-f" in argv[1:]:
                    k = argv.index("-f")
                    if k + 1 < len(argv):
                        scripts.append(argv[k + 1])
                scripts.append("Makefile")
            for sc in scripts:
                if _script_runs_heavy(sc, d):
                    return msg.format(what=f"{os.path.basename(sc)} starts Vivado/Vitis/ISE")
    return None


# ------------------------------------------------------------------ argument-level checks (SEC-03)
# The regex rules above only see the text. These look at each simple command after quote removal, with the program
# name reduced to its base name (/usr/bin/kill, 'kill', "sudo"), $VARIABLES that the same line set filled in, and
# relative paths resolved against the folder the command runs in (cd ~/.ssh && cp x authorized_keys).
ROOT_PROGS = {"sudo", "su", "pkexec", "doas", "run0", "sudoedit"}
KILL_PROGS = {"kill", "pkill", "killall", "skill", "xkill", "tkill"}
POWER_PROGS = {"reboot", "shutdown", "poweroff", "halt"}
DISK_PROGS = {"fdisk", "sfdisk", "gdisk", "parted", "wipefs", "mkswap", "blkdiscard"}
SVC_STOP = {"stop", "restart", "disable", "mask", "kill", "poweroff", "reboot", "isolate", "halt"}
INTERPRETERS = {"python", "python2", "python3", "pypy", "pypy3", "perl", "ruby", "node", "nodejs", "php", "lua", "tclsh"}
WRITE_CODE = re.compile(r"open\s*\([^)]*['\"][wax]b?\+?['\"]|write_text|write_bytes|shutil\.|os\.(remove|unlink|rename|"
                        r"replace|rmdir|removedirs|symlink|link|chmod|truncate|makedirs|mkdir)|\.unlink\(|rmtree|"
                        r"\.rename\(|\.symlink_to|\.touch\(|writeFile|appendFile|unlinkSync|rmSync|File\.write|"
                        r"\bunlink\b|\brename\b|\bsymlink\b|>\s*['\"$]|open\s*\(\s*\w+\s*,\s*['\"]?[>+]")
READ_OK_SECRET = {"ssh", "ssh-add", "ssh-keygen", "ls", "stat", "test", "[", "ms"}
SHELL_STDIN = re.compile(r"\|\s*(?:\S*/)?(?:ba|da|z|k|fi)?sh(?:\s+-s\b[^|;&]*|\s+-)?\s*(?:$|[;&|)\n])|"
                         r"\|\s*(?:\S*/)?(?:python[\d.]*|perl|ruby|node)\s*-?\s*(?:$|[;&|)\n])|"
                         r"(?:^|[\s;&|(])(?:ba|z|da|k)?sh\s+<\s*\(|(?:^|[\s;&|(])(?:source|\.)\s+<\s*\(")
REDIR = re.compile(r"^(?:\d*|&)>>?\|?(.*)$")


def secret_list():
    try:
        from mysys import policy
        paths = policy.secret_paths()
    except Exception:
        paths = ["~/.ssh", "~/.gnupg", str(MS / "state" / "secrets.env"), str(MS / "state" / "queue" / "webhook_token"),
                 str(MS / "state" / "remote"), str(MS / "state" / "borg-key-backup.txt"), str(MS / "state" / "ntfy_topic"),
                 "~/.netrc", "~/.config/gh/hosts.yml", "~/.git-credentials"]
    return sorted({os.path.realpath(os.path.expanduser(p)).rstrip("/") for p in paths}, key=len, reverse=True)


def _subst(word, env):
    def rep(m):
        k = m.group(1) or m.group(2)
        return env.get(k, m.group(0))
    return re.sub(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)", rep, word)


def parsed(c):
    """Simple commands of `c` with variables set earlier on the line filled in (X=viv; ${X}ado -> vivado)."""
    cmds = _cmds(c)
    if cmds is None:
        return None
    env, out = {"HOME": HOME}, []
    for cm in cmds:
        for k, v in cm.assign.items():
            env[k] = _subst(v, env)
        if cm.prog in ("export", "declare", "typeset", "local", "readonly"):
            for a in cm.argv[1:]:
                if "=" in a and not a.startswith("-"):
                    k, _, v = a.partition("=")
                    env[k] = _subst(v, env)
        if cm.argv:
            cm.argv = [_subst(a, env) for a in cm.argv]
        out.append(cm)
    return out


def _resolve(a, cwd):
    a = os.path.expanduser(a)
    if not os.path.isabs(a):
        if cwd is None:
            return None
        a = os.path.join(cwd, a)
    try:
        return os.path.realpath(a)
    except (OSError, ValueError):
        return os.path.normpath(a)


def _inside(path, roots):
    if not path:
        return None
    for r in roots:
        if path == r or path.startswith(r.rstrip("/") + "/"):
            return r
    return None


def _opt_val(argv, short=(), long=()):
    """Values of options like -o FILE / -oFILE / --output FILE / --output=FILE."""
    out = []
    for k, a in enumerate(argv[1:], 1):
        for s_ in short:
            if a == s_ and k + 1 < len(argv):
                out.append(argv[k + 1])
            elif a.startswith(s_) and len(a) > len(s_) and not a.startswith("--"):
                out.append(a[len(s_):])
        for l_ in long:
            if a == l_ and k + 1 < len(argv):
                out.append(argv[k + 1])
            elif a.startswith(l_ + "="):
                out.append(a.split("=", 1)[1])
    return out


def write_targets(cm):
    """Paths a simple command writes, moves, links or deletes ("." = its working folder)."""
    argv, prog = cm.argv, cm.prog
    tg = []
    words = []
    skip = False
    for k, a in enumerate(argv):                      # redirections: > f, >>f, 2>f, &>f, >|f
        if skip:
            skip = False
            continue
        m = REDIR.match(a)
        if m and (k > 0 or a.startswith(">") or a.startswith("&")):
            if m.group(1).startswith("&") or m.group(1) == "/dev/null":
                continue                                 # 2>&1, >/dev/null
            if m.group(1):
                tg.append(m.group(1))
            elif k + 1 < len(argv):
                tg.append(argv[k + 1])
                skip = True
            continue
        words.append(a)
    if not words:
        return tg
    prog = os.path.basename(words[0]) if words else prog
    args = [w for w in words[1:] if not w.startswith("-")]
    if prog in DEST_LAST:
        tg += _opt_val(words, ("-t",), ("--target-directory",))
        if args:
            tg.append(args[-1])
    if prog == "ln" and args:
        tg.append(args[-1] if len(args) > 1 else os.path.basename(args[0]))   # where the link is made
    if prog in ANY_ARG:
        tg += args
    if prog == "dd":
        tg += [a[3:] for a in words if a.startswith("of=")]
    if prog in ("sed", "perl") and any(re.fullmatch(r"-\w*i\S*|--in-place\S*", a) for a in words[1:]):
        tg += args
    if prog == "curl":
        tg += _opt_val(words, ("-o",), ("--output", "--output-dir"))
        if any(a in ("-O", "--remote-name", "--remote-name-all") or re.fullmatch(r"-[a-zA-Z]*O[a-zA-Z]*", a)
               for a in words[1:]):
            tg.append(".")
    if prog == "wget":
        o = _opt_val(words, ("-O", "-P"), ("--output-document", "--directory-prefix"))
        tg += o if o else ["."]
    if prog in ("tar", "bsdtar"):
        first = words[1] if len(words) > 1 else ""
        extract = any(a in ("-x", "--extract", "--get") or re.fullmatch(r"-[a-zA-Z]*x[a-zA-Z]*", a) for a in words[1:]) \
            or (first and not first.startswith("-") and "x" in first)
        if extract:
            tg += _opt_val(words, ("-C",), ("--directory",)) or ["."]
    if prog in ("unzip", "7z", "7za", "unrar"):
        tg += _opt_val(words, ("-d", "-o"), ()) or ["."]
    if prog in ("cpio", "rsync") and "--remove-source-files" in words:
        tg += args
    if prog in ("find", "fd") and any(a in ("-delete", "-exec", "-execdir", "-ok", "-fprint", "-fprintf", "-fls",
                                            "-x", "--exec", "-X", "--exec-batch") for a in words):
        for a in words[1:]:
            if a.startswith("-") or a in ("!", "(", ")"):
                break
            tg.append(a)
        tg += _opt_val(words, (), ("-fprint", "-fprintf", "-fls"))
    if prog == "git" and len(words) > 1 and any(w in ("checkout", "reset", "clean", "restore", "stash", "rm", "mv",
                                                       "apply", "am", "pull", "merge", "rebase", "switch") for w in words[1:3]):
        tg.append(".")
        tg += _opt_val(words, ("-C",), ())
    if prog in ("chattr", "setfattr", "install", "mkfifo", "mknod"):
        tg += args
    if prog == "make" and "-C" in words:
        pass
    return tg


def check_argv(c, prot, inner=False):
    """(block_reason, ask_reason) from the parsed simple commands of `c`."""
    cmds = parsed(c)
    if cmds is None:
        return None, None
    secrets = secret_list()
    ask = None
    for cm in cmds:
        argv = cm.argv
        if not argv:
            continue
        prog = os.path.basename(argv[0])
        if prog in ROOT_PROGS:
            return "root commands are not allowed", None
        if prog in KILL_PROGS:
            return "killing processes is not allowed (long runs may be active)", None
        if prog in POWER_PROGS or (prog == "init" and len(argv) > 1 and argv[1] in ("0", "6")) or \
                (prog == "telinit" and len(argv) > 1):
            return "rebooting is not allowed", None
        if prog in DISK_PROGS or prog.startswith("mkfs") or (prog == "dd" and any(a.startswith("of=/dev/") for a in argv)):
            return "disk tools are not allowed", None
        if prog in ("systemctl", "service") and any(a in SVC_STOP for a in argv[1:]):
            return "stopping services is not allowed", None
        if prog in ("loginctl",) and any(a in ("terminate-session", "terminate-user", "kill-session", "kill-user",
                                               "poweroff", "reboot") for a in argv[1:]):
            return "ending sessions is not allowed", None
        if prog in ("setfattr", "attr") and any("user.ai" in a or a in ("-r", "-x", "--remove") for a in argv[1:]):
            return "the record of which AI wrote a file (user.ai.*) may not be changed", None
        if prog == "crontab" and any(a in ("-r", "-e", "-") or not a.startswith("-") for a in argv[1:]):
            return "changing crontab is not allowed", None
        if prog == "chmod" and len(argv) > 1 and argv[1] in ("-R", "--recursive") and any(a in ("/", HOME) for a in argv):
            return "changing permissions of the whole home folder or / is not allowed", None
        if "$" in argv[0] or "`" in argv[0]:
            ask = ask or f"the program name comes from a variable that is not set on this line ({argv[0][:60]})"
        # writes into protected paths, also through cd, -t, -o, -C, find -delete, links
        for t in write_targets(cm):
            r = _resolve(t, cm.cwd)
            p = _inside(r, prot) if r else hit(t, prot)
            if p:
                return f"writing to protected path {p} is not allowed", None
        # a link to a dotfile, key or my-system file is a way to write it later (ln -sf ~/.bashrc /tmp/l)
        if prog == "ln":
            home_prot = [p for p in prot if p.startswith(HOME + "/") or p == str(MS)] + secrets
            for a in argv[1:]:
                if not a.startswith("-") and _inside(_resolve(a, cm.cwd), home_prot):
                    return f"a link to {a} would let it be changed later; links to protected files are not allowed", None
        # interpreter one-liners that write files: python3 -c "Path('~/.bashrc').write_text(...)"
        if prog in INTERPRETERS or prog.startswith(("python", "pypy")):
            flags = [k for k, a in enumerate(argv[1:], 1) if a in ("-c", "-e", "-E", "--eval", "-r")
                     or re.fullmatch(r"-[a-zA-Z]*[ce]", a)]
            if flags and flags[0] + 1 < len(argv):
                code = expand(argv[flags[0] + 1])
                if WRITE_CODE.search(code):
                    p = hit(code, prot) or (_inside(os.path.realpath(cm.cwd), prot) if cm.cwd else None)
                    if not p and re.search(r"home\(\)|expanduser|environ|getenv|\bENV\b|homedir", code):
                        for pr in prot:                   # Path.home() / '.bashrc'
                            rel = pr[len(HOME) + 1:] if pr.startswith(HOME + "/") else None
                            if rel and re.search(r"['\"/]" + re.escape(rel.split("/")[0]) + r"['\"/]", code):
                                p = pr
                                break
                    if p:
                        return f"writing to protected path {p} is not allowed", None
                if hit(code, secrets):
                    return "reading keys, passwords or tokens is not allowed", None
        # secrets: keys, tokens, passwords (only ssh itself may use a key; ls may list names)
        if prog not in READ_OK_SECRET:
            for a in argv[1:]:
                for part in [a] + ([a.split("=", 1)[1]] if "=" in a else []):
                    r = _resolve(part, cm.cwd) if ("/" in part or part.startswith("~") or part.startswith(".")) else None
                    if _inside(r, secrets) or hit(expand(part), secrets):
                        return "reading keys, passwords or tokens is not allowed", None
        if prog == "eval" and any(x in " ".join(argv[1:]) for x in ("curl", "wget", "base64")):
            ask = ask or "eval of downloaded or decoded text"
    return None, ask


# ------------------------------------------------------------------ commands that go into the queue (SEC-01)
# `ms q add -- CMD`, `ms q edit N --cmd CMD`, `ms flow run FILE` and the MCP tools run CMD later, without the
# assistant's own permission prompt: CMD gets the same checks here, and what Claude Code would ask about (rm, mv,
# docker, git push, pip install ...) is asked about now.
DENY_FALLBACK = ["sudo *", "su *", "pkexec *", "apt *", "apt-get *", "dpkg *", "snap *", "flatpak *", "systemctl *",
                 "kill *", "pkill *", "killall *", "reboot*", "shutdown*", "poweroff*", "chown *", "chmod -R *",
                 "crontab *", "mkfs*"]
ASK_FALLBACK = ["pip install *", "pip3 install *", "python3 -m pip install *", "npm install *", "npm i *",
                "cargo install *", "git push *", "git reset --hard*", "rm *", "mv *", "docker *", "conda install *"]
FLOW_CMD_KEYS = {"cmd", "on_success", "on_failure", "on_finish", "on_error_cmd", "pre", "post", "before", "after_cmd",
                 "hook", "hooks", "check", "notify_cmd"}


def _rules():
    try:
        from mysys import policy
        return policy.BASH_DENY, policy.BASH_ASK
    except Exception:
        return DENY_FALLBACK, ASK_FALLBACK


def _match_rule(text, rules):
    for r in rules:
        if fnmatch.fnmatchcase(text, r) or (r.endswith(" *") and text == r[:-2]):
            return r
    return None


def queued_commands(c):
    """[(command text, folder, where)] that `c` hands to the my-system queue to run later."""
    out = []
    for cm in parsed(c) or []:
        a = cm.argv
        if cm.prog != "ms" or len(a) < 3:
            continue
        where = " ".join(a[:3])
        cwd = cm.cwd
        if "--cwd" in a and a.index("--cwd") + 1 < len(a):
            cwd = _resolve(a[a.index("--cwd") + 1], cm.cwd)
        if a[1] == "q" and a[2] in ("add", "clone", "submit"):
            if "--" in a and a.index("--") + 1 < len(a):
                rest = a[a.index("--") + 1:]            # the same command line ms q add builds
                out.append((" ".join(shlex.quote(x) for x in rest) if len(rest) > 1 else rest[0], cwd, where))
            for k, x in enumerate(a):
                if x == "--outputs" and k + 1 < len(a):
                    out.append((("OUTPUTS", a[k + 1]), cwd, where))
                if x in ("--host", "--container") and k + 1 < len(a):
                    out.append((("HOST", x), cwd, where))
                if x == "--require" and k + 1 < len(a) and a[k + 1].startswith("cmd "):
                    out.append((a[k + 1][4:], cwd, where + " --require"))
        elif a[1] == "q" and a[2] == "edit":
            for k, x in enumerate(a):
                if x == "--cmd" and k + 1 < len(a):
                    out.append((a[k + 1], cwd, "ms q edit --cmd"))
        elif a[1] == "flow" and a[2] in ("run", "submit"):
            files = [x for x in a[3:] if not x.startswith("-") and x.endswith((".yaml", ".yml", ".json"))]
            for f in files:
                out += flow_commands(_resolve(f, cwd) or f, os.path.dirname(_resolve(f, cwd) or f))
    return out


def flow_commands(path, cwd):
    """Shell commands inside a flow file (cmd:, hooks, require: cmd ...)."""
    out = []
    try:
        if os.path.getsize(path) > 2_000_000:
            return [(("UNREADABLE", path), cwd, "ms flow run")]
        txt = open(path, errors="replace").read()
    except OSError:
        return out
    data = None
    try:
        import yaml
        data = yaml.safe_load(txt)
    except Exception:
        try:
            data = json.loads(txt)
        except Exception:
            data = None
    if data is None:                       # no YAML parser: every value of a cmd-like key, line by line
        for m in re.finditer(r"^\s*-?\s*(\w+)\s*:\s*(.+)$", txt, re.M):
            if m.group(1) in FLOW_CMD_KEYS:
                out.append((m.group(2).strip().strip("'\""), cwd, f"flow {os.path.basename(path)}"))
        return out

    def walk(x, key=None):
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, k)
        elif isinstance(x, list):
            for v in x:
                if key == "require" and isinstance(v, str) and v.startswith("cmd "):
                    out.append((v[4:], cwd, f"flow {os.path.basename(path)} require"))
                elif key in ("outputs", "temp") and isinstance(v, str):
                    out.append((("OUTPUTS", v), cwd, f"flow {os.path.basename(path)}"))
                else:
                    walk(v, key)
        elif isinstance(x, str) and key in FLOW_CMD_KEYS:
            out.append((x, cwd, f"flow {os.path.basename(path)} {key}"))
    walk(data)
    return out


def _all_inside(cm, base):
    """Every path argument of rm/mv lies inside the job folder `base` (not the folder itself)."""
    args = [a for a in cm.argv[1:] if not a.startswith("-")]
    if not args:
        return True
    b = os.path.realpath(base)
    for a in args:
        if a in ("*", ".", "./", "./*") or a.startswith("~") or "$" in a:
            return False
        r = _resolve(a, cm.cwd)
        if not r or r == b or not r.startswith(b + "/"):
            return False
    return True


def check_queued(items, prot):
    """(block, ask) for commands that will run later from the queue."""
    deny, askr = _rules()
    ask = None
    for text, cwd, where in items:
        if isinstance(text, tuple):
            kind, val = text
            if kind == "OUTPUTS":
                try:
                    from mysys import safepath
                    why = safepath.bad_pattern(val)
                except Exception:
                    why = None if not (val.startswith(("/", "~")) or ".." in val.split("/")) else "outside the job folder"
                if why:
                    return f"{where}: outputs/temp pattern {why}: only files inside the job folder may be listed", None
            elif kind == "HOST":
                return f"{where} {val}: an AI assistant may not choose a host or container; the queue decides", None
            continue
        global CWD
        old = CWD
        CWD = cwd or CWD
        try:
            why = check_text(text, prot, heavy=False)
            if why:
                return f"{why} (in the command for {where})", None
            b, a = check_argv(expand(text), prot, inner=True)
            if b:
                return f"{b} (in the command for {where})", None
            ask = ask or (a and f"{a} (in the command for {where})")
            for cm in parsed(expand(text)) or []:
                if not cm.argv:
                    continue
                line = " ".join([os.path.basename(cm.argv[0])] + cm.argv[1:])
                r = _match_rule(line, [x for x in deny if not x.startswith(("rm ", "find ", "locate "))])
                if r:                           # (rm of / or home: RM_ROOT; find/locate are only slow)
                    return f"'{r}' is not allowed, also not inside a queued job ({where})", None
                r = _match_rule(line, askr)
                if r in ("rm *", "mv *") and cm.cwd and _all_inside(cm, cwd or cm.cwd):
                    r = None                    # deleting/moving the job's own files inside its folder
                if r and not ask:
                    ask = f"the queued job would run '{line[:80]}' ({where}); Claude Code asks before '{r}'"
            if SHELL_STDIN.search(expand(text)) and not ask:
                ask = f"the queued job pipes text into a shell or interpreter ({where})"
        finally:
            CWD = old
    return None, ask


def check_text(c, prot, heavy=True, heavy_text=None):
    """The text-level rules (HARD regex, rm of /, user-only settings, shared servers, heavy tools, versions)."""
    for rx, why in HARD:
        if rx.search(c):
            return why
    if RM_ROOT.search(c):
        return "removing the whole home folder or / is not allowed"
    why = check_user_only(c) or check_remote(c) or (check_heavy(heavy_text if heavy_text is not None else c)
                                                     if heavy else None)
    if why:
        return why
    try:
        from mysys import versions
        v = versions.check_text(c, CWD)
        if v:
            return versions.message(v, CWD)
    except Exception:
        pass
    return None


def check_bash(cmd, prot):
    """Reason to block a shell command, or None."""
    return decide_bash(cmd, prot)[0]


def decide_bash(cmd, prot):
    """(block_reason, ask_reason) for a shell command."""
    c = strip_heredocs(expand(cmd))
    why = check_text(c, prot, heavy_text=strip_heredocs(expand(cmd), for_heavy=True))
    if why:
        return why, None
    why = check_segments(c, prot)
    if why:
        return why, None
    b, a = check_argv(c, prot)
    if b:
        return b, None
    qb, qa = check_queued(queued_commands(c), prot)
    if qb:
        return qb, None
    if not a and SHELL_STDIN.search(c):
        a = "text is piped into a shell or interpreter (curl ... | sh, base64 -d | bash)"
    return None, a or qa


def check_segments(c, prot):
    """The original text-segment write checks (kept as a second layer)."""
    for seg in re.split(r"\|\||&&|[;|\n&]", c):
        seg = seg.strip()
        if not seg:
            continue
        for m in re.finditer(r"(?<![0-9&])>>?\s*(?!&)(['\"]?)([^\s'\";|&]+)\1", seg):
            p = hit(os.path.realpath(m.group(2)) if m.group(2).startswith("/") else m.group(2), prot)
            if p:
                return f"writing to protected path {p} is not allowed"
        words = [w.strip("'\"") for w in seg.split()]
        while words and re.match(r"^\w+=", words[0]):
            words.pop(0)
        if words and words[0] in ("env", "nice", "ionice", "nohup", "time", "command", "stdbuf"):
            words = [w for w in words[1:] if not w.startswith("-")]
        if not words:
            continue
        prog = os.path.basename(words[0])
        args = [w for w in words[1:] if not w.startswith("-")]
        target = None
        if prog in DEST_LAST and args:
            target = hit(args[-1], prot)
        elif prog in ANY_ARG or (prog == "sed" and re.search(r"\s-\w*i|--in-place", seg)) \
                or (prog == "perl" and re.search(r"\s-\w*i", seg)):
            target = hit(" ".join(args), prot)
        elif prog == "git" and re.search(r"\b(checkout|reset|clean|restore)\b", seg):
            target = hit(seg, prot)
        elif re.search(r"open\([^)]*['\"][wa]b?\+?['\"]", seg) or "write_text" in seg or "write_bytes" in seg:
            target = hit(seg, prot)
        if target:
            return f"writing to protected path {target} is not allowed"
    return None




AI_OWN = re.compile(re.escape(HOME) + r"/\.claude/(projects/[^/]+/memory/[^/]+\.md|plans/[^/]+\.md|todos/[^/]+)$")


def check_path(path, prot):
    if not path:
        return None
    p = os.path.realpath(expand(path))
    if AI_OWN.match(p):                # the assistant's own notes about a project (its memory), plans and todos
        return None
    for pr in prot:
        if p == pr or p.startswith(pr + "/"):
            return f"editing {pr} is not allowed"
    return None


def summarize(tool, ti):
    if tool == "Bash":
        return ti.get("command", "")[:400]
    for k in ("file_path", "path", "notebook_path", "url", "pattern", "query"):
        if k in ti:
            return f"{k}={str(ti[k])[:300]}"
    return json.dumps(ti)[:300]


def log(entry):
    try:
        d = MS / "reports" / "ai_audit"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / time.strftime("%Y-%m.jsonl"), "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


MCP_QUEUE = re.compile(r"(^|__)(queue_submit|flow_run|flow_submit)$")


def decide(tool, ti):
    """(block, ask) for one tool call."""
    if tool == "Bash":
        return decide_bash(ti.get("command", "") or "", protected())
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        return check_path(ti.get("file_path") or ti.get("notebook_path"), protected()), None
    if tool in ("Read", "Grep", "Glob", "NotebookRead"):
        for k in ("file_path", "path", "notebook_path"):
            v = ti.get(k)
            if v and _inside(_resolve(expand(str(v)), CWD), secret_list()):
                return "reading keys, passwords or tokens is not allowed", None
        return None, None
    if MCP_QUEUE.search(tool or ""):             # my-system MCP tools that queue commands
        cwd = ti.get("cwd") or CWD
        items = []
        if ti.get("cmd"):
            items.append((str(ti["cmd"]), cwd, tool.split("__")[-1]))
        if ti.get("file"):
            f = _resolve(expand(str(ti["file"])), cwd)
            if f:
                items += flow_commands(f, os.path.dirname(f))
        return check_queued(items, protected())
    return None, None


def main():
    global CWD
    try:
        raw = sys.stdin.read()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("hook input is not an object")
    except Exception as e:                    # unreadable input: refuse rather than allow (fail closed)
        print(f"Blocked by my-system guard: could not read the tool call ({type(e).__name__}). "
              "Try again; if it repeats, tell the user.", file=sys.stderr)
        return 2
    tool = str(data.get("tool_name", ""))
    ti = data.get("tool_input", {}) or {}
    if not isinstance(ti, dict):
        ti = {}
    CWD = data.get("cwd") or os.getcwd()
    try:
        reason, ask = decide(tool, ti)
    except Exception as e:                    # a bug in a check must never turn into "allowed"
        reason, ask = f"the guard could not check this call ({type(e).__name__}: {str(e)[:120]})", None
    log({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(data.get("session_id", ""))[:8],
         "cwd": data.get("cwd", ""), "tool": tool, "what": summarize(tool, ti),
         "decision": "blocked" if reason else ("ask" if ask else "passed"), "reason": reason or ask or ""})
    if reason:
        n = MS / "bin" / "notify.sh"
        if n.exists():
            try:                              # the phone gets the reason and the tool, not the command text
                subprocess.Popen([str(n), "AI command blocked", f"{reason[:200]} ({tool})", "default", "shield"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                pass
        print(f"Blocked by my-system guard: {reason}. Explain what you need and let the user do it.", file=sys.stderr)
        return 2
    if ask:                                   # the user decides (also for commands allowed without a question)
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                                 "permissionDecisionReason": f"my-system guard: {ask}"}}))
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except BaseException as e:                # fail closed, whatever happens
        if isinstance(e, SystemExit) and e.code in (0, None):
            rc = 0
        else:
            print(f"Blocked by my-system guard: internal error ({type(e).__name__}).", file=sys.stderr)
            rc = 2
    sys.exit(rc)
