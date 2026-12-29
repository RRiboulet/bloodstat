#!/usr/bin/python3
"""Local-only Docker CLI sampling probe for bloodstat v0.1.0-04.

This is a development/measurement tool, not the production collector.  It only
runs read-only local Docker CLI calls, bounds their runtime, and verifies the
local-only endpoint and timeout policy with synthetic stubs.  See
docs/docker-probe.md for the measured evidence and proposed deadlines.
"""

from __future__ import annotations

import argparse
import errno
import json
import math
import os
import platform
import selectors
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time

PROBE_VERSION = 1

# Proposed deadlines, justified by the measurements recorded in
# docs/docker-probe.md.  The context metadata check is local CLI metadata only.
DEADLINES_S = {
    "context": 1.0,
    "inventory": 1.5,
    "stats": 4.0,
    "inspect": 2.0,
}

KILL_GRACE_S = 0.25
DEFAULT_OUTPUT_LIMIT = 1 * 1024 * 1024  # 1 MiB

INVENTORY_ARGS = [
    "ps",
    "--all",
    "--no-trunc",
    "--format",
    "{{.ID}}\t{{.Names}}\t{{.State}}\t{{.Status}}",
]
STATS_ARGS = [
    "stats",
    "--no-stream",
    "--no-trunc",
    "--format",
    "{{.ID}}\t{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}",
]
INSPECT_FORMAT = "{{.Id}}\t{{.Name}}\t{{.State.Status}}\t{{.RestartCount}}"
CONTEXT_ARGS = [
    "context",
    "inspect",
    "--format",
    "{{.Endpoints.docker.Host}}",
]

MAX_INSPECT_IDS = 64


class ProbeCancelled(Exception):
    def __init__(self, signum: int) -> None:
        super().__init__(f"cancelled by signal {signum}")
        self.signum = signum


_ACTIVE_PGID: int | None = None
_CANCELLED_SIGNAL: int | None = None


def _signal_handler(signum, _frame):
    global _CANCELLED_SIGNAL
    _CANCELLED_SIGNAL = signum
    pgid = _ACTIVE_PGID
    if pgid is not None:
        _stop_group(pgid, signal.SIGTERM)
    raise ProbeCancelled(signum)


def _stop_group(pgid: int | None, sig: int) -> None:
    if not pgid:
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _wait4_once(pid: int):
    """Return (status, rusage) if reaped, (None, None) if still running."""
    try:
        wpid, status, rusage = os.wait4(pid, os.WNOHANG)
    except ChildProcessError:
        return "gone", None
    except InterruptedError:
        return None, None
    if wpid == pid:
        return status, rusage
    return None, None


def run_command(
    argv: list[str],
    env: dict[str, str],
    deadline_s: float,
    output_limit: int = DEFAULT_OUTPUT_LIMIT,
) -> dict:
    """Run a fixed argv command in its own process group with a hard deadline.

    Returns a dict with safe metadata only; raw stdout/stderr are kept as
    bytes for parsing/classification and are never echoed in human output.
    """
    global _ACTIVE_PGID
    start = time.monotonic()
    deadline = start + deadline_s
    result = {
        "argv": list(argv),
        "returncode": None,
        "timed_out": False,
        "truncated": False,
        "cli_missing": False,
        "spawn_error": None,
        "elapsed_ms": 0.0,
        "child_cpu_ms": 0.0,
        "child_maxrss_kib": 0,
        "stdout_bytes": b"",
        "stderr_bytes": b"",
    }

    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    except FileNotFoundError:
        result["cli_missing"] = True
        result["elapsed_ms"] = (time.monotonic() - start) * 1000.0
        return result
    except OSError as exc:
        result["spawn_error"] = errno.errorcode.get(exc.errno or 0, str(exc.errno))
        result["elapsed_ms"] = (time.monotonic() - start) * 1000.0
        return result

    pgid = proc.pid
    _ACTIVE_PGID = pgid
    selector = selectors.DefaultSelector()
    streams = [(proc.stdout, "stdout"), (proc.stderr, "stderr")]
    for stream, tag in streams:
        assert stream is not None
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, selectors.EVENT_READ, tag)

    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    timed_out = False
    truncated = False
    status = None
    rusage = None
    reaped = False

    def read_ready(timeout: float) -> None:
        nonlocal truncated
        events = selector.select(max(0.0, timeout))
        for key, _mask in events:
            tag = key.data
            try:
                chunk = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            except OSError:
                chunk = b""
            if not chunk:
                selector.unregister(key.fileobj)
                continue
            remaining = output_limit - len(buffers[tag])
            if remaining > 0:
                buffers[tag] += chunk[:remaining]
            if len(chunk) > max(0, remaining):
                truncated = True
                _stop_group(pgid, signal.SIGTERM)

    def reap_with(grace_s: float) -> None:
        nonlocal status, rusage, reaped
        end = time.monotonic() + grace_s
        while True:
            st, ru = _wait4_once(proc.pid)
            if st == "gone":
                reaped = True
                return
            if st is not None:
                status = st
                rusage = ru
                reaped = True
                proc.returncode = os.waitstatus_to_exitcode(st)
                return
            if time.monotonic() >= end:
                return
            time.sleep(0.005)

    try:
        while selector.get_map() and not truncated:
            if _CANCELLED_SIGNAL is not None:
                raise ProbeCancelled(_CANCELLED_SIGNAL)
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                _stop_group(pgid, signal.SIGTERM)
                grace_end = time.monotonic() + KILL_GRACE_S
                while selector.get_map() and time.monotonic() < grace_end:
                    read_ready(min(0.05, max(0.0, grace_end - time.monotonic())))
                if selector.get_map():
                    _stop_group(pgid, signal.SIGKILL)
                break
            read_ready(min(0.05, max(0.0, deadline - now)))

        if truncated:
            _stop_group(pgid, signal.SIGTERM)
            grace_end = time.monotonic() + KILL_GRACE_S
            while selector.get_map() and time.monotonic() < grace_end:
                read_ready(min(0.05, max(0.0, grace_end - time.monotonic())))
            if selector.get_map():
                _stop_group(pgid, signal.SIGKILL)

        # Drain anything already available (pipe closes on helper exit).
        for _ in range(10):
            if not selector.get_map():
                break
            read_ready(0.0)
            if selector.get_map():
                time.sleep(0.005)

        if timed_out or truncated:
            reap_with(KILL_GRACE_S)
            if not reaped:
                _stop_group(pgid, signal.SIGKILL)
                reap_with(0.5)
        else:
            reap_with(0.5)
            if not reaped:
                _stop_group(pgid, signal.SIGKILL)
                reap_with(0.5)

        if not reaped:
            try:
                wpid, st, ru = os.wait4(proc.pid, 0)
                if wpid == proc.pid:
                    status, rusage, reaped = st, ru, True
                    proc.returncode = os.waitstatus_to_exitcode(st)
            except ChildProcessError:
                pass
    except ProbeCancelled:
        _stop_group(pgid, signal.SIGTERM)
        grace_end = time.monotonic() + 0.2
        while time.monotonic() < grace_end and not reaped:
            st, ru = _wait4_once(proc.pid)
            if st == "gone":
                reaped = True
                break
            if st is not None:
                status, rusage, reaped = st, ru, True
                proc.returncode = os.waitstatus_to_exitcode(st)
                break
            time.sleep(0.01)
        if not reaped:
            _stop_group(pgid, signal.SIGKILL)
            try:
                wpid, st, ru = os.wait4(proc.pid, 0)
                if wpid == proc.pid:
                    status, rusage, reaped = st, ru, True
                    proc.returncode = os.waitstatus_to_exitcode(st)
            except ChildProcessError:
                pass
        raise
    finally:
        _ACTIVE_PGID = None
        selector.close()
        for stream, _tag in streams:
            try:
                stream.close()
            except OSError:
                pass

    result["elapsed_ms"] = (time.monotonic() - start) * 1000.0
    result["timed_out"] = timed_out
    result["truncated"] = truncated
    result["stdout_bytes"] = bytes(buffers["stdout"])
    result["stderr_bytes"] = bytes(buffers["stderr"])
    if reaped and rusage is not None:
        result["returncode"] = os.waitstatus_to_exitcode(status)
        result["child_cpu_ms"] = (rusage.ru_utime + rusage.ru_stime) * 1000.0
        result["child_maxrss_kib"] = int(rusage.ru_maxrss)
    elif status is not None:
        result["returncode"] = os.waitstatus_to_exitcode(status)
    return result


