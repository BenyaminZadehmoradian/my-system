"""The one-minute watcher (`ms watch`). Reads the system, writes only into ~/My_System.

Per tick:
  * root disk: fast-fill and nearly-full alerts
  * CPU temperature alert
  * long jobs (via plugins): start/finish tracking, per-job CPU use, error alerts at once,
    one summary per batch folder, results extraction to reports/results.csv
  * CPU overload advice (load/threads above OVERLOAD_RATIO for OVERLOAD_MINUTES)
  * "good moment to reboot" when an update needs a reboot and nothing has run for 10 min
  * watchdog: daily report / backup stopped happening
  * hourly sample to reports/metrics.csv
  * (1.6) per-minute history for `ms replay`, report after an unexpected stop, RAM-exhausted and thrashing
    warnings, hung/missing disks and network shares, heartbeat ping (PING_WATCH)
"""
import csv
import json
import math
import os
import subprocess
import time
from pathlib import Path

from . import config, plugins, probes

STATE_FILE = config.STATE / "watch.json"
RUNS = config.REPORTS / "runs.jsonl"
RESULTS = config.REPORTS / "results.csv"
METRICS = config.REPORTS / "metrics.csv"
VERSION = 3


# ---------------- helpers ----------------
def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(s):
    config.STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s))
    tmp.replace(STATE_FILE)


def notify(title, msg, prio="default", tag="computer"):
    subprocess.run([str(config.MS / "bin" / "notify.sh"), title, msg, prio, tag],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def rate_ok(s, key, seconds):
    a = s.setdefault("alerts", {})
    if time.time() - a.get(key, 0) >= seconds:
        a[key] = time.time()
        return True
    return False


def hms(sec):
    sec = int(sec)
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m"


def short(path, n=3):
    return "/".join(Path(path).parts[-n:])


# ---------------- batches ----------------
_ROOTS = {}


def _roots():
    """Folders that are containers, never a batch themselves: home, data disks, the data folder, mount points.
    Plain path strings only — resolving links would touch the mounts, which hangs on a dead network share."""
    if time.time() - _ROOTS.get("t", 0) < 60:
        return _ROOTS["v"]
    c = config.load()
    r = {os.path.normpath(str(config.HOME)), "/", "/home", "/mnt", "/media", "/tmp"}
    r |= {os.path.normpath(x) for x in (c.get("DATA_DISKS", "") + " " + c.get("NET_SHARES", "")).split() if x}
    if c.get("BIG_FOLDER_DEST"):
        r.add(os.path.normpath(c["BIG_FOLDER_DEST"]))
    _ROOTS.update(t=time.time(), v=r)
    return r


def batch_key(cwd):
    """Runs of sibling designs form one batch (their parent). Tool folders inside a design (prj/sol/sim/verilog,
    impl_1 …) count as the design itself, so V1009/prj/sol/sim and V1010/prj/sol/sim are one batch
    'extra_int32_guided', not four batches 'sim'. A run directly in a project folder whose parent is home or a data
    disk is its own batch (named after the project, not the user folder)."""
    from .brief import design_dir
    cwd = os.path.normpath(design_dir(os.path.normpath(cwd or "/")))
    parent = os.path.dirname(cwd)
    return cwd if parent in _roots() else parent


def batch_busy(bkey, cur):
    """Still running: a tracked job inside the batch, or the program that drives it (running in a folder above it)."""
    roots = _roots()
    for j in cur:
        c = os.path.normpath(j["cwd"])
        if c == bkey or c.startswith(bkey + "/"):
            return True
        if bkey.startswith(c + "/") and c not in roots:
            return True
    return False


def error_sig(first_error):
    import re as _re
    m = _re.search(r"\[([A-Za-z]+ \d+-\d+)\]", first_error or "")
    if m:
        rest = first_error.split("]", 1)[-1].strip().split(".")[0][:50]
        return f"[{m.group(1)}] {rest}"
    return (first_error or "error").strip()[:60]


# ---------------- jobs ----------------
def jobs():
    """Long-running jobs recognised by a plugin, one entry per job (helpers merged)."""
    found = []
    for p in probes.processes():
        plug, tool = plugins.match(p["argv"])
        if not plug:
            continue
        p["tool"], p["plugin"] = tool, plug.NAME
        found.append(p)
    merged = []
    for r in sorted(found, key=lambda r: r["start"]):
        twin = next((j for j in merged if j["tool"] == r["tool"] and j["cwd"] == r["cwd"]
                     and abs(j["start"] - r["start"]) <= 30), None)
        if twin:
            twin["rss"] += r["rss"]
            twin["cpu_ticks"] += r["cpu_ticks"]
            twin["pids"].append(r["pid"])
        else:
            r["pids"] = [r["pid"]]
            merged.append(r)
    for j in merged:
        j["key"] = f"{j['tool']}|{j['cwd']}|{int(j['start'])}"
    return merged


def plugin_by_name(name):
    return next((p for p in plugins.load() if p.NAME == name), None)


def record_result(r, dur, summ, status):
    plug = plugin_by_name(r.get("plugin", ""))
    res = {}
    if plug and hasattr(plug, "results"):
        try:
            res = plug.results(r["cwd"], r["tool"]) or {}
        except Exception:
            res = {}
    row = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "tool": r["tool"], "batch": Path(r["cwd"]).parent.name,
           "run": Path(r["cwd"]).name, "folder": r["cwd"], "status": status, "seconds": int(dur),
           "errors": summ.get("errors") if summ else "", "critical": summ.get("critical") if summ else ""}
    row.update({k: (round(v, 4) if isinstance(v, float) else v) for k, v in res.items()})
    new = not RESULTS.exists()
    with open(RESULTS, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=plugins.RESULT_COLUMNS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)
    return res


