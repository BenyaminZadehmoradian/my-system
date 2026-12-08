"""1.30: every file an AI session writes is recorded with its exact time, model and effort.
Run: python3 tests/test_v30.py"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_core import make_ms  # noqa: E402


def setup():
    tmp, ms = make_ms()
    home = ms.parent
    proj = home / "proj"
    proj.mkdir()
    tr = home / "transcript.jsonl"
    tr.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n" +
                  json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "content": []}}) + "\n")
    env = dict(os.environ, MY_SYSTEM=str(ms), HOME=str(home))
    env.pop("CLAUDECODE", None)
    return tmp, ms, home, proj, tr, env


def run_hook(ms, env, data):
    r = subprocess.run([sys.executable, "-I", str(ms / "ai/claude/hooks/provenance.py")], input=json.dumps(data),
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    return r


def ledger(ms):
    out = []
    for f in sorted((ms / "reports" / "ai_files").glob("*.jsonl")):
        out += [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
    return out


def call(ms, env, tr, proj, tool, ti, tuid, effort="high", body=None):
    base = {"session_id": "sess-1234", "transcript_path": str(tr), "cwd": str(proj), "tool_name": tool,
            "tool_input": ti, "tool_use_id": tuid, "effort": {"level": effort}}
    run_hook(ms, env, dict(base, hook_event_name="PreToolUse"))
    if body:
        body()
    run_hook(ms, env, dict(base, hook_event_name="PostToolUse"))


def test_files_written_by_tools_and_commands_are_recorded():
    tmp, ms, home, proj, tr, env = setup()
    run_hook(ms, env, {"hook_event_name": "SessionStart", "session_id": "sess-1234", "model": "claude-opus-5-5"})
    # Write: a new file
    f = proj / "top.v"
    call(ms, env, tr, proj, "Write", {"file_path": str(f), "content": "x"}, "t1",
         body=lambda: f.write_text("module top; endmodule\n"))
    # Edit: a file that was the user's
    g = proj / "notes.txt"
    g.write_text("mine\n")
    call(ms, env, tr, proj, "Edit", {"file_path": str(g)}, "t2", effort="medium",
         body=lambda: g.write_text("mine\nAI line\n"))
    # Bash: a redirect and a script that writes a file it does not name on the command line
    def bash_body():
        (proj / "out.txt").write_text("1\n")
        (proj / "results").mkdir()
        (proj / "results" / "data.csv").write_text("a,b\n")
    call(ms, env, tr, proj, "Bash", {"command": "echo 1 > out.txt && python3 make_data.py"}, "t3", body=bash_body)
    # a read-only command records nothing
    call(ms, env, tr, proj, "Bash", {"command": "ls -la && grep -n x top.v"}, "t4")
    rows = ledger(ms)
    by = {Path(r["path"]).name: r for r in rows}
    assert set(by) == {"top.v", "notes.txt", "out.txt", "data.csv"}, rows
    assert by["top.v"]["action"] == "created" and by["notes.txt"]["action"] == "changed", rows
    assert all(r["model"] == "claude-opus-5-5" for r in rows), rows
    assert by["top.v"]["effort"] == "high" and by["notes.txt"]["effort"] == "medium"
    assert by["out.txt"]["how"] == "named in the command" and by["data.csv"]["how"] == "changed while it ran"
    assert by["data.csv"]["action"] == "created"
    assert "T" in by["top.v"]["t"] and ("+" in by["top.v"]["t"][-6:] or "-" in by["top.v"]["t"][-6:])  # local time + zone
    assert len(by["top.v"]["sha256"]) == 64
    # the file carries it too (when the file system keeps user attributes)
    try:
        assert os.getxattr(f, "user.ai.model").decode() == "claude-opus-5-5"
        assert os.getxattr(f, "user.ai.effort").decode() == "high"
    except OSError:
        pass
    # ms ai who / ms ai files
    ms_cmd = [sys.executable, str(ms / "bin" / "ms")]
    who = subprocess.run(ms_cmd + ["ai", "who", str(f)], capture_output=True, text=True, env=env).stdout
    assert "claude-opus-5-5" in who and "effort high" in who and "created" in who, who
    (proj / "top.v").write_text("changed by the user\n")
    who = subprocess.run(ms_cmd + ["ai", "who", str(f)], capture_output=True, text=True, env=env).stdout
    assert "changed after the last AI write" in who, who
    files = subprocess.run(ms_cmd + ["ai", "files", str(proj)], capture_output=True, text=True, env=env).stdout
    assert files.count("claude-opus-5-5") == 4, files
    who = subprocess.run(ms_cmd + ["ai", "who", str(home / "elsewhere.txt")], capture_output=True, text=True,
                         env=env).stdout
    assert "no AI record" in who, who


def test_queued_jobs_get_model_and_effort():
    tmp, ms, home, proj, tr, env = setup()
    env_ai = dict(env, CLAUDECODE="1")

    def submit():
        subprocess.run([sys.executable, str(ms / "bin" / "ms"), "q", "add", "--name", "j1", "--", "true"],
                       capture_output=True, text=True, env=env_ai, cwd=str(proj))
    call(ms, env, tr, proj, "Bash", {"command": "ms q add --name j1 -- true"}, "q1", effort="xhigh",
         body=submit)
    jobs = list((ms / "state" / "queue" / "jobs").glob("*.json"))
    assert jobs, "no job"
    j = json.loads(jobs[0].read_text())
    assert j.get("submitted_by") == "ai" and j.get("ai_model") == "claude-opus-5-5" and j.get("ai_effort") == "xhigh", j
    show = subprocess.run([sys.executable, str(ms / "bin" / "ms"), "q", "show", str(j["id"])], capture_output=True,
                          text=True, env=env).stdout
    assert "added by" in show and "claude-opus-5-5" in show and "xhigh" in show, show


def test_the_record_is_protected_and_hooks_are_registered():
    tmp, ms, home, proj, tr, env = setup()
    g = subprocess.run([sys.executable, "-I", str(ms / "ai/claude/hooks/guard.py")],
                       input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "setfattr -x user.ai.model f"},
                                         "cwd": str(proj)}), capture_output=True, text=True, env=env)
    assert g.returncode == 2, g.stderr
    g = subprocess.run([sys.executable, "-I", str(ms / "ai/claude/hooks/guard.py")],
                       input=json.dumps({"tool_name": "Bash", "tool_input":
                                         {"command": f"echo x >> {ms}/reports/ai_files/2026-12.jsonl"}, "cwd": str(proj)}),
                       capture_output=True, text=True, env=env)
    assert g.returncode == 2, g.stderr
    pol = subprocess.run([sys.executable, "-c", "import json,sys; sys.path.insert(0, sys.argv[1]); "
                          "from mysys import policy; print(json.dumps(policy.build()))", str(ms / "lib")],
                         env=env, capture_output=True, text=True)
    h = json.loads(pol.stdout)["hooks"]
    assert any("provenance.py" in x["command"] for e in h["PostToolUse"] for x in e["hooks"])
    assert any("provenance.py" in x["command"] for e in h["PreToolUse"] for x in e["hooks"])
    assert any("provenance.py" in x["command"] for e in h["SessionStart"] for x in e["hooks"])
    # a broken input never fails the tool call
    r = subprocess.run([sys.executable, "-I", str(ms / "ai/claude/hooks/provenance.py")], input="{bad",
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0


if __name__ == "__main__":
    fails = 0
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            t0 = time.time()
            try:
                f()
                print(f"ok   {n} ({time.time() - t0:.1f}s)")
            except Exception as e:
                fails += 1
                import traceback
                traceback.print_exc()
                print(f"FAIL {n}: {e}")
    sys.exit(1 if fails else 0)