def classify_stderr(stderr: bytes) -> str:
    text = stderr.decode("utf-8", "replace").lower()
    if "permission denied" in text or "access is denied" in text:
        return "permission_denied"
    if (
        "cannot connect" in text
        or "failed to connect" in text
        or "connection refused" in text
        or "no such file or directory" in text
        or "is the docker daemon running" in text
    ):
        return "daemon_unreachable"
    if "context" in text and (
        "not found" in text or "invalid" in text or "no such" in text
    ):
        return "context_invalid"
    return "nonzero_exit"


def classify_result(res: dict) -> str:
    if res["cli_missing"]:
        return "cli_missing"
    if res["spawn_error"]:
        return "spawn_error"
    if res["timed_out"]:
        return "timeout"
    if res["truncated"]:
        return "output_limit"
    if res["returncode"] == 0:
        return "ok"
    return classify_stderr(res["stderr_bytes"])


def validate_endpoint(raw: str, source: str) -> dict:
    raw = raw.strip()
    lower = raw.lower()
    if lower.startswith("unix://"):
        path = raw[len("unix://") :]
        if (
            not path.startswith("/")
            or "\x00" in path
            or any(ch.isspace() for ch in path)
        ):
            return {
                "ok": False,
                "source": source,
                "reason": "invalid_local_endpoint",
            }
        return {
            "ok": True,
            "source": source,
            "endpoint": "unix://" + path,
            "reason": "ok",
        }
    if ":" in lower:
        scheme = lower.split(":", 1)[0]
    else:
        scheme = ""
    if scheme in ("tcp", "http", "https", "ssh"):
        reason = "remote_endpoint_rejected"
    else:
        reason = "unsupported_endpoint_rejected"
    return {"ok": False, "source": source, "reason": reason}


def resolve_endpoint(env: dict[str, str]) -> dict:
    """Resolve the effective Docker endpoint and allow only a local unix socket."""
    docker_host = env.get("DOCKER_HOST")
    if docker_host and docker_host.strip():
        return validate_endpoint(docker_host, "DOCKER_HOST")

    docker = shutil.which("docker", path=env.get("PATH", ""))
    if not docker:
        return {"ok": False, "source": "context", "reason": "cli_missing"}

    res = run_command(
        [docker, *CONTEXT_ARGS],
        env,
        DEADLINES_S["context"],
    )
    if res["cli_missing"]:
        return {"ok": False, "source": "context", "reason": "cli_missing"}
    if res["timed_out"]:
        return {"ok": False, "source": "context", "reason": "context_timeout"}
    if res["returncode"] != 0:
        classified = classify_result(res)
        reason = "context_invalid" if classified == "nonzero_exit" else classified
        return {"ok": False, "source": "context", "reason": reason}
    lines = res["stdout_bytes"].decode("utf-8", "replace").splitlines()
    if not lines or not lines[-1].strip():
        return {"ok": False, "source": "context", "reason": "context_invalid"}
    return validate_endpoint(lines[-1].strip(), "context")


def sanitized_child_env(env: dict[str, str], local_endpoint: str) -> dict[str, str]:
    """Force the validated local endpoint and drop remote/TLS override vars."""
    child = dict(env)
    for key in (
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_TLS",
        "DOCKER_TLS_VERIFY",
        "DOCKER_CERT_PATH",
    ):
        child.pop(key, None)
    child["DOCKER_HOST"] = local_endpoint
    return child


def parse_inventory_ids(stdout: bytes) -> list[str]:
    ids: list[str] = []
    text = stdout.decode("utf-8", "replace")
    for line in text.splitlines():
        if not line.strip():
            continue
        first = line.split("\t", 1)[0].strip()
        if len(first) >= 12 and all(c in "0123456789abcdef" for c in first.lower()):
            if first not in ids:
                ids.append(first)
    return ids


def percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    index = max(0, min(len(sorted_values) - 1, math.ceil(fraction * len(sorted_values)) - 1))
    return sorted_values[index]


def summarize_samples(samples: list[dict], display_argv: list[str]) -> dict:
    if not samples:
        return {
            "command": display_argv,
            "iterations": 0,
            "skipped": True,
        }
    walls = sorted(float(s["elapsed_ms"]) for s in samples)
    cpus = sorted(float(s["child_cpu_ms"]) for s in samples)
    rss = sorted(int(s["child_maxrss_kib"]) for s in samples)
    reasons: dict[str, int] = {}
    for sample in samples:
        reason = sample["reason"]
        reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "command": display_argv,
        "iterations": len(samples),
        "reasons": reasons,
        "timed_out": sum(1 for s in samples if s["timed_out"]),
        "wall_ms": {
            "min": round(walls[0], 2),
            "median": round(statistics.median(walls), 2),
            "p95": round(percentile(walls, 0.95), 2),
            "max": round(walls[-1], 2),
        },
        "child_cpu_ms": {
            "min": round(cpus[0], 2),
            "median": round(statistics.median(cpus), 2),
            "mean": round(statistics.fmean(cpus), 2),
            "max": round(cpus[-1], 2),
        },
        "child_maxrss_kib": {
            "median": int(statistics.median(rss)),
            "max": rss[-1],
        },
        "stdout_bytes": {
            "median": int(statistics.median([len(s["stdout_bytes"]) for s in samples])),
            "max": max(len(s["stdout_bytes"]) for s in samples),
        },
    }