def track_jobs(s, now, conf):
    cur = jobs()
    seen = {j["key"]: j for j in cur}
    if s.get("v") != VERSION:              # older state format: adopt running jobs silently
        s.clear()
        s["v"] = VERSION
        s["runs"] = {k: dict({x: j[x] for x in ("tool", "cwd", "start", "plugin", "cpu_ticks")}, partial=True)
                     for k, j in seen.items()}
        s["pending"] = {}
    known = s.setdefault("runs", {})
    pending = s.setdefault("pending", {})
    min_run, quiet = conf["MIN_RUN"], conf["BATCH_QUIET"]
    hz = os.sysconf("SC_CLK_TCK")

    # per-job CPU use (cores) since the previous tick
    for k, j in seen.items():
        prev = known.get(k)
        if prev and s.get("last_tick"):
            dt = max(1.0, now - s["last_tick"])
            j["cores"] = max(0.0, (j["cpu_ticks"] - prev.get("cpu_ticks", j["cpu_ticks"])) / hz / dt)
        else:
            j["cores"] = None

    for key, r in known.items():
        if key in seen:
            continue
        dur = now - r["start"]
        if dur < min_run:
            continue
        plug = plugin_by_name(r.get("plugin", ""))
        summ = None
        if plug and hasattr(plug, "log_summary"):
            try:
                summ = plug.log_summary(r["cwd"], r["tool"])
            except Exception:
                summ = None
        errs = (summ or {}).get("errors") or 0
        status = "failed" if errs else "ok" if summ else "ended"
        record_profile(r, dur)
        res = record_result(r, dur, summ, status)
        with open(RUNS, "a") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "tool": r["tool"], "cwd": r["cwd"],
                                "seconds": int(dur), "errors": summ.get("errors") if summ else None,
                                "log": summ.get("log", "") if summ else "", "via": "watch",
                                "results": res}) + "\n")
        if r["cwd"] in _queue_cwds():
            continue                      # the queue reports its own jobs (results above are still recorded)
        b = pending.setdefault(batch_key(r["cwd"]),
                               {"tool": r["tool"], "n": 0, "err": 0, "crit": 0, "longest": 0, "last_end": now,
                                "best_wns": None, "first_end": now})
        if errs:
            # one alert per batch and kind of error; repeats of the same error go into the batch summary
            sig = error_sig(summ.get("first_error", ""))
            byerr = b.setdefault("errors_by", {})
            byerr[sig] = byerr.get(sig, 0) + 1
            if byerr[sig] == 1 and len(byerr) <= 3:
                notify(f"{r['tool']} failed: {errs} ERROR(s)",
                       f"{short(r['cwd'])} · {hms(dur)} · {summ.get('first_error', '')}"
                       + (" (more failures of this batch come in its summary)" if b["n"] else ""), "high", "x")
        b["n"] += 1
        b["err"] += 1 if errs else 0
        if r["tool"] not in b.setdefault("tools", [b["tool"]]):
            b["tools"].append(r["tool"])
        b["crit"] += (summ or {}).get("critical") or 0
        b["longest"] = max(b["longest"], dur)
        b["last_end"] = now
        if res.get("wns_ns") is not None:
            b["best_wns"] = res["wns_ns"] if b["best_wns"] is None else max(b["best_wns"], res["wns_ns"])

    for bkey in list(pending):
        b = pending[bkey]
        waiting = batch_busy(bkey, cur) or now - b["last_end"] < quiet
        if waiting and now - b.setdefault("first_end", now) < 6 * 3600:
            continue
        ok_n = b["n"] - b["err"]
        tools = b.get("tools") or [b["tool"]]
        what = f"{b['n']} run{'s' if b['n'] > 1 else ''} ({', '.join(tools)})" if len(tools) > 1 else \
            f"{b['n']} {b['tool']} run{'s' if b['n'] > 1 else ''}"
        detail = (f"{ok_n} OK" + (f", {b['err']} failed" if b["err"] else "") +
                  (f", {b['crit']} critical warnings" if b["crit"] else "") + f" · longest {hms(b['longest'])}" +
                  (f" · best WNS {b['best_wns']:+.3f} ns" if b.get("best_wns") is not None else ""))
        if b.get("errors_by"):
            top = sorted(b["errors_by"].items(), key=lambda kv: -kv[1])[:2]
            detail += " · failures: " + "; ".join(f"{k} ×{v}" for k, v in top)
        if waiting:
            detail += " · still running, summary of the last 6 h"
        # all OK: quiet (desktop, app, status report); with failures: to the phone
        notify(f"{'Progress' if waiting else 'Finished'}: {what} in {Path(bkey).name}/", detail,
               "high" if b["err"] else "low", "warning" if b["err"] else "white_check_mark")
        del pending[bkey]

    new_runs = {}
    for k, j in seen.items():
        prev = known.get(k, {})
        c = j.get("cores")
        new_runs[k] = {"tool": j["tool"], "cwd": j["cwd"], "start": j["start"], "plugin": j["plugin"],
                       "cpu_ticks": j["cpu_ticks"], "cores": c, "rss": j["rss"],
                       "peak_rss": max(j["rss"], prev.get("peak_rss", 0)),
                       "core_sum": prev.get("core_sum", 0.0) + (c or 0.0), "core_n": prev.get("core_n", 0) + (1 if c else 0),
                       "core_max": max(c or 0.0, prev.get("core_max", 0.0)),
                       # seen first long after it started: peak memory of the early phases is unknown
                       "partial": prev.get("partial", k not in known and now - j["start"] > 150)}
    s["runs"] = new_runs
    return cur


