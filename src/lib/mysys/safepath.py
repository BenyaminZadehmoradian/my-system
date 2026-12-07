"""Safe handling of a job's file patterns (outputs, temp): they may only name files inside the job's own folder.

A failed job deletes its incomplete outputs and a flow deletes temp files once they are no longer needed. A pattern
like "../rtl_sources", "/important.txt", "~/.ssh" or a bare "*" would delete files that are not the job's: such
patterns are refused when the job is added (bad_pattern) and, for jobs already in the queue, every match is checked
again right before anything is deleted (remove_inside).
"""
import glob
import os
import shutil

WILD_ONLY = {"*", "**", "*/", "**/", "*/*", "**/*", ".", "./", "./*", "./**"}


def bad_pattern(p):
    """Why `p` may not be used as an outputs/temp pattern, or None when it is fine."""
    if not isinstance(p, str) or not p.strip():
        return "an empty pattern"
    s = p.strip()
    if s.startswith("~") or s.startswith("$"):
        return f"'{p}' points outside the job folder (use a path relative to the job folder)"
    if os.path.isabs(s):
        return f"'{p}' is an absolute path (use a path relative to the job folder)"
    if ".." in s.replace("\\", "/").split("/"):
        return f"'{p}' leaves the job folder (..)"
    if s.rstrip("/") in {w.rstrip("/") for w in WILD_ONLY} or set(s) <= set("*/."):
        return f"'{p}' would match everything in the job folder"
    return None


def check_patterns(pats, what="outputs"):
    """List of error strings for a list of patterns."""
    out = []
    for p in pats or []:
        why = bad_pattern(p)
        if why:
            out.append(f"{what}: {why}")
    return out


def inside(base, path):
    """True when `path` (not following a final symlink) lies strictly inside the folder `base`."""
    try:
        b = os.path.realpath(base)
        parent = os.path.realpath(os.path.dirname(os.path.abspath(path)))
        full = os.path.join(parent, os.path.basename(os.path.abspath(path)))
        return full != b and os.path.commonpath([b, full]) == b
    except (OSError, ValueError):
        return False


def matches(cwd, pat, recursive=False):
    """Files matching `pat` in `cwd` that are safely inside it (nothing when the pattern itself is unsafe)."""
    if bad_pattern(pat):
        return []
    return [f for f in glob.glob(os.path.join(cwd, pat), recursive=recursive) if inside(cwd, f)]


def remove_inside(cwd, pat):
    """Delete what `pat` matches inside `cwd`. A symlink is removed itself, never what it points to.
    Returns the number of removed entries."""
    n = 0
    for f in matches(cwd, pat):
        try:
            if os.path.isdir(f) and not os.path.islink(f):
                shutil.rmtree(f)
            else:
                os.remove(f)
            n += 1
        except OSError:
            pass
    return n