def host_proc_snapshot_once() -> tuple[int, int]:
    """Read representative local /proc files and process comm names only."""
    files_read = 0
    for path in (
        "/proc/stat",
        "/proc/loadavg",
        "/proc/meminfo",
        "/proc/uptime",
        "/proc/net/dev",
        "/proc/diskstats",
    ):
        try:
            with open(path, "rb") as handle:
                handle.read()
            files_read += 1
        except OSError:
            pass
    process_entries = 0
    try:
        for name in os.listdir("/proc"):
            if name.isdigit():
                try:
                    with open(f"/proc/{name}/comm", "rb") as handle:
                        handle.read(64)
                    process_entries += 1
                except OSError:
                    pass
    except OSError:
        pass
    return files_read, process_entries


def measure_host_baseline(iterations: int) -> dict:
    if iterations <= 0:
        return {"iterations": 0, "skipped": True}
    cpu_samples: list[float] = []
    wall_samples: list[float] = []
    files_read = 0
    process_entries = 0
    for _ in range(iterations):
        t0_cpu = time.process_time()
        t0_wall = time.monotonic()
        files_read, process_entries = host_proc_snapshot_once()
        wall_samples.append((time.monotonic() - t0_wall) * 1000.0)
        cpu_samples.append((time.process_time() - t0_cpu) * 1000.0)
    return {
        "iterations": iterations,
        "files_read_per_frame": files_read,
        "process_entries_read_per_frame": process_entries,
        "process_cpu_ms_per_frame": {
            "median": round(statistics.median(cpu_samples), 3),
            "mean": round(statistics.fmean(cpu_samples), 3),
            "max": round(max(cpu_samples), 3),
        },
        "wall_ms_per_frame": {
            "median": round(statistics.median(wall_samples), 3),
            "max": round(max(wall_samples), 3),
        },
    }