PROFILES = config.STATE / "job_profiles.json"


def _queue_cwds():
    try:
        from . import queue
        return {j["cwd"] for j in queue.all_jobs() if time.time() - (j.get("ended") or time.time()) < 86400}
    except Exception:
        return set()


def record_profile(r, dur):
    """Remember peak memory, CPU use and duration of finished jobs per tool (last 60 runs each)."""
    if not r.get("peak_rss") or dur < 120:
        return
    try:
        prof = json.loads(PROFILES.read_text())
    except (OSError, ValueError):
        prof = {}
    lst = prof.setdefault(r["tool"], [])
    lst.append({"t": int(time.time()), "peak_gb": round(r["peak_rss"] / 2**30, 2),
                "cores": round(r["core_sum"] / r["core_n"], 2) if r.get("core_n") else None,
                "core_max": round(r.get("core_max", 0), 2), "minutes": round(dur / 60, 1),
                "partial": bool(r.get("partial", True))})
    prof[r["tool"]] = lst[-60:]
    try:
        PROFILES.write_text(json.dumps(prof, indent=1))
    except OSError:
        pass


def advise_parallel(cur, s, load=None):
    """Suggested number of parallel jobs. Each job really wants about load/jobs threads (measured CPU use is capped
    by the overload itself, so it under-counts); RAM per job limits it too. Never more than the jobs running now."""
    n = max(1, len(cur))
    th = probes.threads()
    want = [float(j["cores"]) for j in cur if j.get("cores")]
    per_job = max(sum(want) / len(want) if want else 1.0, (load or 0) / n, 1.0)
    by_cpu = th / per_job
    rss = [j["rss"] for j in cur if j.get("rss")]
    mem = probes.meminfo().get("MemTotal", 0)
    by_mem = mem * 0.85 / (sum(rss) / len(rss)) if rss and mem else by_cpu
    k = max(1, int(min(by_cpu, by_mem)))
    return min(k, n - 1) if n > 1 else 1, per_job


