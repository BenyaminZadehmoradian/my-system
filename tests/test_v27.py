"""1.27: server jobs reserve what jobs like them used; fresh server readings; no success line as failure reason.
Run: python3 tests/test_v27.py"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_features import py  # noqa: E402
import test_remote as TR  # noqa: E402


def test_right_size_from_measured_jobs():
    out, notes, tmp = py(r'''
from mysys import remote
now = time.time()
def past(i, fam, res, used, el=3600):
    return {"id": i, "name": f"{fam}_x{i}", "state": "done", "remote": "titan", "ended": now - 3600,
            "remote_cores": res, "remote_cores_used": used, "remote_elapsed_s": el, "remote_peak_gb": 3.0, "mem_gb": 8}
jobs = [past(i, "k89", 4, 0.9 + (i % 3) * 0.05) for i in range(10)]
r = dict(remote.DEFAULTS, name="titan")
c, note = remote.right_size(r, {"name": "k89_new", "cores": 4}, jobs)
assert c == 1 and "reserving 1 of the 4" in note, (c, note)
assert remote.right_size(r, {"name": "k89_new", "cores": 4, "exact_cores": True}, jobs) == (None, None)
assert remote.right_size(dict(r, right_size="no"), {"name": "k89_new", "cores": 4}, jobs) == (None, None)
assert remote.right_size(r, {"name": "other_new", "cores": 4}, jobs) == (None, None)          # no evidence
assert remote.right_size(r, {"name": "k89_a", "cores": 4}, jobs[:4]) == (None, None)          # under 5 jobs
# jobs capped by their reservation are no evidence: k82 at 1 core using 0.98 says nothing about what it needs
capped = [past(100 + i, "k82", 1, 0.98) for i in range(8)]
assert remote.right_size(r, {"name": "k82_y", "cores": 4}, capped) == (None, None)
mixed = [past(200 + i, "k85", 4, 1.0 + (i % 5) * 0.2) for i in range(10)]
c, _ = remote.right_size(r, {"name": "k85_z", "cores": 4}, mixed)
assert c == 2, c
j = {"name": "k89_new", "cores": 4, "slurm_cores": 1}
assert remote.slurm_cores(j) == 1 and remote.slurm_cores({"cores": 4}) == 4
print("RS-OK")
''')
    assert "RS-OK" in out, out


def test_right_size_on_the_fake_cluster():
    out, notes, tmp, ms, env = TR.run(r'''
from mysys import remote
now = time.time()
d = os.path.join(W, "rs"); os.makedirs(d)
for i in range(6):                                  # earlier jobs: asked for 4, used one
    queue.save({"id": 500 + i, "name": f"k89_old{i}", "state": "done", "remote": "titan", "cmd": "true", "cwd": d,
                "created": now - 7200, "ended": now - 3600, "started": now - 7200, "remote_cores": 4,
                "remote_cores_used": 0.95, "remote_elapsed_s": 3600, "remote_peak_gb": 2.0, "mem_gb": 4, "cores": 4})
queue._JOB_CACHE.clear() if hasattr(queue, "_JOB_CACHE") else None
a = queue.submit("echo hi", cwd=d, name="k89_new", mem_gb=1, cores=4, remote="titan")
assert until(lambda: st(a["id"]) in queue.TERMINAL, 90), queue.load(a["id"])
j = queue.load(a["id"]); log = open(queue.LOGS / f"{a['id']}.log").read()
assert j["state"] == "done" and j.get("slurm_cores") == 1, (j["state"], j.get("slurm_cores"), log[-800:])
script = open(os.path.join(os.environ["FAKE_SLURM"], j["remote_job"] + ".sh")).read()
assert "--cpus-per-task=1" in script and "reserving 1 of the 4" in log, script
print("RS2-OK")
''')
    assert "RS2-OK" in out, out


def test_failure_reason_is_not_a_success_line():
    out, notes, tmp = py(r'''
from mysys import jobrun
assert jobrun.said_why("x\nPASS: all inputs unpacked to data/unpacked/ and verified\n") == ""
assert jobrun.said_why("ERROR: HDLCompiler:1654 bad\nPASS: all inputs verified\n").startswith("ERROR: HDLCompiler")
assert jobrun.said_why("make: *** [all] Error 2\n") == "make: *** [all] Error 2"
assert jobrun.said_why("starting\nsegfault at 0x0\n") == "segfault at 0x0"
assert jobrun.said_why("PASS: inputs verified\n::ms metric x 0\n::ms error sim rc=1 gema_match=false\n") == "sim rc=1 gema_match=false"
d = os.path.join(W, "pz"); os.makedirs(d)
k = queue.submit("echo 'PASS: all inputs verified'; exit 1", cwd=d, name="pz", **small)
assert until(lambda: st(k["id"]) in queue.TERMINAL, 30)
assert queue.load(k["id"])["reason"] == "exit code 1", queue.load(k["id"])["reason"]
print("WHY-OK")
''')
    assert "WHY-OK" in out, out


def test_ise_probe_on_the_server():
    """The probe finds ISE under a path_map target, loads it and synthesises; server_has_ise reads the result."""
    import subprocess, tempfile, os
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "lib"))
    from mysys import remote
    t = Path(tempfile.mkdtemp())
    ise = t / "xilinx" / "14.7"
    (ise / "ISE_DS" / "bin").mkdir(parents=True)
    (ise / "ISE_DS" / "settings64.sh").write_text(f'export PATH="{ise}/ISE_DS/bin:$PATH"; export XILINXD_LICENSE_FILE=/lic/x.lic\n')
    (ise / "ISE_DS" / "bin" / "xtclsh").write_text("#!/bin/sh\necho ok\n")
    (ise / "ISE_DS" / "bin" / "xst").write_text("#!/bin/sh\necho 'Release 14.7 - xst'; touch top.ngc\n")
    for f in ("xtclsh", "xst"):
        os.chmod(ise / "ISE_DS" / "bin" / f, 0o755)
    r = dict(remote.DEFAULTS, name="t", path_map=f"/opt/Xilinx/14.7 => {ise}")
    assert f'"{ise}"' in remote.ise_dirs(r) and '"$HOME/a/b"' in remote.ise_dirs(dict(r, path_map="/opt/a/b => ~/a/b"))
    out = subprocess.run(["bash", "-c", remote.ISE_PROBE % remote.ise_dirs(r)], cwd=t, capture_output=True, text=True).stdout
    assert f"T ise_settings={ise}/ISE_DS/settings64.sh" in out and "T rc.xst=0" in out and "T tool.xtclsh=/" in out, out
    assert "T ise_license=/lic/x.lic" in out and "V xst| Release 14.7" in out, out
    (ise / "ISE_DS" / "bin" / "xst").write_text("#!/bin/sh\necho 'ERROR:Xst - no license'; exit 2\n")
    out2 = subprocess.run(["bash", "-c", remote.ISE_PROBE % remote.ise_dirs(r)], cwd=t, capture_output=True, text=True).stdout
    assert "T rc.xst=2" in out2 and "V xst| ERROR:Xst" in out2, out2
    old = remote.STATE
    remote.STATE = t
    try:
        (t / "t-tools.txt").write_text(out)
        assert remote.server_has_ise("t") is True
        (t / "t-tools.txt").write_text(out2)
        assert remote.server_has_ise("t") is False
    finally:
        remote.STATE = old
    assert "#ISE#" in remote.TOOLS_PROBE


def test_sbatch_busy_is_asked_again():
    import os
    os.environ["MSQ_SBATCH_RETRY"] = "0.2,0.2,0.2"
    out, notes, tmp, ms, env = TR.run(r"""
