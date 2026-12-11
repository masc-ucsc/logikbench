"""Run a command under a memory ceiling and an optional timeout.

The guard samples the physical footprint of the command's whole process
tree. It kills the tree when the tree exceeds the limit, when the machine's
available memory falls below a reserve, or when the timeout expires, and
writes a JSON report either way.

Usage:
    python -m logikbench.memory_guard --limit-gib 16 [--reserve-gib 4]
        [--soft-gib 8] [--timeout 600] --report guard.json -- cmd args...

Exit code: the command's own, 137 after a memory kill, 124 after a timeout.
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import psutil

from logikbench.tools.resources import tree_footprint

_GIB = 2**30
_POLL_S = 0.1


def _kill_tree(process):
    try:
        children = process.children(recursive=True)
    except psutil.Error:
        children = []
    for proc in [process, *children]:
        try:
            proc.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(children, timeout=5)


def run(command, limit_bytes, reserve_bytes, report, timeout=None,
        soft_bytes=None):
    """Run `command`; return its exit code (137 memory kill, 124 timeout)."""
    start = time.monotonic()
    child = subprocess.Popen(command)
    process = psutil.Process(child.pid)
    peak = 0
    reason = None
    while child.poll() is None:
        try:
            peak = max(peak, tree_footprint(process))
        except psutil.Error:
            pass
        if peak > limit_bytes:
            reason = "command memory limit exceeded"
        elif reserve_bytes and psutil.virtual_memory().available < reserve_bytes:
            reason = "system memory reserve exhausted"
        elif timeout and time.monotonic() - start > timeout:
            reason = "command timeout exceeded"
        if reason:
            _kill_tree(process)
            child.wait()
            break
        time.sleep(_POLL_S)
    if reason is None:
        rc = child.returncode
    elif reason == "command timeout exceeded":
        rc = 124
    else:
        rc = 137
    data = {
        "command": [str(arg) for arg in command],
        "exit_code": rc,
        "reason": reason or "command finished",
        "peak_tree_bytes": peak,
        "limit_bytes": limit_bytes,
        "reserve_bytes": reserve_bytes,
        "seconds": round(time.monotonic() - start, 3),
    }
    if soft_bytes is not None:
        data["soft_bytes"] = soft_bytes
        data["soft_target_exceeded"] = peak > soft_bytes
    Path(report).write_text(json.dumps(data, indent=2) + "\n")
    return rc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limit-gib", type=float, required=True)
    parser.add_argument("--reserve-gib", type=float, default=0)
    parser.add_argument("--soft-gib", type=float, default=None)
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--report", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("missing command after --")
    soft = None if args.soft_gib is None else int(args.soft_gib * _GIB)
    return run(command, int(args.limit_gib * _GIB),
               int(args.reserve_gib * _GIB), args.report,
               timeout=args.timeout, soft_bytes=soft)


if __name__ == "__main__":
    sys.exit(main())