# ---------------- tick ----------------
def _stat(pid):
    try:
        st = open(f"/proc/{pid}/stat").read()
        f = st[st.rfind(")") + 2:].split()
        return st[st.find("(") + 1:st.rfind(")")], int(f[1]), int(f[3])     # comm, ppid, session
    except (OSError, ValueError, IndexError):
        return None


def ai_parent(pid):
    """Name of the AI assistant process that started `pid` (claude, codex, gemini, ...), or None."""
    names = {n.lower() for n in config.words("AI_PROCESS_NAMES")}
    if not names:
        return None
    seen = 0
    while pid > 1 and seen < 40:
        s_ = _stat(pid)
        if not s_:
            return None
        comm = s_[0].lower()
        if comm in names:
            return s_[0]
        pid, seen = s_[1], seen + 1
    return None


def _project_root(cwd):
    try:
        from . import detect
        ps = [p for p in detect.load_state().get("projects", []) if cwd == p or cwd.startswith(p.rstrip("/") + "/")]
        if ps:
            return max(ps, key=len)
    except Exception:
        pass
    return batch_key(cwd)


def ai_outside_queue(cur, s, now):
    """Tell once (per project, at most every 6 h) when an AI assistant runs heavy tools directly instead of through
    the queue. Nothing is stopped: the runs may hold hours of work."""
    from . import queue as Q
    qsids = {j.get("sid") for j in Q.all_jobs() if j["state"] in ("running", "suspended") and j.get("sid")}
    found = {}
    for j in cur:
        pids = j.get("pids") or [j.get("pid")]
        p0 = pids[0] if pids else None
        st = _stat(p0) if p0 else None
        if not st or st[2] in qsids:
            continue
        who = ai_parent(p0)
        if not who:
            continue
        root = _project_root(j.get("cwd") or "/")
        f = found.setdefault(root, {"n": 0, "tool": j.get("tool"), "who": who})
        f["n"] += 1
    told = s.setdefault("ai_outside", {})
    for root, f in found.items():
        if now - told.get(root, 0) < 6 * 3600:
            continue
        told[root] = now
        notify("AI ran jobs outside the queue",
               f"{f['who']} started {f['n']} {f['tool']} run(s) directly in {short(root)}. The queue cannot plan around "
               f"them, so queued jobs wait. Nothing was stopped. Ask the assistant to use ms q add next time "
               f"(new commands like this are now blocked).", "default", "robot")


