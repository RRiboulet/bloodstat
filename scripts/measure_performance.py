#!/usr/bin/env python3
"""Installed-candidate performance, overhead and subprocess-accounting probe for bloodstat v0.1.0-23.

Stdlib-only. Measures the candidate executable in a real PTY, records host
profile, binary size, idle CPU/RSS (application and child helpers separately),
first-useful-frame and input-response latency distributions, exit latency,
file-descriptor/children/write accounting, and an optional bounded soak.

It intentionally does not run a 24-hour soak by default and never makes a
release claim. Raw samples and per-gate results are included in JSON output.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import math
import os
import platform
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

REPO = Path(__file__).resolve().parent.parent
TESTS = REPO / "tests"
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import acceptance_common as ac  # noqa: E402

# V2 gates. Units are explicit: decimal MB for size/RSS, percent of one core,
# milliseconds, and seconds.
SIZE_LIMIT_BYTES = 2_000_000
CPU_LIMIT_PERCENT = 1.0
RSS_LIMIT_BYTES = 20_000_000
FIRST_FRAME_LIMIT_MS = 300.0
INPUT_LIMIT_MS = 100.0
EXIT_LIMIT_MS = 1000.0
SOAK_24H_SECONDS = 24 * 60 * 60

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
CLK_TCK = os.sysconf("SC_CLK_TCK")


# ---------------------------------------------------------------------------
# /proc process-tree accounting
# ---------------------------------------------------------------------------


def _read_text_quiet(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def read_proc_info(pid: int) -> Optional[dict[str, Any]]:
    data = _read_text_quiet(Path(f"/proc/{pid}/stat"))
    if not data:
        return None
    open_paren = data.find("(")
    close_paren = data.rfind(")")
    if open_paren < 0 or close_paren <= open_paren:
        return None
    comm = data[open_paren + 1: close_paren]
    rest = data[close_paren + 2:].split()
    if len(rest) < 22:
        return None
    try:
        ppid = int(rest[1])
        utime = int(rest[11])
        stime = int(rest[12])
        cutime = int(rest[13])
        cstime = int(rest[14])
        num_threads = int(rest[17])
        starttime = int(rest[19])
        rss_pages = int(rest[21])
    except (ValueError, IndexError):
        return None
    return {
        "pid": pid,
        "ppid": ppid,
        "comm": comm,
        "state": rest[0],
        "utime_ticks": utime,
        "stime_ticks": stime,
        "cutime_ticks": cutime,
        "cstime_ticks": cstime,
        "threads": num_threads,
        "starttime_ticks": starttime,
        "rss_bytes": max(0, rss_pages) * PAGE_SIZE,
    }


def list_proc_table() -> dict[int, dict[str, Any]]:
    table: dict[int, dict[str, Any]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return table
    for name in entries:
        if not name.isdigit():
            continue
        info = read_proc_info(int(name))
        if info is not None:
            table[info["pid"]] = info
    return table


def read_vmhwm(pid: int) -> Optional[int]:
    text = _read_text_quiet(Path(f"/proc/{pid}/status"))
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("VmHWM:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) * 1024
    return None


def read_io_counters(pid: int) -> Optional[dict[str, int]]:
    text = _read_text_quiet(Path(f"/proc/{pid}/io"))
    if not text:
        return None
    values: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        raw = raw.strip()
        if raw.isdigit():
            values[key.strip()] = int(raw)
    required = ("write_bytes", "wchar", "syscw")
    if not all(key in values for key in required):
        return None
    return values


def read_fd_sample(pid: int) -> Optional[dict[str, Any]]:
    fd_dir = Path(f"/proc/{pid}/fd")
    try:
        entries = list(fd_dir.iterdir())
    except OSError:
        return None
    writable_regular: list[str] = []
    for entry in entries:
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if target.startswith(("socket:", "pipe:", "anon_inode:", "/dev/", "/proc/", "/memfd:")):
            continue
        info = _read_text_quiet(Path(f"/proc/{pid}/fdinfo/{entry.name}"))
        if not info:
            continue
        flags = None
        for line in info.splitlines():
            if line.startswith("flags:"):
                raw = line.split(":", 1)[1].strip()
                try:
                    flags = int(raw, 8)
                except ValueError:
                    flags = None
                break
        if flags is None:
            continue
        if (flags & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR):
            writable_regular.append(target)
    return {
        "count": len(entries),
        "writable_regular": sorted(set(writable_regular)),
    }


def tree_pids(root_pid: int, table: dict[int, dict[str, Any]]) -> list[int]:
    if root_pid not in table:
        return []
    children: dict[int, list[int]] = {}
    for pid, info in table.items():
        children.setdefault(info["ppid"], []).append(pid)
    seen: list[int] = []
    stack = [root_pid]
    visited: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in visited:
            continue
        visited.add(pid)
        seen.append(pid)
        for child in children.get(pid, []):
            if child not in visited:
                stack.append(child)
    return seen


def sample_tree(root_pid: int, *, include_fds: bool = True) -> Optional[dict[str, Any]]:
    table = list_proc_table()
    root = table.get(root_pid)
    if root is None:
        return None
    pids = tree_pids(root_pid, table)
    total_cpu_ticks = 0
    tree_rss = 0
    child_comms: set[str] = set()
    for pid in pids:
        info = table.get(pid)
        if info is None:
            continue
        # cutime/cstime hold already-reaped descendants; summing with live
        # descendants counts each descendant once at any instant.
        total_cpu_ticks += (
            info["utime_ticks"] + info["stime_ticks"] +
            info["cutime_ticks"] + info["cstime_ticks"]
        )
        tree_rss += info["rss_bytes"]
        if pid != root_pid:
            child_comms.add(info["comm"])
    app_cpu_ticks = root["utime_ticks"] + root["stime_ticks"]
    fd_info = read_fd_sample(root_pid) if include_fds else None
    tree_fds = 0
    if include_fds:
        tree_fds = len(pids)  # at least one per live process; detailed fds sampled for root
        if fd_info is not None:
            tree_fds = fd_info["count"]
            for pid in pids[1:]:
                child_fd = read_fd_sample(pid)
                if child_fd is not None:
                    tree_fds += child_fd["count"]
    return {
        "root_pid": root_pid,
        "pids": pids,
        "app_cpu_ticks": app_cpu_ticks,
        "total_cpu_ticks": total_cpu_ticks,
        "app_rss_bytes": root["rss_bytes"],
        "tree_rss_bytes": tree_rss,
        "app_vmhwm_bytes": read_vmhwm(root_pid),
        "app_io": read_io_counters(root_pid),
        "app_fds": fd_info["count"] if fd_info is not None else None,
        "app_writable_regular_fds": fd_info["writable_regular"] if fd_info is not None else [],
        "tree_fds": tree_fds if fd_info is not None else None,
        "child_count": max(0, len(pids) - 1),
        "child_comms": sorted(child_comms),
        "root_state": root["state"],
    }


# ---------------------------------------------------------------------------
# Statistics and gate helpers
# ---------------------------------------------------------------------------


def percentile(values: list[float], p: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = max(1, math.ceil((p / 100.0) * len(ordered)))
    return ordered[min(len(ordered) - 1, rank - 1)]


def median_value(values: list[float]) -> Optional[float]:
    if not values:
        return None
    return float(statistics.median(values))


def trend_leak(values: list[float], min_delta: float, min_ratio: float = 0.1) -> bool:
    if len(values) < 4:
        return False
    window = max(1, len(values) // 10)
    first = median_value(values[:window])
    last = median_value(values[-window:])
    if first is None or last is None:
        return False
    delta = last - first
    if delta < min_delta:
        return False
    return delta >= max(min_delta, abs(first) * min_ratio)


def summarize_latency(values: list[Optional[float]], limit_ms: float) -> dict[str, Any]:
    numeric = [float(v) for v in values if v is not None]
    misses = [
        {"index": index, "value_ms": None if value is None else round(float(value), 3), "reason": "timeout" if value is None else f">{limit_ms:.0f}ms"}
        for index, value in enumerate(values)
        if value is None or float(value) > limit_ms
    ]
    p95 = percentile(numeric, 95)
    return {
        "count": len(values),
        "completed": len(numeric),
        "p50_ms": round(percentile(numeric, 50), 3) if numeric else None,
        "p95_ms": round(p95, 3) if p95 is not None else None,
        "max_ms": round(max(numeric), 3) if numeric else None,
        "limit_ms": limit_ms,
        "misses": misses,
        "miss_count": len(misses),
        "all_within_budget": len(misses) == 0,
        "samples_ms": [None if v is None else round(float(v), 3) for v in values],
    }


def read_git_revision() -> Optional[str]:
    """Read .git metadata as files only (no git subprocess action)."""
    try:
        head = (REPO / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head.startswith("ref: "):
        return head or None
    ref = head[5:].strip()
    ref_path = REPO / ".git" / ref
    if ref_path.is_file():
        value = ref_path.read_text(encoding="utf-8").strip()
        return value or None
    packed = _read_text_quiet(REPO / ".git" / "packed-refs")
    if packed:
        for line in packed.splitlines():
            if line.startswith("#") or " " not in line:
                continue
            sha, name = line.split(" ", 1)
            if name.strip() == ref:
                return sha.strip()
    return None


def read_host_profile() -> dict[str, Any]:
    os_release: dict[str, str] = {}
    os_text = _read_text_quiet(Path("/etc/os-release"))
    if os_text:
        for line in os_text.splitlines():
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                os_release[key.strip()] = value.strip().strip('"')
    cpu_model = None
    cpu_text = _read_text_quiet(Path("/proc/cpuinfo"))
    if cpu_text:
        for line in cpu_text.splitlines():
            if line.lower().startswith(("model name", "hardware", "cpu part")) and ":" in line:
                cpu_model = line.split(":", 1)[1].strip()
                break
    mem_total = None
    mem_text = _read_text_quiet(Path("/proc/meminfo"))
    if mem_text:
        match = re.search(r"^MemTotal:\s+(\d+)\s+kB", mem_text, re.M)
        if match:
            mem_total = int(match.group(1)) * 1024
    compiler = None
    blood = shutil.which("blood")
    if blood:
        try:
            result = subprocess.run(
                [blood, "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=2.0, check=False,
            )
            first = (result.stdout or result.stderr).splitlines()
            compiler = first[0].strip() if first else None
        except Exception:
            compiler = None
    return {
        "platform": platform.platform(),
        "system": platform.system(),
        "architecture": platform.machine(),
        "os_release": {
            "pretty_name": os_release.get("PRETTY_NAME"),
            "id": os_release.get("ID"),
            "version_id": os_release.get("VERSION_ID"),
        },
        "kernel": platform.release(),
        "cpu_model": cpu_model,
        "logical_cores": os.cpu_count(),
        "memory_total_bytes": mem_total,
        "compiler": compiler,
        "blood_path": blood,
        "docker_cli_path": shutil.which("docker"),
        "terminal_term": os.environ.get("TERM"),
        "pty_size": "80x24 (configurable)",
        "process_count_at_start": len(list_proc_table()),
        "hostname": socket.gethostname(),
        "sampling_method": (
            "/proc/<pid>/stat tree snapshots at the configured interval; application CPU is "
            "root utime+stime, helper CPU is tree total (including reaped child cutime/cstime) "
            "minus application; RSS is sampled /proc rss plus application VmHWM; wait4 rusage "
            "is recorded; latencies are measured in a real local PTY with monotonic clocks"
        ),
    }


def probe_docker_source(candidate: Path, env: dict[str, str], cwd: Path, mode: str) -> dict[str, Any]:
    argv = [str(candidate), "docker", "--json", "--docker", mode]
    res = ac.run_proc(argv, env=env, cwd=cwd, timeout=10.0)
    out: dict[str, Any] = {
        "argv": argv[1:],
        "returncode": res.returncode,
        "timed_out": res.timed_out,
        "source_status": None,
        "reason": None,
        "container_count": None,
    }
    if res.returncode != 0 or res.timed_out:
        out["error"] = res.stderr.decode("utf-8", "replace")[:200]
        return out
    try:
        record = ac.parse_json_strict(res.stdout)
        source = record.get("sources", {}).get("docker", {})
        out["source_status"] = source.get("status")
        out["reason"] = source.get("reason")
        containers = record.get("docker", {}).get("containers", [])
        if isinstance(containers, list):
            out["container_count"] = len(containers)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


# ---------------------------------------------------------------------------
# Measurement modes
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Settings:
    warmup_s: float = 30.0
    duration_s: float = 600.0
    sample_interval_s: float = 0.25
    launches: int = 30
    key_events: int = 100
    soak_seconds: float = 0.0
    soak_interval_s: float = 5.0
    soak_docker: str = "auto"
    candidate_refresh: Optional[str] = None
    pty_cols: int = 80
    pty_rows: int = 24
    launch_timeout_s: float = 5.0
    input_timeout_s: float = 1.0
    protocol: str = "full"


def candidate_argv(candidate: Path, mode: str, refresh: Optional[str]) -> list[str]:
    argv = [str(candidate)]
    if refresh:
        argv.extend(["--refresh", refresh])
    if mode == "off":
        argv.append("--docker")
        argv.append("off")
    elif mode == "auto":
        argv.append("--docker")
        argv.append("auto")
    return argv


def is_useful_frame(screen: ac.VirtualScreen, hostname: str) -> bool:
    text = screen.text()
    short = hostname.split(".")[0]
    if not hostname and not short:
        return False
    host_ok = (hostname in text) if hostname else False
    if not host_ok and short:
        host_ok = short in text
    if not host_ok:
        return False
    metric_ok = re.search(r"\d+(?:\.\d+)?%", text) is not None
    label_ok = any(token in text for token in ("CPU", "Mem", "Memory", "RAM", "Disk", "Load"))
    return metric_ok and label_ok


def make_measure_env(root: Path) -> tuple[dict[str, str], Path, dict[str, Path]]:
    dirs = {
        "home": root / "home",
        "xdg": root / "xdg",
        "work": root / "work",
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["HOME"] = str(dirs["home"])
    env["XDG_CONFIG_HOME"] = str(dirs["xdg"])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("LANG", "C.UTF-8")
    env["LC_ALL"] = "C.UTF-8"
    return env, dirs["work"], dirs


def snapshot_dirs(dirs: dict[str, Path]) -> dict[str, dict[str, Any]]:
    return {name: ac.snapshot_tree(path) for name, path in dirs.items()}


def _sample_record(snap: dict[str, Any], elapsed: float) -> dict[str, Any]:
    record = {
        "elapsed_s": round(elapsed, 4),
        "app_cpu_ticks": snap["app_cpu_ticks"],
        "total_cpu_ticks": snap["total_cpu_ticks"],
        "app_rss_bytes": snap["app_rss_bytes"],
        "tree_rss_bytes": snap["tree_rss_bytes"],
        "app_vmhwm_bytes": snap["app_vmhwm_bytes"],
        "app_fds": snap["app_fds"],
        "tree_fds": snap["tree_fds"],
        "child_count": snap["child_count"],
        "child_comms": snap["child_comms"],
        "app_io": snap["app_io"],
        "app_writable_regular_fds": snap["app_writable_regular_fds"],
    }
    return record


def measure_idle_interactive(
    candidate: Path,
    mode: str,
    settings: Settings,
    env: dict[str, str],
    work: Path,
) -> dict[str, Any]:
    argv = candidate_argv(candidate, mode, settings.candidate_refresh)
    hostname = socket.gethostname()
    session = ac.PtySession(
        argv, cols=settings.pty_cols, rows=settings.pty_rows,
        term="xterm-256color", env=env, cwd=work,
    )
    start = session.spawn_started_at
    total_window = settings.warmup_s + settings.duration_s
    first_useful_ms: Optional[float] = None
    samples: list[dict[str, Any]] = []
    last_sample_at = -1e9
    exit_code: Optional[int] = None
    quit_latency_ms: Optional[float] = None
    error: Optional[str] = None
    try:
        deadline = start + total_window + max(5.0, settings.launch_timeout_s)
        while True:
            now = time.monotonic()
            elapsed = now - start
            session._poll_child()
            if session.returncode is not None:
                exit_code = session.returncode
                break
            if first_useful_ms is None and is_useful_frame(session.screen, hostname):
                first_useful_ms = (now - start) * 1000.0
            if now - last_sample_at >= settings.sample_interval_s:
                snap = sample_tree(session.proc.pid)
                if snap is not None:
                    record = _sample_record(snap, elapsed)
                    record["phase"] = "warmup" if elapsed < settings.warmup_s else "measure"
                    samples.append(record)
                last_sample_at = now
            if elapsed >= total_window:
                break
            if now >= deadline:
                error = "warmup+duration window exceeded without exiting"
                break
            session.read_available(min(0.02, max(0.0, deadline - now)))
        if session.returncode is None:
            t_quit = time.monotonic()
            session.write(b"q")
            try:
                exit_code = session.wait_exit(timeout=max(2.0, settings.launch_timeout_s))
                quit_latency_ms = (time.monotonic() - t_quit) * 1000.0
            except AssertionError as exc:
                error = str(exc)
        else:
            exit_code = session.returncode
        rusage = None
        if session.last_rusage is not None:
            ru = session.last_rusage
            rusage = {
                "ru_utime_s": ru.ru_utime,
                "ru_stime_s": ru.ru_stime,
                "ru_maxrss_kib": ru.ru_maxrss,
            }
        survivors_ok = True
        try:
            if session.returncode is not None:
                session.assert_no_survivors()
        except AssertionError as exc:
            survivors_ok = False
            error = error or str(exc)
    finally:
        session.close()

    measure_samples = [s for s in samples if s.get("phase") == "measure"]
    if len(measure_samples) < 2:
        measure_samples = samples
    stats: dict[str, Any] = {
        "sample_count": len(samples),
        "measure_sample_count": len(measure_samples),
        "app_mean_cpu_percent": None,
        "children_mean_cpu_percent": None,
        "total_mean_cpu_percent": None,
        "app_peak_rss_bytes": None,
        "total_tree_peak_rss_bytes": None,
        "max_children": max((s["child_count"] for s in samples), default=0),
        "observed_helpers": sorted({comm for s in samples for comm in s["child_comms"]}),
        "observed_docker_child": any("docker" in s["child_comms"] for s in samples),
        "app_max_fds": max((s["app_fds"] for s in samples if s["app_fds"] is not None), default=None),
        "tree_max_fds": max((s["tree_fds"] for s in samples if s["tree_fds"] is not None), default=None),
        "writable_regular_fds_seen": sorted({fd for s in samples for fd in s["app_writable_regular_fds"]}),
        "io_counter_available": any(s["app_io"] is not None for s in samples),
        "app_write_bytes_delta": None,
        "app_wchar_bytes_delta": None,
    }
    if len(measure_samples) >= 2:
        first = measure_samples[0]
        last = measure_samples[-1]
        elapsed = last["elapsed_s"] - first["elapsed_s"]
        if elapsed > 0:
            app_ticks = last["app_cpu_ticks"] - first["app_cpu_ticks"]
            total_ticks = last["total_cpu_ticks"] - first["total_cpu_ticks"]
            app_ticks = max(0, app_ticks)
            total_ticks = max(app_ticks, total_ticks)
            child_ticks = max(0, total_ticks - app_ticks)
            stats["app_mean_cpu_percent"] = round((app_ticks / CLK_TCK) / elapsed * 100.0, 4)
            stats["children_mean_cpu_percent"] = round((child_ticks / CLK_TCK) / elapsed * 100.0, 4)
            stats["total_mean_cpu_percent"] = round((total_ticks / CLK_TCK) / elapsed * 100.0, 4)
    app_rss_values = [
        max(s["app_rss_bytes"] or 0, s["app_vmhwm_bytes"] or 0)
        for s in samples
    ]
    tree_rss_values = [s["tree_rss_bytes"] or 0 for s in samples]
    if app_rss_values:
        stats["app_peak_rss_bytes"] = max(app_rss_values)
    if tree_rss_values:
        stats["total_tree_peak_rss_bytes"] = max(tree_rss_values)
    io_values = [s["app_io"] for s in samples if s["app_io"] is not None]
    if len(io_values) >= 2:
        stats["app_write_bytes_delta"] = max(0, io_values[-1]["write_bytes"] - io_values[0]["write_bytes"])
        stats["app_wchar_bytes_delta"] = max(0, io_values[-1]["wchar"] - io_values[0]["wchar"])

    return {
        "argv": argv[1:],
        "first_useful_frame_ms": None if first_useful_ms is None else round(first_useful_ms, 3),
        "exit_code": exit_code,
        "quit_latency_ms": None if quit_latency_ms is None else round(quit_latency_ms, 3),
        "wait4_rusage": rusage,
        "survivors_ok": survivors_ok,
        "error": error,
        "stats": stats,
        "samples": samples,
    }


def measure_first_frames(
    candidate: Path,
    mode: str,
    settings: Settings,
    env: dict[str, str],
    work: Path,
) -> dict[str, Any]:
    hostname = socket.gethostname()
    argv = candidate_argv(candidate, mode, settings.candidate_refresh)
    first_samples: list[Optional[float]] = []
    exit_samples: list[Optional[float]] = []
    codes: list[Optional[int]] = []
    errors: list[Optional[str]] = []
    for _ in range(max(1, settings.launches)):
        session = ac.PtySession(
            argv, cols=settings.pty_cols, rows=settings.pty_rows,
            term="xterm-256color", env=env, cwd=work,
        )
        start = session.spawn_started_at
        first_ms: Optional[float] = None
        code: Optional[int] = None
        exit_ms: Optional[float] = None
        error: Optional[str] = None
        try:
            deadline = start + settings.launch_timeout_s
            while time.monotonic() < deadline:
                session._poll_child()
                if session.returncode is not None:
                    code = session.returncode
                    break
                if is_useful_frame(session.screen, hostname):
                    first_ms = (time.monotonic() - start) * 1000.0
                    break
                session.read_available(0.005)
            if first_ms is None and error is None and code is None:
                error = "timeout waiting for useful frame"
            if code is None:
                t_quit = time.monotonic()
                session.write(b"q")
                try:
                    code = session.wait_exit(timeout=max(2.0, settings.launch_timeout_s))
                    exit_ms = (time.monotonic() - t_quit) * 1000.0
                except AssertionError as exc:
                    error = error or str(exc)
            if session.returncode is not None:
                try:
                    session.assert_no_survivors()
                except AssertionError as exc:
                    error = error or str(exc)
        finally:
            session.close()
        first_samples.append(first_ms)
        exit_samples.append(exit_ms)
        codes.append(code)
        errors.append(error)
    return {
        "first_useful_frame": summarize_latency(first_samples, FIRST_FRAME_LIMIT_MS),
        "exit_latency": summarize_latency(exit_samples, EXIT_LIMIT_MS),
        "exit_codes": codes,
        "errors": errors,
    }


def measure_input_response(
    candidate: Path,
    mode: str,
    settings: Settings,
    env: dict[str, str],
    work: Path,
) -> dict[str, Any]:
    hostname = socket.gethostname()
    argv = candidate_argv(candidate, mode, settings.candidate_refresh)
    samples: list[Optional[float]] = []
    exit_ms: Optional[float] = None
    code: Optional[int] = None
    error: Optional[str] = None
    aborted = False
    session = ac.PtySession(
        argv, cols=settings.pty_cols, rows=settings.pty_rows,
        term="xterm-256color", env=env, cwd=work,
    )
    try:
        deadline = time.monotonic() + settings.launch_timeout_s
        while time.monotonic() < deadline:
            session._poll_child()
            if session.returncode is not None:
                error = f"exited before input test: {session.returncode}"
                break
            if is_useful_frame(session.screen, hostname):
                break
            session.read_available(0.01)
        else:
            error = "timeout waiting for useful frame before input test"

        if error is None:
            session.write(b"p")
            try:
                session.wait_until(lambda s: "PAUSED" in s.text(), timeout=settings.input_timeout_s,
                                   desc="initial pause state")
            except AssertionError as exc:
                error = str(exc)

        consecutive_timeouts = 0
        if error is None:
            for index in range(max(0, settings.key_events)):
                expected_paused = index % 2 == 1
                start = time.monotonic()
                session.write(b"p")
                got: Optional[float] = None
                while time.monotonic() - start < settings.input_timeout_s:
                    session._poll_child()
                    lines = session.screen.lines()
                    head = lines[0] if lines else ""
                    if ("PAUSED" in head) == expected_paused and "LIVE" not in head:
                        got = (time.monotonic() - start) * 1000.0
                        break
                    session.read_available(0.002)
                samples.append(got)
                if got is None:
                    consecutive_timeouts += 1
                    if consecutive_timeouts >= 3:
                        aborted = True
                        break
                else:
                    consecutive_timeouts = 0
        if session.returncode is None:
            t_quit = time.monotonic()
            session.write(b"q")
            try:
                code = session.wait_exit(timeout=max(2.0, settings.launch_timeout_s))
                exit_ms = (time.monotonic() - t_quit) * 1000.0
            except AssertionError as exc:
                error = error or str(exc)
        else:
            code = session.returncode
        if session.returncode is not None:
            try:
                session.assert_no_survivors()
            except AssertionError as exc:
                error = error or str(exc)
    finally:
        session.close()
    summary = summarize_latency(samples, INPUT_LIMIT_MS)
    summary["aborted_after_consecutive_timeouts"] = aborted
    summary["exit_code"] = code
    summary["quit_latency_ms"] = None if exit_ms is None else round(exit_ms, 3)
    summary["error"] = error
    return summary


def measure_mode(candidate: Path, mode: str, settings: Settings) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix=f"bloodstat-measure-{mode}-") as tmp:
        root = Path(tmp)
        env, work, dirs = make_measure_env(root)
        before = snapshot_dirs(dirs)
        probe = probe_docker_source(candidate, env, work, mode)
        idle = measure_idle_interactive(candidate, mode, settings, env, work)
        frames = measure_first_frames(candidate, mode, settings, env, work)
        input_resp = measure_input_response(candidate, mode, settings, env, work)
        after = snapshot_dirs(dirs)
        files_unchanged = before == after
        changed_paths = sorted({
            name for name in dirs
            if before.get(name) != after.get(name)
        })

    stats = idle["stats"]
    cpu_total = stats["total_mean_cpu_percent"]
    cpu_gate_pass = cpu_total is not None and cpu_total < CPU_LIMIT_PERCENT
    app_rss = stats["app_peak_rss_bytes"]
    tree_rss = stats["total_tree_peak_rss_bytes"]
    rss_gate_pass = (
        app_rss is not None and tree_rss is not None
        and app_rss < RSS_LIMIT_BYTES and tree_rss < RSS_LIMIT_BYTES
    )
    first_summary = frames["first_useful_frame"]
    first_gate_pass = (
        first_summary["p95_ms"] is not None
        and first_summary["p95_ms"] < FIRST_FRAME_LIMIT_MS
        and all(v is not None for v in first_summary["samples_ms"])
    )
    input_gate_pass = (
        input_resp["p95_ms"] is not None
        and input_resp["p95_ms"] < INPUT_LIMIT_MS
        and all(v is not None for v in input_resp["samples_ms"])
        and not input_resp.get("error")
    )
    exit_summary = frames["exit_latency"]
    exit_gate_pass = (
        exit_summary["p95_ms"] is not None
        and exit_summary["p95_ms"] < EXIT_LIMIT_MS
        and all(v is not None for v in exit_summary["samples_ms"])
        and (input_resp["quit_latency_ms"] is None or input_resp["quit_latency_ms"] < EXIT_LIMIT_MS)
    )
    io_delta = stats["app_write_bytes_delta"]
    writes_gate_pass = (
        files_unchanged
        and not stats["writable_regular_fds_seen"]
        and (io_delta is None or io_delta == 0)
    )
    off_no_docker = True if mode != "off" else (not stats["observed_docker_child"])
    docker_available = probe.get("source_status") == "ok"
    mode_complete = True
    mode_notes: list[str] = []
    if mode == "auto" and not docker_available:
        mode_complete = False
        mode_notes.append(
            f"Docker-available evidence incomplete: probe status={probe.get('source_status')!r}, "
            f"reason={probe.get('reason')!r}, cli={shutil.which('docker')}"
        )
    if (
        mode == "auto"
        and docker_available
        and settings.duration_s >= 10.0
        and not stats["observed_docker_child"]
    ):
        mode_complete = False
        mode_notes.append(
            "Docker-available probe succeeded but the interactive measurement did not observe the "
            "Docker helper at all; dashboard Docker sampling/helper costs are not evidenced"
        )
    if mode == "off" and stats["observed_docker_child"]:
        mode_complete = False
        mode_notes.append("Docker-off run observed a docker helper child process")
    if not stats["io_counter_available"] and writes_gate_pass:
        mode_notes.append("monitoring-write gate used file/fd snapshots only (/proc/pid/io unavailable)")

    gates = {
        "idle_cpu_under_1_percent": {
            "pass": bool(cpu_gate_pass),
            "limit_percent_of_one_core": CPU_LIMIT_PERCENT,
            "measured_total_percent": cpu_total,
            "measured_app_percent": stats["app_mean_cpu_percent"],
            "measured_children_percent": stats["children_mean_cpu_percent"],
        },
        "rss_under_20_mb": {
            "pass": bool(rss_gate_pass),
            "limit_bytes_decimal": RSS_LIMIT_BYTES,
            "app_peak_rss_bytes": app_rss,
            "total_tree_peak_rss_bytes": tree_rss,
        },
        "first_useful_frame_under_300ms": {
            "pass": bool(first_gate_pass),
            **{k: v for k, v in first_summary.items() if k != "samples_ms"},
        },
        "input_response_under_100ms": {
            "pass": bool(input_gate_pass),
            **{k: v for k, v in input_resp.items() if k not in ("samples_ms", "quit_latency_ms")},
        },
        "responsive_exit_under_1000ms": {
            "pass": bool(exit_gate_pass),
            "limit_ms": EXIT_LIMIT_MS,
            "launch_exit_p95_ms": exit_summary["p95_ms"],
            "launch_exit_samples_ms": exit_summary["samples_ms"],
            "input_session_quit_latency_ms": input_resp["quit_latency_ms"],
        },
        "zero_monitoring_writes": {
            "pass": bool(writes_gate_pass),
            "files_unchanged": files_unchanged,
            "changed_temp_dirs": changed_paths,
            "writable_regular_fds_seen": stats["writable_regular_fds_seen"],
            "app_write_bytes_delta": io_delta,
            "app_wchar_bytes_delta": stats["app_wchar_bytes_delta"],
            "io_counter_available": stats["io_counter_available"],
        },
        "docker_off_no_helper_invocation": {
            "pass": bool(off_no_docker),
            "docker_child_observed": stats["observed_docker_child"],
            "applicable": mode == "off",
        },
    }
    if mode != "off":
        gates["docker_off_no_helper_invocation"]["pass"] = True

    return {
        "mode": mode,
        "complete_evidence_for_mode": mode_complete,
        "notes": mode_notes,
        "docker_probe": probe,
        "idle": idle,
        "first_frames": frames,
        "input_response": input_resp,
        "accounting": {
            "max_concurrent_children": stats["max_children"],
            "observed_helpers": stats["observed_helpers"],
            "app_max_fds": stats["app_max_fds"],
            "tree_max_fds": stats["tree_max_fds"],
            "app_peak_rss_bytes": app_rss,
            "total_tree_peak_rss_bytes": tree_rss,
            "app_mean_cpu_percent": stats["app_mean_cpu_percent"],
            "children_mean_cpu_percent": stats["children_mean_cpu_percent"],
            "total_mean_cpu_percent": cpu_total,
            "interactive_docker_child_observed": stats["observed_docker_child"],
            "wait4_rusage": idle["wait4_rusage"],
        },
        "gates": gates,
        "files_unchanged_in_isolated_dirs": files_unchanged,
        "all_measured_gates_pass": all(bool(g["pass"]) for g in gates.values()),
    }


def measure_soak(candidate: Path, soak_docker: str, settings: Settings) -> dict[str, Any]:
    if settings.soak_seconds <= 0:
        return {
            "performed": False,
            "detail": "not run; a 24h soak remains required V1/V2 evidence and is not performed by default",
            "is_24h": False,
            "evidence_complete_for_24h": False,
        }
    with tempfile.TemporaryDirectory(prefix="bloodstat-soak-") as tmp:
        root = Path(tmp)
        env, work, dirs = make_measure_env(root)
        before = snapshot_dirs(dirs)
        argv = candidate_argv(candidate, soak_docker, settings.candidate_refresh)
        session = ac.PtySession(
            argv, cols=settings.pty_cols, rows=settings.pty_rows,
            term="xterm-256color", env=env, cwd=work,
        )
        start = session.spawn_started_at
        hostname = socket.gethostname()
        samples: list[dict[str, Any]] = []
        last_sample_at = -1e9
        error: Optional[str] = None
        code: Optional[int] = None
        exit_ms: Optional[float] = None
        try:
            while time.monotonic() - start < settings.soak_seconds:
                now = time.monotonic()
                elapsed = now - start
                session._poll_child()
                if session.returncode is not None:
                    code = session.returncode
                    error = error or f"candidate exited early with code {code}"
                    break
                if now - last_sample_at >= settings.soak_interval_s:
                    snap = sample_tree(session.proc.pid)
                    if snap is not None:
                        samples.append(_sample_record(snap, elapsed))
                    last_sample_at = now
                session.read_available(0.05)
            if session.returncode is None:
                t_quit = time.monotonic()
                session.write(b"q")
                try:
                    code = session.wait_exit(timeout=max(2.0, settings.launch_timeout_s))
                    exit_ms = (time.monotonic() - t_quit) * 1000.0
                except AssertionError as exc:
                    error = error or str(exc)
            if session.returncode is not None:
                try:
                    session.assert_no_survivors()
                except AssertionError as exc:
                    error = error or str(exc)
        finally:
            session.close()
        after = snapshot_dirs(dirs)
        files_unchanged = before == after

    rss_series = [float(s["app_rss_bytes"] or 0) for s in samples]
    tree_rss_series = [float(s["tree_rss_bytes"] or 0) for s in samples]
    fd_series = [float(s["app_fds"]) for s in samples if s["app_fds"] is not None]
    tree_fd_series = [float(s["tree_fds"]) for s in samples if s["tree_fds"] is not None]
    child_series = [float(s["child_count"]) for s in samples]
    flags = {
        "suspected_memory_growth": trend_leak(rss_series, min_delta=2_000_000, min_ratio=0.2),
        "suspected_tree_memory_growth": trend_leak(tree_rss_series, min_delta=2_000_000, min_ratio=0.2),
        "suspected_fd_growth": trend_leak(fd_series, min_delta=5.0, min_ratio=0.1),
        "suspected_tree_fd_growth": trend_leak(tree_fd_series, min_delta=5.0, min_ratio=0.1),
        "suspected_child_growth": trend_leak(child_series, min_delta=1.0, min_ratio=0.0),
    }
    max_children = max((s["child_count"] for s in samples), default=0)
    last_children = samples[-1]["child_count"] if samples else 0
    max_fds = max((s["app_fds"] for s in samples if s["app_fds"] is not None), default=None)
    is_24h = settings.soak_seconds >= SOAK_24H_SECONDS
    no_leaks = not any(flags.values()) and files_unchanged and last_children <= max_children
    clean_exit = code == 0 and exit_ms is not None and exit_ms < EXIT_LIMIT_MS
    return {
        "performed": True,
        "duration_seconds": settings.soak_seconds,
        "sample_interval_seconds": settings.soak_interval_s,
        "docker_mode": soak_docker,
        "argv": argv[1:],
        "sample_count": len(samples),
        "is_24h": is_24h,
        "flags": flags,
        "max_fds": max_fds,
        "max_children": max_children,
        "last_children": last_children,
        "files_unchanged": files_unchanged,
        "exit_code": code,
        "quit_latency_ms": None if exit_ms is None else round(exit_ms, 3),
        "error": error,
        "clean_exit": clean_exit,
        "no_leaks_observed": no_leaks,
        "evidence_complete_for_24h": bool(is_24h and no_leaks and clean_exit and not error),
        "samples": samples,
        "detail": (
            "24h duration reached; review raw samples before treating as release evidence"
            if is_24h else
            "bounded short soak only; this is NOT 24h evidence"
        ),
    }


def build_report(candidate: Path, settings: Settings, modes: list[str], revision: Optional[str]) -> dict[str, Any]:
    binary_bytes = candidate.stat().st_size
    binary_sha = ac.candidate_info(candidate).get("sha256")
    report: dict[str, Any] = {
        "harness": "bloodstat-performance",
        "schema_version": 1,
        "protocol": settings.protocol,
        "release_claim": False,
        "candidate": ac.candidate_info(candidate),
        "host_profile": read_host_profile(),
        "revision": revision or os.environ.get("BLOODSTAT_REVISION") or read_git_revision() or "unknown",
        "settings": {
            "warmup_seconds": settings.warmup_s,
            "duration_seconds": settings.duration_s,
            "sample_interval_seconds": settings.sample_interval_s,
            "launches": settings.launches,
            "key_events": settings.key_events,
            "pty_size": f"{settings.pty_cols}x{settings.pty_rows}",
            "candidate_refresh_override": settings.candidate_refresh,
            "soak_seconds": settings.soak_seconds,
            "soak_interval_seconds": settings.soak_interval_s,
            "soak_docker": settings.soak_docker,
            "units": {
                "size_and_rss": "bytes (decimal MB = 1,000,000 bytes for gate labels)",
                "cpu": "percent of one logical core",
                "latency": "milliseconds (monotonic local PTY)",
            },
        },
        "binary_size": {
            "bytes": binary_bytes,
            "decimal_mb": round(binary_bytes / 1_000_000.0, 4),
            "sha256": binary_sha,
            "limit_bytes": SIZE_LIMIT_BYTES,
            "pass": binary_bytes < SIZE_LIMIT_BYTES,
        },
        "modes": {},
        "soak": measure_soak(candidate, settings.soak_docker, settings),
    }
    for mode in modes:
        report["modes"][mode] = measure_mode(candidate, mode, settings)

    missing: list[str] = []
    if not report["binary_size"]["pass"]:
        missing.append("uncompressed executable is not under 2,000,000 bytes")
    if not report["soak"].get("is_24h"):
        missing.append("24h bounded-history soak not performed (short/default soak is not 24h evidence)")
    if not report["soak"].get("evidence_complete_for_24h"):
        missing.append("24h soak leak/FD/child/exit evidence not complete")
    if "auto" not in report["modes"]:
        missing.append("Docker-available baseline mode was not run")
    elif not report["modes"]["auto"].get("complete_evidence_for_mode"):
        missing.append("Docker-available baseline needs a host with reachable local Docker and observed containers")
    if "off" not in report["modes"]:
        missing.append("Docker-disabled baseline mode was not run")
    missing.extend([
        "measure and record both native architectures separately (arm64 and x86-64)",
        "V2 full protocol requires 30s warmup + 10min measurement, 30 launches and 100 key events per architecture",
        "V1 release evidence review and explicit release approval are outside this harness; this report is never a release claim",
    ])
    if settings.protocol != "full":
        missing.append(f"this run used protocol={settings.protocol!r}, not the full proposed V2 protocol")
    report["evidence_required"] = missing
    report["measurement_complete_for_v2"] = bool(
        settings.protocol == "full"
        and "off" in report["modes"]
        and "auto" in report["modes"]
        and report["modes"]["auto"].get("complete_evidence_for_mode")
        and report["modes"]["off"].get("complete_evidence_for_mode")
        and report["soak"].get("evidence_complete_for_24h")
        and report["binary_size"]["pass"]
        and all(m.get("all_measured_gates_pass") for m in report["modes"].values())
    )
    return report


def print_summary(report: dict[str, Any]) -> None:
    profile = report["host_profile"]
    print("bloodstat candidate performance probe (not a release claim)")
    print(f"  candidate: {report['candidate']['path']} ({report['binary_size']['bytes']} bytes, "
          f"{report['binary_size']['decimal_mb']:.3f} MB decimal) source_pass={report['binary_size']['pass']}")
    print(f"  arch={profile['architecture']} kernel={profile['kernel']} cores={profile['logical_cores']} "
          f"cpu={profile['cpu_model']!r} revision={report['revision']}")
    print(f"  protocol={report['protocol']} release_claim={report['release_claim']}")
    for mode_name, mode in sorted(report["modes"].items()):
        acc = mode["accounting"]
        print(f"  mode={mode_name} complete_evidence={mode['complete_evidence_for_mode']} "
              f"all_measured_gates_pass={mode['all_measured_gates_pass']}")
        print(f"    CPU app={acc['app_mean_cpu_percent']}% children={acc['children_mean_cpu_percent']}% "
              f"total={acc['total_mean_cpu_percent']}% (gate <{CPU_LIMIT_PERCENT}%)")
        print(f"    RSS app_peak={acc['app_peak_rss_bytes']} total_tree_peak={acc['total_tree_peak_rss_bytes']} bytes "
              f"(gate <{RSS_LIMIT_BYTES})")
        frames = mode["first_frames"]["first_useful_frame"]
        inp = mode["input_response"]
        exit_l = mode["first_frames"]["exit_latency"]
        print(f"    first frame p50={frames['p50_ms']}ms p95={frames['p95_ms']}ms "
              f"misses={frames['miss_count']} (gate <{FIRST_FRAME_LIMIT_MS}ms)")
        print(f"    input p50={inp['p50_ms']}ms p95={inp['p95_ms']}ms misses={inp['miss_count']} "
              f"(gate <{INPUT_LIMIT_MS}ms)")
        print(f"    exit p50={exit_l['p50_ms']}ms p95={exit_l['p95_ms']}ms quit={inp.get('quit_latency_ms')}ms")
        print(f"    helpers max_children={acc['max_concurrent_children']} observed={acc['observed_helpers']} "
              f"wait4={acc['wait4_rusage']}")
        writes = mode["gates"]["zero_monitoring_writes"]
        print(f"    writes pass={writes['pass']} files_unchanged={writes['files_unchanged']} "
              f"fd_writable={writes['writable_regular_fds_seen']} io_write_delta={writes['app_write_bytes_delta']}")
        for note in mode["notes"]:
            print(f"    note: {note}")
    soak = report["soak"]
    print(f"  soak: performed={soak.get('performed')} duration={soak.get('duration_seconds', 0)}s "
          f"24h={soak.get('is_24h')} flags={soak.get('flags')}")
    print(f"  measurement_complete_for_v2={report['measurement_complete_for_v2']} release_claim={report['release_claim']}")
    for item in report["evidence_required"]:
        print(f"  evidence required: {item}")


# ---------------------------------------------------------------------------
# Self-check using temporary synthetic fixtures only
# ---------------------------------------------------------------------------


SELF_CANDIDATE = r'''#!{python}
import fcntl, os, select, signal, socket, struct, subprocess, sys, termios, time, tty

args = sys.argv[1:]

def arg_value(name):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return None

mode = arg_value("--docker") or "auto"

DOCKER_JSON = """{"schema_version":1,"scope":{"command":"docker","limit":null},"sampled_at":"2023-11-14T22:13:20Z","sources":{"docker":{"status":"ok","last_success":"2023-11-14T22:13:20Z","age_seconds":0.0,"fresh":true,"reason":null}},"docker":{"containers":[]},"diagnostics":[],"coverage":[]}"""

if "docker" in args and "--json" in args:
    sys.stdout.write(DOCKER_JSON + "\n")
    sys.exit(0)
if "--help" in args:
    sys.stdout.write("Usage: bloodstat --once --watch --json --help\n")
    sys.exit(0)

if not sys.stdin.isatty() or not sys.stdout.isatty():
    sys.stdout.write(f"Host {socket.gethostname()} CPU 1.0% Mem 40.0%\n")
    sys.exit(0)

old = termios.tcgetattr(0)
tty.setraw(0)
host = socket.gethostname()
state = {"paused": False, "frame": 1, "view": "Overview", "stop": False}
helper = None
if mode == "auto":
    helper = subprocess.Popen(["/bin/sleep", "30"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def on_signal(signum, frame):
    state["stop"] = True

for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    try:
        signal.signal(sig, on_signal)
    except Exception:
        pass

def size():
    try:
        raw = fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8)
        rows, cols = struct.unpack("HHHH", raw)[:2]
        return max(1, cols), max(1, rows)
    except Exception:
        return 80, 24

def draw():
    cols, rows = size()
    status = " PAUSED" if state["paused"] else ""
    lines = [
        f"bloodstat [{state['view']}]{status} {host}",
        "CPU 2.0%  Mem 40.0%  Disk / 10.0%  Docker ok",
        "1-6 views  ? help  q quit",
    ]
    out = "\x1b[2J\x1b[H" + "\r\n".join(lines[:max(1, rows)])[:2000]
    sys.stdout.write(out)
    sys.stdout.flush()

sys.stdout.write("\x1b[?1049h\x1b[?25l")
try:
    draw()
    last_draw = time.monotonic()
    while not state["stop"]:
        if select.select([0], [], [], 0.2)[0]:
            ch = os.read(0, 1)
            if not ch or ch == b"q":
                break
            if ch == b"p":
                state["paused"] = not state["paused"]
                draw()
                last_draw = time.monotonic()
            elif ch in (b"1", b"2", b"3", b"4", b"5", b"6"):
                state["view"] = {b"1": "Overview", b"2": "Processes", b"3": "Docker", b"4": "Network", b"5": "Storage", b"6": "System"}[ch]
                draw()
                last_draw = time.monotonic()
        now = time.monotonic()
        if not state["paused"] and now - last_draw >= 1.0:
            state["frame"] += 1
            draw()
            last_draw = now
finally:
    if helper is not None:
        helper.terminate()
        try:
            helper.wait(timeout=1.0)
        except Exception:
            helper.kill()
    sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?1049l")
    sys.stdout.flush()
    termios.tcsetattr(0, termios.TCSADRAIN, old)
sys.exit(0)
'''


def run_self_check() -> int:
    ac.self_check(verbose=True)
    with tempfile.TemporaryDirectory(prefix="bloodstat-perf-self-") as tmp:
        root = Path(tmp)
        candidate = root / "stub_candidate.py"
        candidate.write_text(
            SELF_CANDIDATE.replace("#!{python}", f"#!{sys.executable}"),
            encoding="utf-8",
        )
        candidate.chmod(0o755)
        fake_bin = root / "bin"
        fake_bin.mkdir()
        fake_docker = fake_bin / "docker"
        fake_docker.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
        fake_docker.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{fake_bin}:{old_path}"
        try:
            settings = Settings(
                warmup_s=0.4,
                duration_s=2.0,
                sample_interval_s=0.08,
                launches=2,
                key_events=4,
                soak_seconds=0.6,
                soak_interval_s=0.15,
                soak_docker="auto",
                candidate_refresh=None,
                pty_cols=80,
                pty_rows=24,
                launch_timeout_s=3.0,
                input_timeout_s=0.5,
                protocol="self-check",
            )
            report = build_report(candidate, settings, ["off", "auto"], revision="self-check-fixture")
            ac.check(report["release_claim"] is False, "self-check report must not claim release")
            ac.check(report["harness"] == "bloodstat-performance", "bad harness name")
            ac.check(report["binary_size"]["pass"] is True, "stub binary size gate failed unexpectedly")
            ac.check("off" in report["modes"] and "auto" in report["modes"], "self-check modes missing")
            off = report["modes"]["off"]
            auto = report["modes"]["auto"]
            ac.check(off["docker_probe"]["source_status"] in (None, "disabled", "ok"), "probe field malformed")
            ac.check(auto["accounting"]["max_concurrent_children"] >= 1,
                     "subprocess accounting missed the auto-mode helper child")
            ac.check("sleep" in auto["accounting"]["observed_helpers"],
                     f"helper comm not recorded: {auto['accounting']['observed_helpers']}")
            ac.check(off["accounting"]["max_concurrent_children"] == 0,
                     f"off mode unexpectedly observed children: {off['accounting']['observed_helpers']}")
            for mode in (off, auto):
                ac.check(mode["idle"]["first_useful_frame_ms"] is not None,
                         f"{mode['mode']}: first frame was not detected")
                ac.check(mode["idle"]["stats"]["sample_count"] >= 3, "too few idle samples")
                ac.check(mode["first_frames"]["first_useful_frame"]["completed"] >= 1,
                         "first-frame latency samples missing")
                ac.check(mode["input_response"]["completed"] >= 1,
                         f"input samples missing: {mode['input_response']}")
                ac.check(mode["files_unchanged_in_isolated_dirs"] is True,
                         f"{mode['mode']}: stub fixture wrote files")
                ac.check(mode["gates"]["zero_monitoring_writes"]["pass"] is True,
                         f"{mode['mode']}: writes gate failed for no-write stub")
            ac.check(report["soak"]["performed"] is True, "self-check soak was not performed")
            ac.check(report["soak"]["is_24h"] is False, "short self-check soak must not count as 24h")
            ac.check(report["soak"]["sample_count"] >= 2, "soak did not collect samples")
            ac.check(any("24h" in item for item in report["evidence_required"]),
                     "evidence_required did not flag missing 24h soak")
            ac.check(report["measurement_complete_for_v2"] is False,
                     "non-full self-check must not claim complete V2 evidence")
            print("PASS [self-check] performance report structure, gates and evidence-required notes")
            print("PASS [self-check] /proc tree accounting detects auto helper and off-mode no helper")
            print("PASS [self-check] PTY latency, soak sampling and no-write gates execute with temporary fixtures")

            # Directly verify child CPU accounting with a controlled busy child.
            busy_parent = root / "busy_parent.py"
            busy_child = root / "busy_child.py"
            busy_child.write_text("import time\nend=time.monotonic()+0.35\nwhile time.monotonic()<end:\n    pass\n", encoding="utf-8")
            busy_parent.write_text(
                f"#!{sys.executable}\nimport subprocess, sys, time\n"
                f"p=subprocess.Popen([sys.executable, {str(busy_child)!r}])\np.wait()\ntime.sleep(0.2)\n",
                encoding="utf-8",
            )
            busy_parent.chmod(0o755)
            proc = subprocess.Popen([str(busy_parent)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                t0 = time.monotonic()
                snap0 = None
                while time.monotonic() - t0 < 1.0:
                    snap0 = sample_tree(proc.pid)
                    if snap0 and snap0["child_count"] >= 1:
                        break
                    time.sleep(0.02)
                ac.check(snap0 is not None and snap0["child_count"] >= 1,
                         "busy parent child not observed in process tree")
                time.sleep(0.2)
                snap1 = sample_tree(proc.pid)
                if snap1 is None:
                    # Parent may have exited; this is acceptable only after the child ran.
                    pass
                else:
                    total_delta = snap1["total_cpu_ticks"] - snap0["total_cpu_ticks"]
                    app_delta = snap1["app_cpu_ticks"] - snap0["app_cpu_ticks"]
                    ac.check(total_delta >= app_delta, "tree CPU accounting is inconsistent")
                    if proc.poll() is None:
                        ac.check(total_delta > app_delta,
                                 "child CPU was not attributed separately from sleeping parent")
            finally:
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    proc.kill()
            print("PASS [self-check] child CPU attribution works on a controlled busy child")
        finally:
            os.environ["PATH"] = old_path
    print("ok: measure_performance self-check passed")
    return 0


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Measure installed bloodstat candidate overhead against v0.1.0 V2 budgets (no release claim)."
    )
    parser.add_argument("--candidate", help="candidate executable (default: ./bloodstat or $BLOODSTAT_CANDIDATE)")
    parser.add_argument("--docker", choices=["off", "auto", "both"], default="both",
                        help="Docker modes to measure (default: both)")
    parser.add_argument("--warmup", type=float, default=30.0, help="warmup seconds (proposed V2: 30)")
    parser.add_argument("--duration", type=float, default=600.0, help="measurement seconds (proposed V2: 600)")
    parser.add_argument("--sample-interval", type=float, default=0.25, help="/proc sampling interval seconds")
    parser.add_argument("--launches", type=int, default=30, help="fresh launches for first-frame latency")
    parser.add_argument("--key-events", type=int, default=100, help="key events for input latency")
    parser.add_argument("--soak-seconds", type=float, default=0.0,
                        help="optional bounded soak duration; 0 runs no soak, 86400 is the 24h requirement")
    parser.add_argument("--soak-interval", type=float, default=5.0, help="soak sampling interval seconds")
    parser.add_argument("--soak-docker", choices=["off", "auto"], default="auto", help="Docker mode for soak")
    parser.add_argument("--candidate-refresh", help="optional --refresh override passed to candidate (not baseline)")
    parser.add_argument("--pty-cols", type=int, default=80)
    parser.add_argument("--pty-rows", type=int, default=24)
    parser.add_argument("--launch-timeout", type=float, default=5.0)
    parser.add_argument("--input-timeout", type=float, default=1.0)
    parser.add_argument("--revision", help="candidate revision label (default: env or read-only .git metadata)")
    parser.add_argument("--report-json", help="write machine-readable report with raw samples")
    parser.add_argument("--quick", action="store_true",
                        help="short smoke protocol (not V2 evidence): 1s warmup, 5s measure, 3 launches, 8 keys")
    parser.add_argument("--self-check", action="store_true",
                        help="validate harness with temporary synthetic fixtures only")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    if args.self_check:
        return run_self_check()

    if args.warmup < 0 or args.duration <= 0 or args.sample_interval <= 0:
        print("error: warmup >= 0, duration > 0 and sample-interval > 0 are required", file=sys.stderr)
        return 2
    if args.launches < 1 or args.key_events < 0 or args.soak_seconds < 0 or args.soak_interval <= 0:
        print("error: launches >= 1, key-events >= 0, soak-seconds >= 0 and soak-interval > 0 are required", file=sys.stderr)
        return 2
    candidate = ac.resolve_candidate(args.candidate)
    if args.quick:
        settings = Settings(
            warmup_s=min(args.warmup, 1.0),
            duration_s=min(args.duration, 5.0),
            sample_interval_s=min(args.sample_interval, 0.1),
            launches=min(args.launches, 3),
            key_events=min(args.key_events, 8),
            soak_seconds=args.soak_seconds,
            soak_interval_s=args.soak_interval,
            soak_docker=args.soak_docker,
            candidate_refresh=args.candidate_refresh,
            pty_cols=args.pty_cols,
            pty_rows=args.pty_rows,
            launch_timeout_s=args.launch_timeout,
            input_timeout_s=args.input_timeout,
            protocol="quick",
        )
    else:
        settings = Settings(
            warmup_s=args.warmup,
            duration_s=args.duration,
            sample_interval_s=args.sample_interval,
            launches=args.launches,
            key_events=args.key_events,
            soak_seconds=args.soak_seconds,
            soak_interval_s=args.soak_interval,
            soak_docker=args.soak_docker,
            candidate_refresh=args.candidate_refresh,
            pty_cols=args.pty_cols,
            pty_rows=args.pty_rows,
            launch_timeout_s=args.launch_timeout,
            input_timeout_s=args.input_timeout,
            protocol="full" if (
                abs(args.warmup - 30.0) < 1e-9
                and abs(args.duration - 600.0) < 1e-9
                and args.launches == 30
                and args.key_events == 100
                and args.soak_seconds >= SOAK_24H_SECONDS
            ) else "custom",
        )
    modes = ["off", "auto"] if args.docker == "both" else [args.docker]
    report = build_report(candidate, settings, modes, args.revision)
    ac.write_report(args.report_json, report)
    print_summary(report)
    # Exit nonzero when a measured gate fails or a mandatory mode was incomplete.
    measured_ok = report["binary_size"]["pass"] and all(
        mode.get("all_measured_gates_pass") and mode.get("complete_evidence_for_mode")
        for mode in report["modes"].values()
    )
    return 0 if measured_ok else 1


if __name__ == "__main__":
    sys.exit(main())