open(os.path.join(os.environ["FAKE_SLURM"], "busy"), "w").write("2")
d = os.path.join(W, "sb"); os.makedirs(d)
a = queue.submit("echo ran-there", cwd=d, name="k98_busy", mem_gb=1, cores=1, remote="titan")
assert until(lambda: st(a["id"]) in queue.TERMINAL, 90), queue.load(a["id"])
j = queue.load(a["id"]); log = open(queue.LOGS / f"{a['id']}.log").read()
assert j["state"] == "done" and log.count("Slurm was busy") == 2 and "ran-there" in log, (j["state"], log[-1500:])
open(os.path.join(os.environ["FAKE_SLURM"], "busy"), "w").write("9")
b = queue.submit("echo never", cwd=d, name="k98_busy2", mem_gb=1, cores=1, remote="titan", remote_never_fallback=True)
assert until(lambda: st(b["id"]) in queue.TERMINAL, 90), queue.load(b["id"])
lb = open(queue.LOGS / f"{b['id']}.log").read()
assert lb.count("Slurm was busy") == 3 and "sbatch failed" in lb, lb[-1500:]
print("SB-OK")
""")
    os.environ.pop("MSQ_SBATCH_RETRY", None)
    assert "SB-OK" in out, out


def test_mcp_queue_edit_for_ai_jobs():
    out, notes, tmp = py(r"""