def tick():
    conf = {k: config.num(k) for k in              # a bad value (e.g. "93%") falls back to the default
            ("SSD_WARN_PCT", "FAST_FILL_GB", "HOT_C", "MIN_RUN", "BATCH_QUIET", "OVERLOAD_RATIO",
             "OVERLOAD_MINUTES", "REBOOT_HINT")}
    s = load_state()
    now = time.time()
    config.REPORTS.mkdir(parents=True, exist_ok=True)
    from . import pause
    if pause.paused("watcher"):          # ms pause watcher: only keep the minute history (cheap, no messages)
        try:
            from . import history
            history.record(s)
        except Exception:
            pass
        s["last_tick"] = now
        save_state(s)
        return

    d = probes.disk("/")
    if d:
        used, free, total = d
        pct = used / total * 100
        prev = s.get("ssd_free")
        if prev and prev - free > conf["FAST_FILL_GB"] * 2**30 and rate_ok(s, "fastfill", 600):
            running = ", ".join(f"{j['tool']} in {short(j['cwd'], 2)}" for j in jobs()[:4]) or "no tracked job"
            notify("Disk filling fast", f"-{(prev - free) / 2**30:.1f} GB in 1 min, {free / 2**30:.0f} GB left. "
                                        f"Running: {running}", "urgent", "warning")
        if pct >= conf["SSD_WARN_PCT"] and rate_ok(s, "ssdfull", 3600):
            notify("Disk almost full", f"/ is {pct:.0f}% used, {free / 2**30:.0f} GB free", "high", "warning")
        s["ssd_free"] = free

    t = probes.cpu_temp()
    if t and t >= conf["HOT_C"] and rate_ok(s, "hot", 1800):
        notify("CPU very hot", f"{t} °C", "high", "fire")

    cur = track_jobs(s, now, conf)
    try:                                   # reports AI sessions left in their project (their sandbox is read-only)
        from . import feedback
        feedback.collect()
    except Exception:
        pass

    # 1.6: crash report, time-travel record, memory early warning, thrashing, hung shares, heartbeat
    from . import history
    try:
        history.check_unclean(notify)
    except Exception:
        pass
    try:
        history.record(s, [f"{j.get('tool')} in {short(j.get('cwd', ''), 2)}" for j in cur])
    except Exception:
        pass
    m = probes.meminfo()
    tot, av = m.get("MemTotal", 0), m.get("MemAvailable", 0)
    if tot and av < tot * float(config.num("LOW_MEM_PCT") or 5) / 100 and rate_ok(s, "lowmem", 900):
        big = ", ".join(f"{n} {r / 2**30:.1f} GB" for _, n, r, _ in probes.top_procs(3))
        notify("RAM almost exhausted", f"only {av / 2**30:.1f} GB of {tot / 2**30:.0f} GB free. Biggest: {big}. "
                                       "Queue jobs are paused automatically; save your work in open programs.", "urgent", "rotating_light")
    pm = probes.psi().get("memory", {}).get("full", 0)
    lim = float(config.num("PSI_ALERT_MEM_FULL") or 0)
    s["thrash_ticks"] = s.get("thrash_ticks", 0) + 1 if lim and pm >= lim else 0
    if s["thrash_ticks"] >= 2 and rate_ok(s, "thrash", 3600):
        notify("Machine is thrashing", f"all programs waited for memory {pm:.0f}% of the time in the last 10 s — "
                                       "it feels frozen. Stop or pause a big job (ms q suspend ID).", "high", "snail")
    mst = s.setdefault("mounts", {})
    for mp in dict.fromkeys(config.words("DATA_DISKS") + config.words("NET_SHARES")):
        r = probes.responsive(mp, 5)
        st = "ok" if r and os.path.ismount(mp) else ("hung" if r is False else "missing")
        old_st = mst.get(mp, "ok")
        if st != old_st:
            if st == "hung":
                notify("Share not responding", f"{mp} does not answer (network or server problem). "
                                               "Programs reading it will hang until it is back.", "high", "warning")
            elif st == "missing":
                notify("Disk not mounted", f"{mp} is not mounted. Jobs and backups that need it will wait or fail.",
                       "high", "warning")
            elif old_st in ("hung", "missing"):
                notify("Disk back", f"{mp} is available again.", "low", "white_check_mark")
        mst[mp] = st
    if now - s.get("ping_watch", 0) >= 290:
        s["ping_watch"] = now
        config.ping("watch")
    # status report to the phone: at PHONE_REPORT_TIMES, or when "status" is typed in the ntfy app
    try:
        from . import brief
        if brief.phone_requests(s):
            brief.send("default")
        elif brief.due(s, now):
            brief.send()
    except Exception:
        pass

    # heavy tool runs an AI assistant started outside the queue (the queue cannot plan around them)
    try:
        ai_outside_queue(cur, s, now)
    except Exception:
        pass

    # overload advice
    l1 = probes.loadavg()[0]
    th = probes.threads()
    if l1 / th > conf["OVERLOAD_RATIO"] and len(cur) >= 2:
        s["over_min"] = s.get("over_min", 0) + 1
    else:
        s["over_min"] = 0
    if s["over_min"] >= conf["OVERLOAD_MINUTES"] and rate_ok(s, "overload", 6 * 3600):
        k, per_job = advise_parallel(cur, s, l1)
        notify("CPU overloaded", f"load {l1:.0f} on {th} threads with {len(cur)} jobs for {s['over_min']} min "
                                 f"(each job wants about {per_job:.0f} threads). Jobs wait for CPU and each one runs slower. "
                                 f"Running about {k} at a time, or giving each job fewer threads "
                                 f"(about {max(1, int(th / len(cur)))} each), would finish the same work sooner. "
                                 f"The my-system queue does this automatically: ms q add.", "default", "hourglass")

    # standard run logs (msrun.jsonl): report failed runs once
    try:
        from . import runlog
        since = s.get("runlog_since") or now - 120
        ends = [r for r in runlog.new_endings(since) if r["status"] == "failed"]
        queue_runs = set()
        if ends:                       # a queue job's own run log: the queue already reports that failure
            try:
                from . import queue as _q
                queue_runs = {j.get("run_id") for j in _q.all_jobs() if j.get("run_id")}
            except Exception:
                queue_runs = set()
        for r in ends:
            if r["run"] in queue_runs:
                continue
            if r["run"] not in s.setdefault("runlog_told", []):
                notify(f"Run failed: {r['name']}", f"{short(r['folder'])} · {runlog.fmt_seconds(r['seconds'])} · "
                                                   f"{r['first_error'] or 'see msrun.jsonl'}", "high", "x")
                s["runlog_told"] = (s["runlog_told"] + [r["run"]])[-200:]
        s["runlog_since"] = now
    except Exception:
        pass

    # reboot hint
    if cur:
        s["idle_since"] = None
    elif not s.get("idle_since"):
        s["idle_since"] = now
    if (conf["REBOOT_HINT"] and probes.reboot_required() and s.get("idle_since")
            and now - s["idle_since"] >= 600 and rate_ok(s, "reboot", 12 * 3600)):
        notify("Good moment to reboot", "An update is waiting for a reboot and no tracked job is running.",
               "default", "arrows_counterclockwise")

    # watchdog: daily check and backups
    latest = config.REPORTS / "history.log"
    if latest.exists() and now - latest.stat().st_mtime > 30 * 3600 and not pause.paused("daily") \
            and rate_ok(s, "daily_stale", 12 * 3600):
        notify("Daily check stopped", "No health report for 30 h — check: systemctl --user status my-system-daily.timer",
               "high", "warning")
    b = config.kv_file(config.STATE / "backup_status")
    if b and now - float(b.get("last_success", 0) or 0) > 50 * 3600 and not config.backup_running() \
            and not pause.paused("backup") and rate_ok(s, "backup_stale", 12 * 3600):
        notify("Backup is behind", f"Last successful backup: {b.get('last_success') and time.strftime('%Y-%m-%d %H:%M', time.localtime(float(b['last_success']))) or 'never'}",
               "high", "floppy_disk")

    # hourly metrics
    if now - s.get("last_metric", 0) >= 3600 - 30:
        s["last_metric"] = now
        m = probes.meminfo()
        dd = [probes.disk(x) for x in config.words("DATA_DISKS") if s.get("mounts", {}).get(x, "ok") == "ok"]
        dd = next((x for x in dd if x), None)
        row = [time.strftime("%Y-%m-%d %H:%M"),
               f"{d[0] / d[2] * 100:.1f}" if d else "", f"{d[1] / 2**30:.1f}" if d else "",
               f"{dd[1] / 2**40:.2f}" if dd else "",
               f"{m.get('MemAvailable', 0) / 2**30:.1f}",
               f"{(m.get('SwapTotal', 0) - m.get('SwapFree', 0)) / 2**30:.1f}",
               t if t is not None else "", f"{l1:.1f}", len(cur)]
        new = not METRICS.exists()
        with open(METRICS, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "ssd_used_pct", "ssd_free_gb", "data_free_tb", "mem_avail_gb",
                            "swap_used_gb", "cpu_temp", "load1", "jobs"])
            w.writerow(row)
    s["last_tick"] = now
    save_state(s)