def host_profile() -> dict:
    cpu_model = ""
    cpu_implementer = ""
    cpu_part = ""
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                lower = line.lower()
                if lower.startswith("model name"):
                    cpu_model = line.split(":", 1)[1].strip()
                    break
                if lower.startswith("cpu implementer") and not cpu_implementer:
                    cpu_implementer = line.split(":", 1)[1].strip()
                elif lower.startswith("cpu part") and not cpu_part:
                    cpu_part = line.split(":", 1)[1].strip()
    except OSError:
        pass
    if not cpu_model and cpu_part:
        if cpu_implementer == "0x41" and cpu_part == "0xd0c":
            cpu_model = "ARM Neoverse-N1"
        else:
            cpu_model = f"ARM implementer {cpu_implementer} part {cpu_part}"
    mem_total_bytes = None
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    mem_total_bytes = int(line.split()[1]) * 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    os_release = ""
    try:
        with open("/etc/os-release", "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("PRETTY_NAME="):
                    os_release = line.split("=", 1)[1].strip().strip('"')
                    break
    except OSError:
        pass
    kernel = platform.release()
    return {
        "architecture": platform.machine(),
        "kernel": kernel,
        "os": os_release,
        "logical_cpus": os.cpu_count(),
        "cpu_model": cpu_model,
        "cpu_implementer": cpu_implementer,
        "cpu_part": cpu_part,
        "mem_total_bytes": mem_total_bytes,
    }


def docker_cli_version(docker_bin: str, env: dict[str, str]) -> str | None:
    res = run_command(
        [docker_bin, "--version"],
        env,
        min(DEADLINES_S["context"], 0.5),
    )
    if res["returncode"] == 0 and res["stdout_bytes"].strip():
        line = res["stdout_bytes"].decode("utf-8", "replace").strip().splitlines()[-1]
        if line.startswith("Docker version "):
            return line[len("Docker version ") :].split(",", 1)[0].strip()
        return line
    return None


def measure_external_command(
    docker_bin: str,
    base_args: list[str],
    env: dict[str, str],
    iterations: int,
    deadline_s: float,
    parse_ids: bool = False,
) -> tuple[dict, list[str], list[dict]]:
    samples: list[dict] = []
    ids: list[str] = []
    for _ in range(max(0, iterations)):
        res = run_command([docker_bin, *base_args], env, deadline_s)
        reason = classify_result(res)
        if reason == "ok" and parse_ids:
            parsed = parse_inventory_ids(res["stdout_bytes"])
            if parsed:
                ids = parsed
        samples.append(
            {
                "elapsed_ms": res["elapsed_ms"],
                "child_cpu_ms": res["child_cpu_ms"],
                "child_maxrss_kib": res["child_maxrss_kib"],
                "returncode": res["returncode"],
                "timed_out": res["timed_out"],
                "reason": reason,
                "stdout_bytes": res["stdout_bytes"],
                "stderr_bytes": res["stderr_bytes"],
            }
        )
    return summarize_samples(samples, ["docker", *base_args]), ids, samples


def build_measure_report(env: dict[str, str], args) -> tuple[dict, int]:
    host = host_profile()
    host_baseline = measure_host_baseline(args.host_iterations)
    docker_off = {
        "child_invocations_per_5s": 0,
        "child_cpu_ms_per_5s": 0.0,
        "child_maxrss_kib": 0,
        "child_wall_ms_per_5s": 0.0,
        "host_proc_baseline": host_baseline,
    }
    report: dict = {
        "probe": "docker",
        "probe_version": PROBE_VERSION,
        "ticket": "v0.1.0-04",
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": host,
        "proposed_deadlines_s": dict(DEADLINES_S),
        "max_output_bytes": DEFAULT_OUTPUT_LIMIT,
        "docker_off": docker_off,
        "commands": {},
        "policy": {},
        "docker_status": "disabled",
    }

    if args.docker_off:
        report["docker_status"] = "disabled"
        report["policy"] = {"ok": False, "source": "off", "reason": "disabled"}
        for name, base in (
            ("context_metadata", CONTEXT_ARGS),
            ("inventory", INVENTORY_ARGS),
            ("stats", STATS_ARGS),
            ("inspect", ["inspect", "--type", "container", "--format", INSPECT_FORMAT]),
        ):
            report["commands"][name] = {
                "command": ["docker", *base],
                "iterations": 0,
                "skipped": True,
                "skip_reason": "disabled",
            }
        return report, 0

    policy = resolve_endpoint(env)
    report["policy"] = policy
    if not policy["ok"]:
        remote_rejected = policy["reason"] in (
            "remote_endpoint_rejected",
            "unsupported_endpoint_rejected",
            "invalid_local_endpoint",
        )
        report["docker_status"] = "unavailable"
        report["docker_unavailable_reason"] = policy["reason"]
        report["commands"] = {
            "context_metadata": {
                "command": ["docker", *CONTEXT_ARGS],
                "iterations": 0,
                "skipped": True,
                "skip_reason": policy["reason"],
            },
            "inventory": {
                "command": ["docker", *INVENTORY_ARGS],
                "iterations": 0,
                "skipped": True,
                "skip_reason": policy["reason"],
            },
            "stats": {
                "command": ["docker", *STATS_ARGS],
                "iterations": 0,
                "skipped": True,
                "skip_reason": policy["reason"],
            },
            "inspect": {
                "command": [
                    "docker",
                    "inspect",
                    "--type",
                    "container",
                    "--format",
                    INSPECT_FORMAT,
                ],
                "iterations": 0,
                "skipped": True,
                "skip_reason": policy["reason"],
            },
        }
        return report, 3 if remote_rejected else 0

    local_endpoint = policy["endpoint"]
    docker_bin = shutil.which("docker", path=env.get("PATH", ""))
    if not docker_bin:
        report["docker_status"] = "unavailable"
        report["policy"] = {
            "ok": False,
            "source": policy.get("source", "context"),
            "reason": "cli_missing",
        }
        return report, 0

    child_env = sanitized_child_env(env, local_endpoint)

    context_summary, _, _ = measure_external_command(
        docker_bin,
        CONTEXT_ARGS,
        env,
        args.context_iterations,
        DEADLINES_S["context"],
    )
    inventory_summary, ids, inv_samples = measure_external_command(
        docker_bin,
        INVENTORY_ARGS,
        child_env,
        args.iterations,
        DEADLINES_S["inventory"],
        parse_ids=True,
    )
    stats_summary, _, stats_samples = measure_external_command(
        docker_bin,
        STATS_ARGS,
        child_env,
        args.stats_iterations,
        DEADLINES_S["stats"],
    )

    inspect_base = ["inspect", "--type", "container", "--format", INSPECT_FORMAT]
    inspect_display = ["docker", *inspect_base]
    if not ids:
        inspect_summary = {
            "command": inspect_display,
            "iterations": 0,
            "skipped": True,
            "skip_reason": "no_container_ids_from_inventory",
        }
    elif args.inspect_iterations <= 0:
        inspect_summary = {
            "command": inspect_display,
            "iterations": 0,
            "skipped": True,
            "skip_reason": "iterations_zero",
        }
    else:
        inspect_ids = ids[:MAX_INSPECT_IDS]
        inspect_summary, _, _ = measure_external_command(
            docker_bin,
            [*inspect_base, *inspect_ids],
            child_env,
            args.inspect_iterations,
            DEADLINES_S["inspect"],
        )
        inspect_summary["command"] = inspect_display
        inspect_summary["container_ids_argument_count"] = len(inspect_ids)

    report["commands"] = {
        "context_metadata": context_summary,
        "inventory": inventory_summary,
        "stats": stats_summary,
        "inspect": inspect_summary,
    }
    report["container_count"] = len(ids)
    report["docker_cli_version"] = docker_cli_version(docker_bin, child_env)

    # Status is based on the most recent inventory attempt, keeping empty
    # success distinct from unavailable/denied/timeout.
    last_reason = inv_samples[-1]["reason"] if inv_samples else "not_measured"
    if last_reason == "ok":
        report["docker_status"] = "available" if ids else "available_empty"
    else:
        report["docker_status"] = "unavailable"
        report["docker_unavailable_reason"] = last_reason

    # Simple steady-state projection for the 1% of one core idle budget.
    def mean_cpu(summary: dict) -> float:
        return float(summary.get("child_cpu_ms", {}).get("mean", 0.0))

    inv_cpu = mean_cpu(inventory_summary)
    stats_cpu = mean_cpu(stats_summary)
    inspect_cpu = mean_cpu(inspect_summary)
    host_cpu_per_frame = float(
        host_baseline.get("process_cpu_ms_per_frame", {}).get("mean", 0.0)
    )
    host_cpu_per_5s = host_cpu_per_frame * (5.0 / 2.0)

    def projected_percent(parts: list[tuple[float, float]]) -> float:
        cpu_per_5s = host_cpu_per_5s + sum(cpu * (5.0 / cadence) for cpu, cadence in parts)
        return round((cpu_per_5s / 5000.0) * 100.0, 3)

    report["projection"] = {
        "budget_one_core_percent": 1.0,
        "budget_cpu_ms_per_5s": 50.0,
        "host_proc_cpu_ms_per_5s_at_2s_frame": round(host_cpu_per_5s, 3),
        "docker_off_one_core_percent": round((host_cpu_per_5s / 5000.0) * 100.0, 3),
        "current_5s_cadence_one_core_percent": {
            "inventory_only": projected_percent([(inv_cpu, 5.0)]),
            "inventory_plus_stats": projected_percent(
                [(inv_cpu, 5.0), (stats_cpu, 5.0)]
            ),
            "inventory_plus_stats_plus_inspect": projected_percent(
                [(inv_cpu, 5.0), (stats_cpu, 5.0), (inspect_cpu, 5.0)]
            ),
        },
        "staggered_fallback_one_core_percent": {
            "inventory_10s_stats_15s_inspect_30s": projected_percent(
                [(inv_cpu, 10.0), (stats_cpu, 15.0), (inspect_cpu, 30.0)]
            )
        },
    }
    return report, 0


def print_measure_human(report: dict, label: str = "measure") -> None:
    print(f"bloodstat docker probe ({label})")
    host = report.get("host", {})
    print(
        "host: {arch} {os} kernel={kernel} cpus={cpus} cpu={cpu} mem_bytes={mem}".format(
            arch=host.get("architecture", "?"),
            os=host.get("os", "?"),
            kernel=host.get("kernel", "?"),
            cpus=host.get("logical_cpus", "?"),
            cpu=host.get("cpu_model", "?"),
            mem=host.get("mem_total_bytes", "?"),
        )
    )
    policy = report.get("policy", {})
    if policy.get("ok"):
        print(
            f"policy: ok source={policy.get('source')} endpoint={policy.get('endpoint')}"
        )
    else:
        print(f"policy: rejected source={policy.get('source')} reason={policy.get('reason')}")
    print(f"docker_status: {report.get('docker_status')}")
    if report.get("docker_unavailable_reason"):
        print(f"docker_unavailable_reason: {report['docker_unavailable_reason']}")
    print(f"proposed_deadlines_s: {report.get('proposed_deadlines_s')}")
    commands = report.get("commands", {})
    for name in ("context_metadata", "inventory", "stats", "inspect"):
        summary = commands.get(name, {})
        if summary.get("skipped"):
            print(
                f"  {name}: skipped ({summary.get('skip_reason', 'unknown')}) "
                f"command={summary.get('command')}"
            )
            continue
        print(
            f"  {name}: n={summary.get('iterations')} "
            f"wall_ms={summary.get('wall_ms')} "
            f"child_cpu_ms={summary.get('child_cpu_ms')} "
            f"child_maxrss_kib={summary.get('child_maxrss_kib')} "
            f"reasons={summary.get('reasons')}"
        )
        print(f"    command={summary.get('command')}")
    if "projection" in report:
        print(f"projection: {report['projection']}")
    off = report.get("docker_off", {})
    print(f"docker_off: {off}")


def _write_stub(directory: str) -> str:
    stub_path = os.path.join(directory, "docker")
    stub_source = r'''#!/usr/bin/python3
import json
import os
import subprocess
import sys
import time

args = sys.argv[1:]
log_path = os.environ.get("PROBE_STUB_LOG")
if log_path:
    record = {
        "argv": args,
        "docker_host": os.environ.get("DOCKER_HOST"),
        "docker_context_present": "DOCKER_CONTEXT" in os.environ,
        "docker_tls_verify_present": "DOCKER_TLS_VERIFY" in os.environ,
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "pgid": os.getpgrp(),
    }
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")

def emit_ok(args):
    if args and args[0] == "context" and len(args) >= 2 and args[1] == "inspect":
        rc = int(os.environ.get("PROBE_STUB_CONTEXT_RC", "0"))
        if rc != 0:
            sys.stderr.write("context not found: SECRET_CONTEXT_ERROR_MARKER\n")
            return rc
        host = os.environ.get("PROBE_STUB_CONTEXT_HOST", "unix:///var/run/docker.sock")
        sys.stdout.write(host + "\n")
        return 0
    if args and args[0] == "ps":
        if os.environ.get("PROBE_STUB_EMPTY") != "1":
            sys.stdout.write(
                "1111111111111111111111111111111111111111111111111111111111111111\tweb\trunning\tUp 2 hours (healthy)\n"
                "2222222222222222222222222222222222222222222222222222222222222222\tweb-worker\texited\tExited (0) 3 minutes ago\n"
            )
        return 0
    if args and args[0] == "stats":
        if os.environ.get("PROBE_STUB_EMPTY") != "1":
            sys.stdout.write(
                "1111111111111111111111111111111111111111111111111111111111111111\tweb\t1.50%\t12.5MiB / 100MiB\n"
                "2222222222222222222222222222222222222222222222222222222222222222\tweb-worker\t0.00%\t0B / 100MiB\n"
            )
        return 0
    if args and args[0] == "inspect":
        if os.environ.get("PROBE_STUB_EMPTY") != "1":
            sys.stdout.write(
                "1111111111111111111111111111111111111111111111111111111111111111\t/web\trunning\t0\n"
                "2222222222222222222222222222222222222222222222222222222222222222\t/web-worker\texited\t2\n"
            )
        return 0
    return 1

mode = os.environ.get("PROBE_STUB_MODE", "ok")
if mode == "denied":
    sys.stderr.write("SECRET_STUB_ERROR_MARKER permission denied while trying to connect\n")
    sys.exit(1)
if mode == "hang":
    if args and args[0] == "context" and len(args) >= 2 and args[1] == "inspect":
        sys.exit(emit_ok(args))
    hang_cmds = [c for c in os.environ.get("PROBE_STUB_HANG", "ps,stats,inspect").split(",") if c]
    command = args[0] if args else ""
    if command in hang_cmds:
        child = subprocess.Popen(["/bin/sleep", "300"])
        pidlog = os.environ.get("PROBE_STUB_PIDLOG")
        if pidlog:
            with open(pidlog, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "stub_pid": os.getpid(),
                    "stub_ppid": os.getppid(),
                    "stub_pgid": os.getpgrp(),
                    "child_pid": child.pid,
                    "argv": args,
                }) + "\n")
        time.sleep(300)
        sys.exit(0)
sys.exit(emit_ok(args))
'''
    with open(stub_path, "w", encoding="utf-8") as handle:
        handle.write(stub_source)
    os.chmod(stub_path, 0o755)
    return stub_path


def _read_json_lines(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    records: list[dict] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return records


def _find_log_marker(path: str, marker: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return marker in handle.read()
    except OSError:
        return False


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Treat zombies as gone for helper-leak checks.
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
            state = handle.read().split(") ", 1)[1].split()[0]
            return state != "Z"
    except (OSError, IndexError):
        return False


def _probe_command(args: list[str]) -> list[str]:
    return [sys.executable, os.path.abspath(__file__), *args]


def _probe_env(base_env: dict[str, str], bin_dir: str | None = None, **extra) -> dict[str, str]:
    env = dict(base_env)
    for key in (
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_TLS",
        "DOCKER_TLS_VERIFY",
        "DOCKER_CERT_PATH",
    ):
        env.pop(key, None)
    if bin_dir is not None:
        env["PATH"] = bin_dir
    env.update({k: str(v) for k, v in extra.items()})
    return env


def _run_probe(
    args: list[str],
    env: dict[str, str],
    timeout: float = 30.0,
    strace_file: str | None = None,
) -> subprocess.CompletedProcess:
    cmd = _probe_command(args)
    if strace_file is not None:
        strace = shutil.which("strace")
        if strace:
            cmd = [strace, "-f", "-e", "trace=network", "-o", strace_file, *cmd]
    return subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )


def _network_trace_ok(trace_path: str) -> tuple[bool, str]:
    if not os.path.exists(trace_path):
        return True, "strace unavailable or produced no trace"
    with open(trace_path, "r", encoding="utf-8", errors="replace") as handle:
        text = handle.read()
    bad_lines = [
        line
        for line in text.splitlines()
        if "AF_INET" in line or "AF_INET6" in line
    ]
    if bad_lines:
        return False, f"unexpected network trace: {bad_lines[:2]}"
    return True, "no AF_INET/AF_INET6 syscalls"


def run_verify() -> tuple[dict, int]:
    checks: list[dict] = []
    original_env = dict(os.environ)
    real_docker = shutil.which("docker", path=original_env.get("PATH", ""))
    secret_marker = "BLOODSTAT_PROBE_SECRET_MARKER_7f3c"

    def add_check(name: str, ok: bool, details: dict) -> None:
        checks.append({"name": name, "ok": bool(ok), "details": details})

    with tempfile.TemporaryDirectory(prefix="bloodstat-docker-probe-") as tmp:
        bin_dir = os.path.join(tmp, "bin")
        empty_bin = os.path.join(tmp, "empty-bin")
        os.makedirs(bin_dir)
        os.makedirs(empty_bin)
        _write_stub(bin_dir)

        # 1. Local stub: fixed argv, sanitized child env, no secret in output.
        log_path = os.path.join(tmp, "ok.log")
        env = _probe_env(
            original_env,
            bin_dir,
            PROBE_STUB_LOG=log_path,
            PROBE_STUB_CONTEXT_HOST="unix:///tmp/probe-stub.sock",
            PROBE_STUB_MODE="ok",
            BLOODSTAT_PROBE_SECRET_MARKER=secret_marker,
        )
        res = _run_probe(
            [
                "measure",
                "--json",
                "--host-iterations",
                "2",
                "--context-iterations",
                "1",
                "--iterations",
                "2",
                "--stats-iterations",
                "1",
                "--inspect-iterations",
                "2",
            ],
            env,
        )
        try:
            report = json.loads(res.stdout)
        except json.JSONDecodeError:
            report = {}
        calls = _read_json_lines(log_path)
        non_context = [c for c in calls if c["argv"] and c["argv"][0] != "context"]
        expected_inv = ["ps", "--all", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}\t{{.State}}\t{{.Status}}"]
        expected_stats = ["stats", "--no-stream", "--no-trunc", "--format", "{{.ID}}\t{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}"]
        had_ps = any(c["argv"] == expected_inv for c in calls)
        had_stats = any(c["argv"] == expected_stats for c in calls)
        had_inspect = any(
            c["argv"][:5]
            == [
                "inspect",
                "--type",
                "container",
                "--format",
                INSPECT_FORMAT,
            ]
            and len(c["argv"]) == 7
            for c in calls
        )
        env_sanitized = all(
            c["docker_host"] == "unix:///tmp/probe-stub.sock"
            and not c["docker_context_present"]
            and not c["docker_tls_verify_present"]
            for c in non_context
        )
        ok = (
            res.returncode == 0
            and report.get("docker_status") == "available"
            and report.get("container_count") == 2
            and had_ps
            and had_stats
            and had_inspect
            and env_sanitized
            and secret_marker not in res.stdout
            and secret_marker not in res.stderr
        )
        add_check(
            "local-stub-fixed-argv-env",
            ok,
            {
                "exit": res.returncode,
                "docker_status": report.get("docker_status"),
                "container_count": report.get("container_count"),
                "observed_commands": [c["argv"] for c in calls],
                "child_env_forced_local": env_sanitized,
                "secret_marker_in_output": secret_marker in res.stdout or secret_marker in res.stderr,
            },
        )

        # 2. Empty inventory success is distinct from unavailable.
        empty_log = os.path.join(tmp, "empty.log")
        env_empty = _probe_env(
            original_env,
            bin_dir,
            PROBE_STUB_LOG=empty_log,
            PROBE_STUB_CONTEXT_HOST="unix:///tmp/probe-stub.sock",
            PROBE_STUB_MODE="ok",
            PROBE_STUB_EMPTY="1",
        )
        res_empty = _run_probe(
            [
                "measure",
                "--json",
                "--host-iterations",
                "1",
                "--context-iterations",
                "1",
                "--iterations",
                "1",
                "--stats-iterations",
                "1",
                "--inspect-iterations",
                "1",
            ],
            env_empty,
        )
        try:
            empty_report = json.loads(res_empty.stdout)
        except json.JSONDecodeError:
            empty_report = {}
        add_check(
            "empty-inventory-distinct",
            res_empty.returncode == 0
            and empty_report.get("docker_status") == "available_empty"
            and empty_report.get("container_count") == 0,
            {
                "exit": res_empty.returncode,
                "docker_status": empty_report.get("docker_status"),
                "container_count": empty_report.get("container_count"),
            },
        )

        # 3. Missing CLI is safe and classified.
        env_missing = _probe_env(
            original_env,
            empty_bin,
            PROBE_STUB_LOG=os.path.join(tmp, "missing.log"),
        )
        res_missing = _run_probe(
            ["measure", "--json", "--host-iterations", "1", "--iterations", "1"],
            env_missing,
        )
        try:
            missing_report = json.loads(res_missing.stdout)
        except json.JSONDecodeError:
            missing_report = {}
        add_check(
            "missing-cli-safe",
            res_missing.returncode == 0
            and missing_report.get("docker_status") == "unavailable"
            and missing_report.get("docker_unavailable_reason") == "cli_missing",
            {
                "exit": res_missing.returncode,
                "docker_status": missing_report.get("docker_status"),
                "reason": missing_report.get("docker_unavailable_reason"),
            },
        )

        # 4. Denied access is safe, distinct, and raw stderr is not echoed.
        denied_log = os.path.join(tmp, "denied.log")
        env_denied = _probe_env(
            original_env,
            bin_dir,
            PROBE_STUB_LOG=denied_log,
            PROBE_STUB_CONTEXT_HOST="unix:///tmp/probe-stub.sock",
            PROBE_STUB_MODE="denied",
        )
        res_denied = _run_probe(
            [
                "measure",
                "--json",
                "--host-iterations",
                "1",
                "--context-iterations",
                "1",
                "--iterations",
                "2",
                "--stats-iterations",
                "1",
                "--inspect-iterations", "1",
            ],
            env_denied,
        )
        try:
            denied_report = json.loads(res_denied.stdout)
        except json.JSONDecodeError:
            denied_report = {}
        add_check(
            "denied-access-safe-reason",
            res_denied.returncode == 0
            and denied_report.get("docker_status") == "unavailable"
            and denied_report.get("docker_unavailable_reason") == "permission_denied"
            and "SECRET_STUB_ERROR_MARKER" not in res_denied.stdout
            and "SECRET_STUB_ERROR_MARKER" not in res_denied.stderr,
            {
                "exit": res_denied.returncode,
                "docker_status": denied_report.get("docker_status"),
                "reason": denied_report.get("docker_unavailable_reason"),
                "stderr_echoed": "SECRET_STUB_ERROR_MARKER" in res_denied.stderr,
            },
        )

        # 5. Remote DOCKER_HOST rejected before any docker invocation; no
        # network connection under strace; credentials not echoed.
        remote_log = os.path.join(tmp, "remote-env.log")
        trace_remote = os.path.join(tmp, "remote-env.strace")
        env_remote = _probe_env(
            original_env,
            bin_dir,
            PROBE_STUB_LOG=remote_log,
            PROBE_STUB_CONTEXT_HOST="unix:///tmp/probe-stub.sock",
        )
        env_remote["DOCKER_HOST"] = "tcp://user:supersecret@127.0.0.1:9"
        res_remote = _run_probe(
            ["measure", "--json", "--host-iterations", "1", "--iterations", "1"],
            env_remote,
            strace_file=trace_remote,
        )
        trace_ok, trace_detail = _network_trace_ok(trace_remote)
        remote_calls = _read_json_lines(remote_log)
        add_check(
            "remote-env-rejected-before-contact",
            res_remote.returncode == 3
            and len(remote_calls) == 0
            and res_remote.stdout.strip() == ""
            and "remote_endpoint_rejected" in res_remote.stderr
            and "supersecret" not in res_remote.stdout
            and "supersecret" not in res_remote.stderr
            and trace_ok,
            {
                "exit": res_remote.returncode,
                "stub_invocations": len(remote_calls),
                "reason_in_stderr": "remote_endpoint_rejected" in res_remote.stderr,
                "credential_echoed": "supersecret" in res_remote.stderr
                or "supersecret" in res_remote.stdout,
                "network_trace": trace_detail,
            },
        )

        # 6. Remote context metadata rejected before ps/stats/inspect.
        ctx_log = os.path.join(tmp, "remote-context.log")
        trace_ctx = os.path.join(tmp, "remote-context.strace")
        env_ctx = _probe_env(
            original_env,
            bin_dir,
            PROBE_STUB_LOG=ctx_log,
            PROBE_STUB_CONTEXT_HOST="ssh://operator@203.0.113.10:22",
            PROBE_STUB_MODE="ok",
        )
        res_ctx = _run_probe(
            ["measure", "--json", "--host-iterations", "1", "--iterations", "1"],
            env_ctx,
            strace_file=trace_ctx,
        )
        ctx_calls = _read_json_lines(ctx_log)
        ctx_only_metadata = all(
            c["argv"] and c["argv"][0] == "context" for c in ctx_calls
        )
        trace_ctx_ok, trace_ctx_detail = _network_trace_ok(trace_ctx)
        add_check(
            "remote-context-rejected-before-daemon-command",
            res_ctx.returncode == 3
            and len(ctx_calls) == 1
            and ctx_only_metadata
            and "remote_endpoint_rejected" in res_ctx.stderr
            and "203.0.113.10" not in res_ctx.stdout
            and "203.0.113.10" not in res_ctx.stderr
            and trace_ctx_ok,
            {
                "exit": res_ctx.returncode,
                "stub_commands": [c["argv"] for c in ctx_calls],
                "only_context_metadata_called": ctx_only_metadata,
                "reason_in_stderr": "remote_endpoint_rejected" in res_ctx.stderr,
                "endpoint_echoed": "203.0.113.10" in res_ctx.stderr,
                "network_trace": trace_ctx_detail,
            },
        )

        # 7. Real Docker config currentContext=remote (temp DOCKER_CONFIG only,
        # no daemon contact).  Uses the real CLI for context metadata and
        # strace to prove no remote connection.
        real_ctx_ok = True
        real_ctx_details: dict = {}
        if not real_docker:
            real_ctx_details = {"skipped": "real docker binary not found"}
        else:
            cfg = os.path.join(tmp, "docker-config")
            os.makedirs(cfg)
            ctx_env = dict(original_env)
            ctx_env["DOCKER_CONFIG"] = cfg
            for key in ("DOCKER_HOST", "DOCKER_CONTEXT"):
                ctx_env.pop(key, None)
            create = subprocess.run(
                [
                    real_docker,
                    "context",
                    "create",
                    "probe-remote-test",
                    "--docker",
                    "host=tcp://127.0.0.1:9",
                ],
                env=ctx_env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            use = subprocess.run(
                [real_docker, "context", "use", "probe-remote-test"],
                env=ctx_env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            trace_real = os.path.join(tmp, "real-remote-context.strace")
            if create.returncode == 0 and use.returncode == 0:
                res_real = _run_probe(
                    [
                        "measure",
                        "--json",
                        "--host-iterations",
                        "1",
                        "--iterations",
                        "1",
                    ],
                    ctx_env,
                    strace_file=trace_real,
                )
                trace_real_ok, trace_real_detail = _network_trace_ok(trace_real)
                real_ctx_ok = (
                    res_real.returncode == 3
                    and "remote_endpoint_rejected" in res_real.stderr
                    and "tcp://" not in res_real.stderr
                    and "127.0.0.1" not in res_real.stderr
                    and trace_real_ok
                )
                real_ctx_details = {
                    "exit": res_real.returncode,
                    "reason_in_stderr": "remote_endpoint_rejected" in res_real.stderr,
                    "endpoint_echoed": "127.0.0.1" in res_real.stderr,
                    "network_trace": trace_real_detail,
                }
            else:
                real_ctx_ok = True
                real_ctx_details = {
                    "skipped": "temp context create/use failed",
                    "create_exit": create.returncode,
                    "use_exit": use.returncode,
                }
        add_check("real-config-remote-context-rejected", real_ctx_ok, real_ctx_details)

        # 8. Hanging stub: bounded timeout, process tree killed/reaped, no helper
        # left behind.  Test each command type with the proposed real deadline.
        for command_name, hang_cmds, measure_args, expected_elapsed_limit in (
            (
                "inventory",
                "ps",
                ["--iterations", "1", "--stats-iterations", "0", "--inspect-iterations", "0"],
                DEADLINES_S["inventory"] + 0.75,
            ),
            (
                "inspect",
                "inspect",
                ["--iterations", "1", "--stats-iterations", "0", "--inspect-iterations", "1"],
                DEADLINES_S["inspect"] + 0.75,
            ),
            (
                "stats",
                "stats",
                ["--iterations", "1", "--stats-iterations", "1", "--inspect-iterations", "0"],
                DEADLINES_S["inventory"] + DEADLINES_S["stats"] + 1.0,
            ),
        ):
            pidlog = os.path.join(tmp, f"hang-{command_name}.pids")
            log = os.path.join(tmp, f"hang-{command_name}.log")
            env_hang = _probe_env(
                original_env,
                bin_dir,
                PROBE_STUB_LOG=log,
                PROBE_STUB_CONTEXT_HOST="unix:///tmp/probe-stub.sock",
                PROBE_STUB_MODE="hang",
                PROBE_STUB_HANG=hang_cmds,
                PROBE_STUB_PIDLOG=pidlog,
            )
            started = time.monotonic()
            res_hang = _run_probe(
                [
                    "measure",
                    "--json",
                    "--host-iterations",
                    "1",
                    "--context-iterations",
                    "1",
                    *measure_args,
                ],
                env_hang,
                timeout=expected_elapsed_limit + 5.0,
            )
            elapsed = time.monotonic() - started
            try:
                hang_report = json.loads(res_hang.stdout)
            except json.JSONDecodeError:
                hang_report = {}
            pid_records = _read_json_lines(pidlog)
            pids: list[int] = []
            for record in pid_records:
                for key in ("stub_pid", "child_pid"):
                    if isinstance(record.get(key), int):
                        pids.append(record[key])
            time.sleep(0.1)
            alive = [pid for pid in pids if _pid_alive(pid)]
            summary = hang_report.get("commands", {}).get(command_name, {})
            add_check(
                f"hanging-{command_name}-bounded-no-helper",
                res_hang.returncode == 0
                and elapsed <= expected_elapsed_limit
                and summary.get("timed_out", 0) >= 1
                and len(pid_records) >= 1
                and not alive,
                {
                    "exit": res_hang.returncode,
                    "elapsed_s": round(elapsed, 3),
                    "elapsed_limit_s": expected_elapsed_limit,
                    "timed_out_samples": summary.get("timed_out"),
                    "process_tree_records": pid_records,
                    "alive_after_cleanup": alive,
                },
            )

        # 9. Cancellation: SIGTERM while timed command is running kills the
        # process group and exits promptly without leaving helpers.
        pidlog = os.path.join(tmp, "cancel.pids")
        log = os.path.join(tmp, "cancel.log")
        env_cancel = _probe_env(
            original_env,
            bin_dir,
            PROBE_STUB_LOG=log,
            PROBE_STUB_CONTEXT_HOST="unix:///tmp/probe-stub.sock",
            PROBE_STUB_MODE="hang",
            PROBE_STUB_HANG="ps",
            PROBE_STUB_PIDLOG=pidlog,
        )
        proc = subprocess.Popen(
            _probe_command(
                [
                    "measure",
                    "--json",
                    "--host-iterations",
                    "1",
                    "--context-iterations",
                    "1",
                    "--iterations",
                    "1",
                    "--stats-iterations",
                    "0",
                    "--inspect-iterations",
                    "0",
                ]
            ),
            env=env_cancel,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        )
        cancel_started = time.monotonic()
        pid_records: list[dict] = []
        while time.monotonic() - cancel_started < 5.0:
            pid_records = _read_json_lines(pidlog)
            if pid_records:
                break
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        if pid_records:
            proc.send_signal(signal.SIGTERM)
        try:
            out_cancel, err_cancel = proc.communicate(timeout=3.0)
            cancel_exited = True
        except subprocess.TimeoutExpired:
            proc.kill()
            out_cancel, err_cancel = proc.communicate()
            cancel_exited = False
        cancel_elapsed = time.monotonic() - cancel_started
        pids = []
        for record in pid_records:
            for key in ("stub_pid", "child_pid"):
                if isinstance(record.get(key), int):
                    pids.append(record[key])
        time.sleep(0.1)
        alive = [pid for pid in pids if _pid_alive(pid)]
        add_check(
            "signal-cancellation-cleans-helper-group",
            cancel_exited
            and proc.returncode == 128 + signal.SIGTERM
            and bool(pid_records)
            and not alive
            and cancel_elapsed <= 2.5,
            {
                "exit": proc.returncode,
                "elapsed_s": round(cancel_elapsed, 3),
                "process_tree_records": pid_records,
                "alive_after_cleanup": alive,
            },
        )

        # 10. Real local endpoint measurement connection trace: only AF_UNIX.
        trace_local_ok = True
        trace_local_details: dict = {}
        if not real_docker:
            trace_local_details = {"skipped": "real docker binary not found"}
        else:
            trace_local = os.path.join(tmp, "real-local.strace")
            env_local = _probe_env(original_env)
            env_local["PATH"] = original_env.get("PATH", "")
            res_local = _run_probe(
                [
                    "measure",
                    "--json",
                    "--host-iterations",
                    "1",
                    "--context-iterations",
                    "1",
                    "--iterations",
                    "1",
                    "--stats-iterations",
                    "0",
                    "--inspect-iterations", "0",
                ],
                env_local,
                timeout=15.0,
                strace_file=trace_local,
            )
            trace_local_ok, trace_local_detail = _network_trace_ok(trace_local)
            unix_connect = False
            if os.path.exists(trace_local):
                with open(trace_local, "r", encoding="utf-8", errors="replace") as handle:
                    unix_connect = "AF_UNIX" in handle.read()
            trace_local_details = {
                "exit": res_local.returncode,
                "network_trace": trace_local_detail,
                "af_unix_seen": unix_connect,
            }
            if "strace unavailable" not in trace_local_detail:
                trace_local_ok = trace_local_ok and unix_connect
        add_check("local-measure-connection-trace-unix-only", trace_local_ok, trace_local_details)

    all_ok = all(check["ok"] for check in checks)
    return {
        "probe": "verify",
        "probe_version": PROBE_VERSION,
        "ok": all_ok,
        "checks": checks,
    }, 0 if all_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local-only Docker CLI sampling probe for bloodstat v0.1.0-04.",
        epilog=(
            "Only read-only local Docker CLI metadata/ps/stats/inspect calls are "
            "performed. Remote endpoints are rejected before contact."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    measure = sub.add_parser("measure", help="measure local Docker CLI overhead")
    measure.add_argument("--json", action="store_true", help="emit JSON evidence")
    measure.add_argument(
        "--docker-off",
        action="store_true",
        help="measure host-only Docker-off baseline without invoking Docker",
    )
    measure.add_argument("--iterations", type=int, default=20, help="inventory samples")
    measure.add_argument(
        "--stats-iterations", type=int, default=10, help="stats samples"
    )
    measure.add_argument(
        "--inspect-iterations", type=int, default=20, help="inspect samples"
    )
    measure.add_argument(
        "--context-iterations", type=int, default=10, help="context metadata samples"
    )
    measure.add_argument(
        "--host-iterations", type=int, default=30, help="host /proc baseline samples"
    )

    verify = sub.add_parser("verify", help="run synthetic stub and safety checks")
    verify.add_argument("--json", action="store_true", help="emit JSON verification")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "measure":
        for name in (
            "iterations",
            "stats_iterations",
            "inspect_iterations",
            "context_iterations",
            "host_iterations",
        ):
            if getattr(args, name) < 0:
                print(f"error: --{name.replace('_', '-')} must be >= 0", file=sys.stderr)
                return 2

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _signal_handler)

    try:
        if args.command == "measure":
            report, exit_code = build_measure_report(dict(os.environ), args)
            if exit_code != 0:
                policy = report.get("policy", {})
                print(
                    f"docker endpoint rejected: {policy.get('reason', 'rejected')}",
                    file=sys.stderr,
                )
                return exit_code
            if args.json:
                print(json.dumps(report, sort_keys=True))
            else:
                print_measure_human(
                    report, label="docker-off" if args.docker_off else "docker-on"
                )
            return 0
        if args.command == "verify":
            report, exit_code = run_verify()
            if args.json:
                print(json.dumps(report, sort_keys=True))
            else:
                print("bloodstat docker probe verify")
                for check in report["checks"]:
                    status = "PASS" if check["ok"] else "FAIL"
                    print(f"  {status} {check['name']}: {check['details']}")
                print("overall:", "PASS" if report["ok"] else "FAIL")
            return exit_code
    except ProbeCancelled as exc:
        return 128 + exc.signum
    return 2


if __name__ == "__main__":
    sys.exit(main())