from mysys import mcp
os.environ.pop("CLAUDECODE", None); os.environ.pop("MS_BY_AI", None)     # "me" is the user here
d = os.path.join(W, "qe"); os.makedirs(d)
ai = queue.submit("sleep 1", cwd=d, name="ai_job", mem_gb=4, cores=4, state="held", submitted_by="ai")
me = queue.submit("sleep 1", cwd=d, name="my_job", mem_gb=4, cores=4, state="held")
ed = mcp.TOOLS["queue_edit"][0]
r = ed(ai["id"], cores=1, mem_gb=5, priority=10, timeout="2h", after=[me["id"]], name="ai_job2")
j = queue.load(ai["id"])
assert "updated" in r and j["cores"] == 1.0 and j["mem_gb"] == 5.0 and j["priority"] == 0 and j["timeout_s"] == 7200, (r, j)
assert j["depends"] == [me["id"]] and j["name"] == "ai_job2"
assert "refused" in ed(me["id"], cores=1) and queue.load(me["id"])["cores"] == 4.0
assert "nothing to change" in ed(ai["id"])
assert "no job" in ed(99999, cores=1)
print("QE-OK")
""")
    assert "QE-OK" in out, out


def test_node_tmp_cleanup():
    """Leftover /tmp/msq-* folders: old and idle ones go, fresh or busy ones stay; a stopped job removes its own."""
    import subprocess, tempfile, os, re as _re
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "lib"))
    from mysys import remote
    r = dict(remote.DEFAULTS, name="t", ssh="t", workdir="jobs/msq/me", account="me")
    script = remote.job_script(r, {"id": 77, "cmd": "sleep 30", "cwd": "/x", "cores": 1, "mem_gb": 1, "name": "n"},
                               "jobs/msq/me/77-1")
    assert subprocess.run(["bash", "-n"], input=script, text=True).returncode == 0
    i = script.index("  # leftovers of earlier jobs"); k = script.index("  SHARED=0; W=$(mktemp")
    sweep = script[i:k]
    t = tempfile.mkdtemp()
    old, fresh, busy = (os.path.join(t, f"msq-{n}-abcdef") for n in (1, 2, 3))
    for d in (old, fresh, busy):
        os.makedirs(d)
    for d in (old, busy):
        subprocess.run(["touch", "-d", "2 days ago", d])
    p = subprocess.Popen(["sleep", "20"], cwd=busy)
    try:
        out = subprocess.run(["bash", "-c", sweep], env=dict(os.environ, TMPDIR=t), capture_output=True, text=True).stdout
    finally:
        p.kill()
    assert not os.path.exists(old) and os.path.exists(fresh) and os.path.exists(busy), (out, os.listdir(t))
    assert "removed a leftover job folder" in out
    # TERM: the job's own folder goes
    j = script.index("  SHARED=0; W=$(mktemp"); trap_end = script.index("\n", script.index("trap '", j))
    body = script[j:trap_end] + "\n  echo $W > " + t + "/w; sleep 30 & wait\n"
    q = subprocess.Popen(["bash", "-c", body], env=dict(os.environ, TMPDIR=t))
    import time as _t
    for _ in range(50):
        if os.path.exists(t + "/w"):
            break
        _t.sleep(0.1)
    w = open(t + "/w").read().strip()
    assert os.path.isdir(w) and _re.search(r"/msq-77-\w{6}$", w), w
    q.terminate(); q.wait(5)
    assert not os.path.exists(w) and q.returncode == 143, (q.returncode, os.listdir(t))


def test_ise_license_failure_on_the_server():
    """ISE's license error there: the job runs once more here, and the device is remembered as unlicensed."""
    out, notes, tmp, ms, env = TR.run(r"""
from mysys import remote
assert remote.license_devices("ERROR:Security:12 - No 'xc7k410t' feature version 2013.10 was available (-5)") == {"xc7k410t"}
assert remote.license_devices("WARNING: [Common 17-348] valid license was not found for feature 'Implementation' and/or device 'xc7vx485t'") == {"xc7vx485t"}
d = os.path.join(W, "ise"); os.makedirs(d)
lines = ['if case "$PWD" in */jobs/msq/*) true;; *) false;; esac; then',          # on the "server"
         "  echo \"ERROR:Security:12 - No 'xc7k410t' feature version 2013.10 was available (-5)\"",
         "  echo 'ERROR:Map:258 - A problem was encountered attempting to get the license'; exit 1",
         "fi", "echo 'map ok here'"]
open(os.path.join(d, "run.sh"), "w").write("\n".join(lines) + "\n")
open(os.path.join(d, "top.xise"), "w").write('<property xil_pn:name="Device" xil_pn:value="xc7k410t"/>\n')
a = queue.submit("bash run.sh", cwd=d, name="nc4_lic", mem_gb=1, cores=1)
assert until(lambda: st(a["id"]) in queue.TERMINAL, 120), queue.load(a["id"])
j = queue.load(a["id"]); log = open(queue.LOGS / f"{a['id']}.log").read()
assert "no license there for xc7k410t" in log and "map ok here" in log and j["state"] == "done", (j["state"], log[-2000:])
assert "xc7k410t" in remote.unlicensed(remote.get("titan"))
assert remote.unlicensed_parts({"cmd": "bash run.sh", "cwd": d}, remote.get("titan")) == ["xc7k410t"]
print("LIC-OK")
""", offload="prefer", extra="tools = *\n")
    assert "LIC-OK" in out, out


if __name__ == "__main__":
    t0 = time.time()
    for k, fn in list(globals().items()):
        if k.startswith("test_"):
            fn()
            print("ok", k)
    print(f"all passed in {time.time() - t0:.1f}s")