# ---------------- metrics / forecast ----------------
def read_metrics(days=30):
    if not METRICS.exists():
        return []
    cutoff = time.time() - days * 86400
    out = []
    with open(METRICS) as f:
        for r in csv.DictReader(f):
            try:
                r["ts"] = time.mktime(time.strptime(r["time"], "%Y-%m-%d %H:%M"))
            except (ValueError, KeyError, TypeError):
                continue
            if r["ts"] >= cutoff:
                out.append(r)
    return out


def forecast(target=None):
    target = target or config.num("SSD_WARN_PCT")
    pts = []
    for r in read_metrics(14):
        try:
            pts.append((r["ts"], float(r["ssd_used_pct"])))
        except (ValueError, KeyError, TypeError):
            pass
    if len(pts) < 24:
        return None, None, len(pts)
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    var = sum((p[0] - mx) ** 2 for p in pts)
    if var == 0:
        return None, 0.0, n
    slope = sum((p[0] - mx) * (p[1] - my) for p in pts) / var * 86400
    cur = pts[-1][1]
    if cur >= target:
        return 0, slope, n
    if slope <= 0.01:
        return None, slope, n
    return (target - cur) / slope, slope, n


def forecast_text():
    days, slope, n = forecast()
    t = config.num("SSD_WARN_PCT")
    if slope is None:
        return f"collecting data ({n} of 24 hourly samples)"
    if days is None:
        return f"stable ({slope:+.2f} %/day)"
    if days == 0:
        return f"already above {t:.0f}%"
    return f"{slope:+.2f} %/day → reaches {t:.0f}% in about {math.ceil(days)} days"


