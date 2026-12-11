"""Process memory accounting shared by the LogikBench tool drivers.

SiliconCompiler samples a task's memory as the unique set size (USS) of the
tool process tree. USS needs privileged access on macOS and ignores pages a
tool shares with its children, so the drivers report the resident footprint
of the tree instead (ProcessRSS).
"""

import json
import os

import psutil


def process_footprint(process):
    """Physical memory of one process in bytes (resident pages)."""
    info = process.memory_info()
    # macOS exposes the physical footprint, which also counts compressed
    # pages. Elsewhere the resident set size is the physical use.
    footprint = getattr(info, "phys_footprint", None)
    if footprint:
        return max(footprint, info.rss)
    return info.rss


def tree_footprint(process):
    """Physical memory of a process and all of its descendants in bytes."""
    total = 0
    for proc in [process, *process.children(recursive=True)]:
        try:
            total += process_footprint(proc)
        except (psutil.Error, PermissionError):
            continue
    return total


class ProcessRSS:
    """Task mixin: sample the resident footprint of the tool process tree.

    Overrides SiliconCompiler's private Task.__collect_memory hook (name
    mangled as _Task__collect_memory); tests/test_resources.py checks that SC
    still provides that hook.
    """

    def _Task__collect_memory(self, pid):
        try:
            return tree_footprint(psutil.Process(pid)) or None
        except (psutil.Error, PermissionError):
            return None


def retained_peak_rss(reports):
    """Peak child RSS a driver recorded in reports/process_resources.json.

    A short-lived compiler can exit between SC's memory samples; drivers that
    wait on it record the OS high-water mark instead. None when absent.
    """
    path = os.path.join(reports, "process_resources.json")
    try:
        with open(path) as stream:
            value = json.load(stream).get("peak_child_rss_bytes")
    except (OSError, ValueError, AttributeError):
        return None
    return int(value) if value else None