# ---------------- daily folder sizes ----------------
def size_folders():
    entries = config.lst("size_folders.txt") or ["AUTO"]
    out = []
    for e in entries:
        if e.strip().upper() == "AUTO":
            for base in [str(config.HOME)] + config.words("DATA_DISKS"):
                try:
                    for name in sorted(os.listdir(base)):
                        p = os.path.join(base, name)
                        if name.startswith(".") and name != ".cache":
                            continue
                        if name in ("lost+found",) or not os.path.isdir(p):
                            continue
                        out.append(p)
                except OSError:
                    pass
            out.append(str(config.HOME / ".cache"))
        else:
            out.append(e)
    return list(dict.fromkeys(out))


def daily_sizes():
    path = config.REPORTS / "sizes.csv"
    rows = []
    for p in size_folders():
        if not os.path.exists(p):
            continue
        try:
            r = subprocess.run(["du", "-sb", "--one-file-system", p], capture_output=True, text=True, errors="replace", timeout=3600)
            b = int(r.stdout.split()[0])
        except (subprocess.TimeoutExpired, ValueError, IndexError, OSError):
            continue
        real = os.path.realpath(p)
        disk = "root" if not any(real.startswith(dd + "/") or real == dd for dd in config.words("DATA_DISKS")) else "data"
        label = "~" + p[len(str(config.HOME)):] if p.startswith(str(config.HOME)) else p
        rows.append([time.strftime("%Y-%m-%d"), label, f"{b / 2**30:.2f}", disk, "link" if os.path.islink(p) else "dir"])
    new = not path.exists()
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["date", "folder", "gb", "disk", "kind"])
        w.writerows(rows)
    return sorted(rows, key=lambda r: -float(r[2]))
