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
import collections
import contextlib
import dataclasses
import hashlib
import json
import math
import os
import platform
import re
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional, Sequence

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
# Release-eligible 24h soak evidence must use a sane sampling interval. The
# protocol default is 5s; allow 1..60s so a run cannot game sample count with
# an absurdly short or long interval.
SOAK_RELEASE_MIN_INTERVAL_S = 1.0
SOAK_RELEASE_MAX_INTERVAL_S = 60.0
SOAK_SAMPLE_GAP_TOLERANCE_S = 0.25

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
        "app_writable_regular_fds": fd_info["writable_regular"] if fd_info is not None else None,
        "tree_fds": tree_fds if fd_info is not None else None,
        "child_count": max(0, len(pids) - 1),
        "child_comms": sorted(child_comms),
        "root_state": root["state"],
    }


# ---------------------------------------------------------------------------
# Docker activity observation (bounded local Unix relay + offline evaluation)
# ---------------------------------------------------------------------------

FIXTURE_RUNNING_ID = "a" * 64
FIXTURE_STOPPED_ID = "b" * 64
MAX_OBSERVED_REQUEST_BYTES = 65_536
MAX_OBSERVED_RESPONSE_BYTES = 1_048_576
MAX_OBSERVED_EVENTS = 8192
MAX_RETAINED_EVIDENCE_PHASES = 16
MAX_RETAINED_EVIDENCE_REPRESENTATIVES = 8
MAX_DIGEST_CACHE_ENTRIES = 1024
MAX_OBSERVER_WORKERS = 16
TRUSTED_DEFAULT_DOCKER_SOCKET = Path("/var/run/docker.sock")


@dataclasses.dataclass
class FixtureProfile:
    """Synthetic test fixture served by a test-only observing Unix relay."""

    inventory_empty: bool = False
    include_running: bool = True
    include_stopped: bool = True
    marker: str = ""

    def inventory_rows(self) -> list[dict[str, Any]]:
        if self.inventory_empty:
            return []
        rows: list[dict[str, Any]] = []
        if self.include_running:
            rows.append({
                "Id": FIXTURE_RUNNING_ID,
                "name": "fixture-alpha",
                "state": "running",
            })
        if self.include_stopped:
            rows.append({
                "Id": FIXTURE_STOPPED_ID,
                "name": "fixture-beta",
                "state": "exited",
            })
        return rows

    def tokens(self) -> tuple[str, ...]:
        return tuple(row["name"] for row in self.inventory_rows())


def _proc_ancestor_chain(pid: int, max_depth: int = 64) -> list[list[int]]:
    """Capture pid/starttime ancestors of a peer while it is still alive."""
    if pid <= 0:
        return []
    chain: list[list[int]] = []
    seen: set[int] = set()
    current = pid
    for _ in range(max_depth):
        if current <= 0 or current in seen:
            break
        seen.add(current)
        info = read_proc_info(current)
        if info is None:
            break
        chain.append([int(info["pid"]), int(info["starttime_ticks"])])
        parent = int(info["ppid"])
        if parent <= 0 or parent == current:
            break
        current = parent
    return chain


def _peer_attribution(
    chain: list[list[int]],
    root_pid: Optional[int],
    root_starttime_ticks: Optional[int] = None,
) -> str:
    if not chain or root_pid is None or root_pid <= 0:
        return "unattributed"
    first_pid = chain[0][0]
    for index, item in enumerate(chain):
        if item[0] != root_pid:
            continue
        if root_starttime_ticks is not None and int(item[1]) != int(root_starttime_ticks):
            continue
        return "same_measured_process" if index == 0 and first_pid == root_pid else "measured_descendant"
    return "other"


def _classify_docker_target(target: str) -> tuple[str, Optional[str], bool, bool]:
    """Return (kind, container_id, strict_target, well_formed) without echoing target."""
    if not target.startswith("/") or len(target) > 4096:
        return "malformed", None, False, False
    if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in target):
        return "malformed", None, False, False
    path = target
    versioned = re.fullmatch(r"/v\d+\.\d+(/.*)", target)
    if versioned:
        path = versioned.group(1)
    if path == "/version":
        return "version", None, True, True
    if path == "/_ping":
        # Not part of the fixed native collector target allowlist.
        return "ping", None, False, True
    if path == "/containers/json?all=1":
        return "inventory", None, True, True
    inspect = re.fullmatch(r"/containers/([0-9a-fA-F]{64})/json", path)
    if inspect:
        return "inspect", inspect.group(1), True, True
    stats = re.fullmatch(
        r"/containers/([0-9a-fA-F]{64})/stats\?stream=false&one-shot=true", path
    )
    if stats:
        return "stats", stats.group(1), True, True
    return "unknown", None, False, True


def _decode_chunked_body(body: bytes, limit: int) -> Optional[bytes]:
    out = bytearray()
    pos = 0
    total = len(body)
    while True:
        newline = body.find(b"\r\n", pos)
        if newline <= pos or newline + 2 > total:
            return None
        line = body[pos:newline]
        semi = line.find(b";")
        if semi >= 0:
            line = line[:semi]
        try:
            size = int(line.decode("ascii"), 16)
        except (ValueError, UnicodeDecodeError):
            return None
        pos = newline + 2
        if size == 0:
            return bytes(out)
        if size < 0 or size > limit or len(out) + size > limit or pos + size + 2 > total:
            return None
        out.extend(body[pos:pos + size])
        pos += size
        if body[pos:pos + 2] != b"\r\n":
            return None
        pos += 2


def _parse_proxy_response(
    raw: bytes,
    kind: str,
    requested_id: Optional[str],
) -> dict[str, Any]:
    """Parse sanitized metadata only; raw response bytes are never retained."""
    info: dict[str, Any] = {
        "status": None,
        "response_valid": False,
        "inventory_count": None,
        "running_count": None,
        "body_digest": None,
    }
    head, sep, body = raw.partition(b"\r\n\r\n")
    if not sep:
        return info
    lines = head.split(b"\r\n")
    if not lines:
        return info
    first = lines[0].split(b" ", 2)
    if len(first) < 2 or not first[0].startswith(b"HTTP/1."):
        return info
    try:
        status = int(first[1])
    except ValueError:
        return info
    info["status"] = status
    if status != 200:
        return info
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if b":" not in line:
            continue
        key, value = line.split(b":", 1)
        headers[key.strip().lower().decode("latin-1", "replace")] = value.strip().lower().decode(
            "latin-1", "replace"
        )
    if "chunked" in headers.get("transfer-encoding", ""):
        decoded = _decode_chunked_body(body, MAX_OBSERVED_RESPONSE_BYTES)
        if decoded is None:
            return info
        body = decoded
    elif len(body) > MAX_OBSERVED_RESPONSE_BYTES:
        return info
    info["body_digest"] = hashlib.sha256(body).digest()
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return info
    if kind == "version":
        info["response_valid"] = isinstance(parsed, dict)
    elif kind == "inventory":
        if not isinstance(parsed, list):
            return info
        info["response_valid"] = True
        info["inventory_count"] = len(parsed)
        running = 0
        for item in parsed:
            if isinstance(item, dict) and str(item.get("State", "")).lower() == "running":
                running += 1
        info["running_count"] = running
    elif kind == "stats":
        info["response_valid"] = isinstance(parsed, dict) and (
            "cpu_stats" in parsed or "memory_stats" in parsed
        )
    elif kind == "inspect":
        if not isinstance(parsed, dict):
            return info
        ident = parsed.get("Id")
        info["response_valid"] = (
            isinstance(ident, str) and requested_id is not None and ident.lower() == requested_id.lower()
        )
    else:
        info["response_valid"] = True
    return info


class ObservedActivityEvents(list):
    """Sanitized event list plus metadata for evidence evicted from the deque."""

    def __init__(
        self,
        items: Sequence[dict[str, Any]] = (),
        *,
        retained_events: Sequence[dict[str, Any]] = (),
        evidence_drops: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(items)
        self.retained_events = [dict(event) for event in retained_events]
        self.evidence_drops = dict(evidence_drops or {})


class ObservingUnixRelay:
    """Bounded local Unix socket observer for Docker activity evidence.

    Modes:
      fixture: serve deterministic synthetic responses (test-only); reject
               every target outside the fixed native collector allowlist.
      proxy:   transparently forward GET requests to one explicit local Unix
               upstream while recording sanitized metadata; never store bodies,
               endpoints, headers or container identities.
      trap:    never contact any daemon; record all traffic and reject it.
    """

    def __init__(
        self,
        socket_path: Path | str,
        *,
        mode: str = "fixture",
        fixture: Optional[FixtureProfile] = None,
        upstream_path: Optional[Path | str] = None,
        max_request_bytes: int = MAX_OBSERVED_REQUEST_BYTES,
        max_response_bytes: int = MAX_OBSERVED_RESPONSE_BYTES,
        max_events: Optional[int] = None,
        max_digest_entries: int = MAX_DIGEST_CACHE_ENTRIES,
        max_workers: int = MAX_OBSERVER_WORKERS,
    ) -> None:
        if max_events is None:
            max_events = MAX_OBSERVED_EVENTS
        if mode not in ("fixture", "proxy", "trap"):
            raise ValueError(f"unknown observer mode: {mode}")
        if mode == "proxy" and upstream_path is None:
            raise ValueError("proxy mode requires upstream_path")
        if max_events <= 0 or max_digest_entries <= 0 or max_workers <= 0:
            raise ValueError("observer bounds must be positive")
        self.kind = mode
        self.socket_path = Path(socket_path)
        if len(os.fsencode(str(self.socket_path))) > 107:
            raise ValueError("observer socket path exceeds Linux sun_path limit")
        self.fixture = fixture or FixtureProfile()
        self.upstream_path = Path(upstream_path) if upstream_path is not None else None
        self.max_request_bytes = max_request_bytes
        self.max_response_bytes = max_response_bytes
        self.max_events = max_events
        self.max_digest_entries = max_digest_entries
        self.max_workers = max_workers
        self.dropped_events = 0
        self.dropped_flag_events = 0
        self._server: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._workers: list[threading.Thread] = []
        self._lock = threading.RLock()
        self._events: collections.deque[dict[str, Any]] = collections.deque()
        self._flag_event_count = 0
        self._retained_negatives: "collections.OrderedDict[str, dict[str, dict[str, Any]]]" = (
            collections.OrderedDict()
        )
        self._event_seq = 0
        self._stop = threading.Event()
        self._phase = "idle"
        self._phase_started = time.monotonic()
        self._digest_cache: collections.OrderedDict[str, bytes] = collections.OrderedDict()
        self._fixture_state: dict[str, Any] = {
            "kind_seq": collections.OrderedDict(),
            "stats_prev": collections.OrderedDict(),
            "last_digests": self._digest_cache,
        }

    def start(self) -> None:
        if self._server is not None:
            return
        try:
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
        except OSError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.socket_path))
        server.listen(16)
        server.settimeout(0.05)
        self._server = server
        self._stop.clear()
        thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread = thread
        thread.start()

    def close(self) -> None:
        self._stop.set()
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=0.6)
            self._thread = None
        with self._lock:
            workers = list(self._workers)
            self._workers = []
        deadline = time.monotonic() + 0.4
        for worker in workers:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                break
            worker.join(timeout=remaining)
        try:
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
        except OSError:
            pass

    def begin_phase(self, name: str) -> None:
        with self._lock:
            self._phase = name
            self._phase_started = time.monotonic()

    def export_events(
        self,
        *,
        root_pid: Optional[int] = None,
        root_starttime_ticks: Optional[int] = None,
    ) -> ObservedActivityEvents:
        with self._lock:
            raw = [dict(item) for item in self._events]
            retained_raw = []
            retained_by_phase: dict[str, dict[str, int]] = {}
            for phase, categories in self._retained_negatives.items():
                phase_counts: dict[str, int] = {}
                for category, entry in categories.items():
                    phase_counts[category] = int(entry["count"])
                    for representative in entry["representatives"]:
                        snapshot = dict(representative["event"])
                        retained_raw.append((
                            category,
                            int(entry["count"]),
                            int(representative["count"]),
                            snapshot,
                        ))
                retained_by_phase[phase] = phase_counts
            dropped_events = int(self.dropped_events)
            dropped_flag_events = int(self.dropped_flag_events)
        exported: list[dict[str, Any]] = []
        for event in raw:
            chain = event.pop("_peer_chain", [])
            event.pop("_peer_pid", None)
            event["peer_attribution"] = _peer_attribution(
                chain, root_pid, root_starttime_ticks
            )
            exported.append(event)
        retained: list[dict[str, Any]] = []
        for category, group_count, representative_count, event in retained_raw:
            chain = event.pop("_peer_chain", [])
            event.pop("_peer_pid", None)
            event["peer_attribution"] = _peer_attribution(
                chain, root_pid, root_starttime_ticks
            )
            event["retained_evidence"] = True
            event["retained_category"] = category
            event["retained_count"] = representative_count
            event["retained_phase_count"] = group_count
            retained.append(event)
        evidence_drops = {
            "dropped_events": dropped_events,
            "dropped_flag_events": dropped_flag_events,
            "retained_negative_events": dropped_flag_events,
            "retained_evidence_entries": len(retained),
            "retained_by_phase": retained_by_phase,
        }
        return ObservedActivityEvents(
            exported,
            retained_events=retained,
            evidence_drops=evidence_drops,
        )

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            server = self._server
            if server is None:
                break
            try:
                conn, _addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                phase = self._phase
                phase_started = self._phase_started
                self._workers = [w for w in self._workers if w.is_alive()]
                active_workers = len(self._workers)
            if active_workers >= self.max_workers:
                # Fail closed under connection pressure without spawning
                # unbounded worker threads.
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            worker = threading.Thread(
                target=self._handle_connection,
                args=(conn, phase, phase_started),
                daemon=True,
            )
            with self._lock:
                self._workers.append(worker)
            worker.start()

    @staticmethod
    def _is_flag_event(event: dict[str, Any]) -> bool:
        return bool(
            event.get("rejected")
            or event.get("off_target")
            or event.get("type") in ("connect_only", "malformed")
            or event.get("kind") in ("connect_only", "malformed")
            or (event.get("type") == "request" and not event.get("accepted", False))
        )

    @staticmethod
    def _flag_category(event: dict[str, Any]) -> str:
        if event.get("type") == "connect_only" or event.get("kind") == "connect_only":
            return "connect_only"
        if event.get("type") == "malformed" or event.get("kind") == "malformed":
            return "malformed"
        if event.get("off_target"):
            return "off_target"
        if event.get("rejected"):
            return "rejected"
        if not event.get("method_get", True) or not event.get("strict_target", True):
            return "invalid_request"
        if event.get("type") == "request" and not event.get("accepted", False):
            return "unaccepted_request"
        return "other_flag"

    def _remember_evicted_flag(self, event: dict[str, Any]) -> None:
        category = self._flag_category(event)
        phase = str(event.get("phase", "idle"))
        phases = self._retained_negatives
        if phase in phases:
            phases.move_to_end(phase)
        else:
            while len(phases) >= MAX_RETAINED_EVIDENCE_PHASES:
                phases.popitem(last=False)
            phases[phase] = {}
        entries = phases[phase]
        entry = entries.get(category)
        if entry is None:
            entry = {"count": 0, "representatives": []}
            entries[category] = entry
        entry["count"] += 1
        chain = event.get("_peer_chain", [])
        chain_key = tuple(
            (int(pair[0]), int(pair[1]))
            for pair in chain
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
        )
        for representative in entry["representatives"]:
            if representative["chain"] == chain_key:
                representative["count"] += 1
                return
        if len(entry["representatives"]) >= MAX_RETAINED_EVIDENCE_REPRESENTATIVES:
            return
        snapshot = dict(event)
        snapshot["_peer_chain"] = [
            [int(pair[0]), int(pair[1])]
            for pair in chain
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
        ]
        snapshot.pop("_peer_pid", None)
        entry["representatives"].append({
            "chain": chain_key,
            "event": snapshot,
            "count": 1,
        })

    def _record(self, event: dict[str, Any]) -> None:
        with self._lock:
            event["index"] = self._event_seq
            self._event_seq += 1
            is_flag = self._is_flag_event(event)
            if len(self._events) >= self.max_events:
                self.dropped_events += 1
                evicted: Optional[dict[str, Any]] = None
                if self._flag_event_count <= 0:
                    if self._events:
                        self._events.popleft()
                elif self._flag_event_count >= len(self._events):
                    evicted = self._events.popleft()
                    self._flag_event_count -= 1
                else:
                    for index, existing in enumerate(self._events):
                        if not self._is_flag_event(existing):
                            del self._events[index]
                            break
                    else:
                        evicted = self._events.popleft()
                        self._flag_event_count -= 1
                if evicted is not None and self._is_flag_event(evicted):
                    self.dropped_flag_events += 1
                    self._remember_evicted_flag(evicted)
            self._events.append(event)
            if is_flag:
                self._flag_event_count += 1

    @staticmethod
    def _id_cache_key(kind: str, requested_id: Optional[str]) -> str:
        if requested_id is None:
            return kind
        digest = hashlib.sha256(requested_id.encode("ascii", "ignore")).hexdigest()
        return kind + ":" + digest

    @staticmethod
    def _bounded_put(
        mapping: "collections.OrderedDict[str, Any]",
        key: str,
        value: Any,
        limit: int,
    ) -> None:
        mapping[key] = value
        mapping.move_to_end(key)
        while len(mapping) > limit:
            mapping.popitem(last=False)

    def _remember_digest(
        self, kind: str, requested_id: Optional[str], digest: bytes
    ) -> bool:
        key = self._id_cache_key(kind, requested_id)
        with self._lock:
            previous = self._digest_cache.get(key)
            self._digest_cache[key] = digest
            self._digest_cache.move_to_end(key)
            while len(self._digest_cache) > self.max_digest_entries:
                self._digest_cache.popitem(last=False)
        return previous is not None and previous != digest

    def _base_event(
        self,
        *,
        phase: str,
        phase_started: float,
        accepted_at: float,
        peer_chain: list[list[int]],
        peer_pid: int,
    ) -> dict[str, Any]:
        return {
            "phase": phase,
            "elapsed_s": round(max(0.0, accepted_at - phase_started), 4),
            "type": "request",
            "kind": "unknown",
            "method_get": False,
            "method_head": False,
            "strict_target": False,
            "allowed": False,
            "forwarded": False,
            "rejected": False,
            "off_target": False,
            "status": None,
            "response_valid": False,
            "accepted": False,
            "response_changed": False,
            "inventory_count": None,
            "running_count": None,
            "upstream_error": None,
            "_peer_chain": peer_chain,
            "_peer_pid": peer_pid,
        }

    def _handle_connection(
        self, conn: socket.socket, phase: str, phase_started: float
    ) -> None:
        accepted_at = time.monotonic()
        peer_pid = 0
        try:
            cred_size = struct.calcsize("3i")
            creds = conn.getsockopt(
                socket.SOL_SOCKET,
                getattr(socket, "SO_PEERCRED", 17),
                cred_size,
            )
            peer_pid = int(struct.unpack("3i", creds)[0])
        except OSError:
            peer_pid = 0
        peer_chain = _proc_ancestor_chain(peer_pid)
        base = self._base_event(
            phase=phase,
            phase_started=phase_started,
            accepted_at=accepted_at,
            peer_chain=peer_chain,
            peer_pid=peer_pid,
        )
        try:
            conn.settimeout(0.25)
            data = bytearray()
            while b"\r\n\r\n" not in data and len(data) <= self.max_request_bytes:
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    break
                except OSError:
                    break
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > self.max_request_bytes:
                    break
            if not data:
                event = dict(base)
                event["type"] = "connect_only"
                event["kind"] = "connect_only"
                event["rejected"] = False
                self._record(event)
                return
            raw = bytes(data)
            if b"\r\n\r\n" not in raw:
                event = dict(base)
                event["type"] = "malformed"
                event["kind"] = "malformed"
                event["rejected"] = True
                event["off_target"] = True
                event["allowed"] = False
                event["status"] = 400
                self._record(event)
                self._send_response(conn, 400, b"")
                return
            header, _, _rest = raw.partition(b"\r\n\r\n")
            text = header.decode("latin-1", "replace")
            lines = text.split("\r\n")
            request_line = lines[0] if lines else ""
            parts = request_line.split(" ")
            well_formed = (
                len(parts) == 3
                and parts[0].isalpha()
                and parts[2] in ("HTTP/1.0", "HTTP/1.1")
            )
            if not well_formed:
                event = dict(base)
                event["type"] = "malformed"
                event["kind"] = "malformed"
                event["rejected"] = True
                event["off_target"] = True
                event["status"] = 400
                self._record(event)
                self._send_response(conn, 400, b"")
                return
            method, target, _version = parts
            kind, requested_id, strict_target, target_well_formed = _classify_docker_target(target)
            method_get = method == "GET"
            base["kind"] = kind
            base["method_get"] = method_get
            base["method_head"] = method == "HEAD"
            base["strict_target"] = strict_target

            if not target_well_formed:
                event = dict(base)
                event["type"] = "malformed"
                event["kind"] = "malformed"
                event["rejected"] = True
                event["off_target"] = True
                event["status"] = 400
                self._record(event)
                self._send_response(conn, 400, b"")
                return
            if not method_get:
                event = dict(base)
                event["kind"] = kind if kind != "malformed" else "unknown"
                event["rejected"] = True
                event["off_target"] = True
                event["status"] = 405
                self._record(event)
                self._send_response(conn, 405, b"")
                return

            if self.kind == "trap":
                event = dict(base)
                event["rejected"] = True
                event["off_target"] = True
                event["status"] = 403
                self._record(event)
                self._send_response(conn, 403, b"")
                return

            if self.kind == "fixture":
                self._handle_fixture(conn, base, kind, requested_id, strict_target)
                return

            self._handle_proxy(conn, target, base, kind, requested_id, strict_target)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _send_response(
        self,
        conn: socket.socket,
        status: int,
        body: bytes,
        content_type: str = "application/json",
    ) -> None:
        reasons = {
            200: "OK",
            400: "Bad Request",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            502: "Bad Gateway",
            504: "Gateway Timeout",
        }
        head = (
            f"HTTP/1.1 {status} {reasons.get(status, 'Error')}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        try:
            conn.sendall(head + body)
        except OSError:
            pass

    def _fixture_response(
        self, kind: str, requested_id: Optional[str]
    ) -> dict[str, Any]:
        state = self._fixture_state
        result: dict[str, Any] = {
            "status": 404,
            "body": b"",
            "response_valid": False,
            "inventory_count": None,
            "running_count": None,
            "response_changed": False,
        }
        if kind == "version":
            body = json.dumps(
                {"ApiVersion": "1.45", "MinAPIVersion": "1.24", "Version": "fixture-1"},
                separators=(",", ":"),
            ).encode()
            result.update(status=200, body=body, response_valid=True)
        elif kind == "inventory":
            seq = int(state["kind_seq"].get("inventory", 0)) + 1
            self._bounded_put(state["kind_seq"], "inventory", seq, self.max_digest_entries)
            rows = []
            for row in self.fixture.inventory_rows():
                if row["state"] == "running":
                    status_text = f"Up {1 + seq} seconds (healthy)"
                else:
                    status_text = f"Exited (0) {1 + seq} seconds ago"
                if self.fixture.marker:
                    status_text += f" {self.fixture.marker}"
                rows.append({
                    "Id": row["Id"],
                    "Names": ["/" + row["name"]],
                    "State": row["state"],
                    "Status": status_text,
                })
            body = json.dumps(rows, separators=(",", ":")).encode()
            running = sum(1 for row in rows if row["State"] == "running")
            result.update(
                status=200,
                body=body,
                response_valid=True,
                inventory_count=len(rows),
                running_count=running,
            )
        elif kind == "stats":
            row = next(
                (r for r in self.fixture.inventory_rows() if r["Id"] == requested_id),
                None,
            )
            if row is None or row["state"] != "running":
                result.update(status=404, body=b"")
            else:
                assert requested_id is not None
                id_key = self._id_cache_key("stats", requested_id)
                seq = int(state["kind_seq"].get(id_key, 0)) + 1
                self._bounded_put(state["kind_seq"], id_key, seq, self.max_digest_entries)
                prev = state["stats_prev"].get(id_key)
                if prev is None:
                    prev_total = 0
                    prev_system = 0
                    cur_total = 1_000_000
                    cur_system = 10_000_000
                else:
                    prev_total, prev_system = prev
                    cur_total = int(prev_total) + 150_000 + (seq % 5) * 50_000
                    cur_system = int(prev_system) + 1_000_000
                self._bounded_put(
                    state["stats_prev"],
                    id_key,
                    (cur_total, cur_system),
                    self.max_digest_entries,
                )
                memory_usage = 4_000_000 + seq * 65_536
                body = json.dumps({
                    "cpu_stats": {
                        "cpu_usage": {"total_usage": cur_total},
                        "system_cpu_usage": cur_system,
                        "online_cpus": 2,
                    },
                    "precpu_stats": {
                        "cpu_usage": {"total_usage": prev_total},
                        "system_cpu_usage": prev_system,
                        "online_cpus": 2,
                    },
                    "memory_stats": {
                        "usage": memory_usage,
                        "limit": 64_000_000,
                        "stats": {"inactive_file": 4096},
                    },
                }, separators=(",", ":")).encode()
                result.update(status=200, body=body, response_valid=True)
        elif kind == "inspect":
            row = next(
                (r for r in self.fixture.inventory_rows() if r["Id"] == requested_id),
                None,
            )
            if row is None or requested_id is None:
                result.update(status=404, body=b"")
            else:
                id_key = self._id_cache_key("inspect", requested_id)
                seq = int(state["kind_seq"].get(id_key, 0)) + 1
                self._bounded_put(state["kind_seq"], id_key, seq, self.max_digest_entries)
                state_obj: dict[str, Any] = {"Status": row["state"]}
                if row["state"] == "running":
                    state_obj["Health"] = {"Status": "healthy"}
                body = json.dumps({
                    "Id": requested_id,
                    "Name": "/" + row["name"],
                    "State": state_obj,
                    "RestartCount": max(0, seq - 1),
                }, separators=(",", ":")).encode()
                result.update(status=200, body=body, response_valid=True)
        if result["body"]:
            digest = hashlib.sha256(result["body"]).digest()
            result["response_changed"] = self._remember_digest(kind, requested_id, digest)
        return result

    def _handle_fixture(
        self,
        conn: socket.socket,
        base: dict[str, Any],
        kind: str,
        requested_id: Optional[str],
        strict_target: bool,
    ) -> None:
        event = dict(base)
        if not strict_target or kind not in ("version", "inventory", "stats", "inspect"):
            event["rejected"] = True
            event["off_target"] = True
            event["status"] = 404
            self._record(event)
            self._send_response(conn, 404, b"")
            return
        with self._lock:
            response = self._fixture_response(kind, requested_id)
        event["status"] = response["status"]
        event["response_valid"] = response["response_valid"]
        event["accepted"] = (
            strict_target and response["response_valid"] and response["status"] == 200
        )
        event["response_changed"] = response["response_changed"]
        event["inventory_count"] = response["inventory_count"]
        event["running_count"] = response["running_count"]
        if response["status"] == 404:
            event["rejected"] = True
        self._record(event)
        self._send_response(conn, int(response["status"]), response["body"])

    @staticmethod
    def _fixed_get_request(target: str) -> bytes:
        """Build the only outbound proxy request shape: fixed GET + headers."""
        return (
            f"GET {target} HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Accept: application/json\r\n"
            "Accept-Encoding: identity\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii")

    def _proxy_request(self, target: str, upstream_path: Path) -> tuple[Optional[bytes], Optional[str], int]:
        """Forward one rebuilt read-only GET; return (response, error code, status)."""
        payload = self._fixed_get_request(target)
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.settimeout(1.0)
        try:
            upstream.connect(str(upstream_path))
            upstream.settimeout(6.0)
            upstream.sendall(payload)
            chunks = bytearray()
            while True:
                try:
                    data = upstream.recv(65536)
                except socket.timeout:
                    return None, "upstream_timeout", 0
                except OSError:
                    return None, "upstream_io_error", 0
                if not data:
                    break
                chunks.extend(data)
                if len(chunks) > self.max_response_bytes:
                    return None, "response_limited", 0
            return bytes(chunks), None, 0
        except socket.timeout:
            return None, "upstream_timeout", 0
        except OSError:
            return None, "upstream_unavailable", 0
        finally:
            try:
                upstream.close()
            except OSError:
                pass

    def _handle_proxy(
        self,
        conn: socket.socket,
        target: str,
        base: dict[str, Any],
        kind: str,
        requested_id: Optional[str],
        strict_target: bool,
    ) -> None:
        event = dict(base)
        # Never forward unvalidated requests to a privileged daemon socket.
        # Native proxy accepts only exact GET targets from the fixed collector
        # allowlist; legacy CLI runs remain direct and never use this proxy.
        allowed_fixed = bool(
            event.get("method_get", False)
            and strict_target
            and kind in ("version", "inventory", "stats", "inspect")
        )
        if allowed_fixed:
            event["allowed"] = True
        if not allowed_fixed:
            event["kind"] = kind if kind != "malformed" else "unknown"
            event["rejected"] = True
            event["off_target"] = True
            event["status"] = 404
            self._record(event)
            self._send_response(conn, 404, b"")
            return
        assert self.upstream_path is not None
        response, error, _ = self._proxy_request(target, self.upstream_path)
        event["forwarded"] = response is not None
        if response is None:
            event["upstream_error"] = error or "upstream_error"
            event["status"] = 502
            event["rejected"] = False
            event["off_target"] = not strict_target
            self._record(event)
            self._send_response(conn, 502, b"")
            return
        meta = _parse_proxy_response(response, kind, requested_id)
        event["status"] = meta["status"]
        event["inventory_count"] = meta["inventory_count"]
        event["running_count"] = meta["running_count"]
        event["response_valid"] = bool(meta["response_valid"])
        event["accepted"] = bool(strict_target and meta["response_valid"] and meta["status"] == 200)
        event["off_target"] = not strict_target
        event["rejected"] = False
        event["forwarded"] = True
        digest = meta.get("body_digest")
        if digest is not None:
            event["response_changed"] = self._remember_digest(kind, requested_id, digest)
        self._record(event)
        try:
            conn.sendall(response)
        except OSError:
            pass


def _empty_evidence_drops() -> dict[str, Any]:
    return {
        "dropped_events": 0,
        "dropped_flag_events": 0,
        "retained_negative_events": 0,
        "retained_evidence_entries": 0,
        "retained_by_phase": {},
    }


def evaluate_docker_activity(
    mode: str,
    *,
    probe: dict[str, Any],
    events: list[dict[str, Any]],
    observed_docker_child: bool = False,
    observed_helpers: Optional[list[str]] = None,
    root_pid: Optional[int] = None,
    observer_kind: str = "none",
    screen_evidence: Optional[dict[str, Any]] = None,
    fixture_tokens: Sequence[str] = (),
    session_phase: str = "idle",
    retained_events: Optional[Sequence[dict[str, Any]]] = None,
    evidence_drops: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Evaluate positive interactive-session proof without trusting child absence."""
    if retained_events is None:
        retained_events = list(getattr(events, "retained_events", ()) or ())
    else:
        retained_events = list(retained_events)
    if evidence_drops is None:
        evidence_drops = getattr(events, "evidence_drops", None)
    drops_info: dict[str, Any] = {
        "dropped_events": 0,
        "dropped_flag_events": 0,
        "retained_negative_events": 0,
        "retained_evidence_entries": len(retained_events),
        "retained_by_phase": {},
    }
    if isinstance(evidence_drops, dict):
        for key in (
            "dropped_events",
            "dropped_flag_events",
            "retained_negative_events",
        ):
            try:
                drops_info[key] = max(0, int(evidence_drops.get(key, 0) or 0))
            except (TypeError, ValueError):
                drops_info[key] = 0
        if isinstance(evidence_drops.get("retained_by_phase"), dict):
            drops_info["retained_by_phase"] = {
                str(phase): {
                    str(category): max(0, int(count or 0))
                    for category, count in sorted(counts.items())
                }
                for phase, counts in evidence_drops["retained_by_phase"].items()
                if isinstance(counts, dict)
            }
    combined_events = [dict(event) for event in events] + [
        dict(event) for event in retained_events
    ]
    probe_status = probe.get("source_status")
    probe_ok = (
        probe_status == "ok"
        and probe.get("returncode") == 0
        and not probe.get("timed_out")
    )
    probe_container_count = probe.get("container_count")
    probe_running = probe.get("running_container_count")
    if probe_running is None:
        probe_running = probe_container_count if probe_container_count is not None else 0
    helpers = list(observed_helpers or [])
    probe_summary = {
        "source_status": probe_status,
        "returncode": probe.get("returncode"),
        "timed_out": bool(probe.get("timed_out")),
        "container_count": probe_container_count,
        "running_container_count": probe_running,
        "workload_nonempty": bool(probe_ok and int(probe_running or 0) > 0),
        "standalone_probe_only": True,
    }

    reasons: list[str] = []
    dropped_flag_evidence = drops_info["dropped_flag_events"] > 0
    if mode == "off":
        traffic = bool(combined_events)
        off_probe_disabled = bool(
            probe_status == "disabled"
            and probe.get("returncode") == 0
            and not probe.get("timed_out")
        )
        off_info = {
            "socket_traffic_observed": traffic,
            "traffic_event_count": len(combined_events),
            "retained_evidence_entries": len(retained_events),
            "helper_child_observed": bool(observed_docker_child),
            "helper_child_absent": not observed_docker_child,
            "probe_disabled": off_probe_disabled,
        }
        if dropped_flag_evidence:
            reasons.append("dropped_flag_evidence")
        if traffic:
            reasons.append("off_mode_docker_socket_traffic")
        if observed_docker_child:
            reasons.append("off_mode_docker_helper_child")
        if not off_probe_disabled:
            reasons.append("off_mode_probe_not_disabled")
        complete = bool(
            not traffic
            and not observed_docker_child
            and off_probe_disabled
            and not dropped_flag_evidence
        )
        return {
            "schema_version": 1,
            "mode": mode,
            "observer_kind": observer_kind,
            "complete": complete,
            "accepted": complete,
            "transport": "off" if complete else "off_traffic",
            "reasons": reasons,
            "probe": probe_summary,
            "off_mode": off_info,
            "legacy_cli": {
                "child_observed": bool(observed_docker_child),
                "observed_helpers": helpers,
            },
            "interactive": {
                "session": "idle_interactive",
                "events": [],
                "accepted_requests": 0,
                "accepted_by_kind": {"inventory": 0, "stats": 0, "inspect": 0, "version": 0},
                "same_measured_process_requests": 0,
                "measured_descendant_requests": 0,
                "connect_only_events": 0,
                "rejected_requests": 0,
                "off_target_requests": 0,
                "inventory_observations": 0,
                "stats_observations": 0,
                "inspect_observations": 0,
                "inventory_advancing": False,
                "stats_advancing": False,
                "inspect_advancing": False,
                "workload_nonempty": False,
                "empty_inventory": False,
            },
            "evidence_drops": drops_info,
            "dropped_events": drops_info["dropped_events"],
            "dropped_flag_events": drops_info["dropped_flag_events"],
        }

    idle_events = [
        dict(event)
        for event in combined_events
        if event.get("phase", session_phase) == session_phase
    ]
    same_events = [
        event for event in idle_events
        if event.get("peer_attribution") == "same_measured_process"
    ]
    desc_events = [
        event for event in idle_events
        if event.get("peer_attribution") == "measured_descendant"
    ]

    def usable_accepted(event: dict[str, Any]) -> bool:
        return bool(
            event.get("accepted")
            and event.get("response_valid", True)
            and not event.get("rejected")
            and not event.get("off_target")
            and event.get("method_get", True)
            and event.get("strict_target", True)
        )

    def accepted_kind(kind: str) -> list[dict[str, Any]]:
        values = [
            event for event in same_events
            if event.get("kind") == kind and usable_accepted(event)
        ]
        values.sort(key=lambda event: float(event.get("elapsed_s", 0.0)))
        return values

    inventory_events = accepted_kind("inventory")
    stats_events = accepted_kind("stats")
    inspect_events = accepted_kind("inspect")
    version_events = accepted_kind("version")
    same_accepted = [
        event for event in same_events if usable_accepted(event)
    ]

    def advancing(values: list[dict[str, Any]]) -> bool:
        if len(values) < 2:
            return False
        times = [float(event.get("elapsed_s", 0.0)) for event in values]
        return max(times) > min(times)

    inventory_advancing = advancing(inventory_events)
    stats_advancing = advancing(stats_events)
    inspect_advancing = advancing(inspect_events)
    interactive_workload = any(
        int(event.get("running_count") or 0) > 0 for event in inventory_events
    )
    inventory_seen = bool(inventory_events)
    empty_inventory = inventory_seen and not interactive_workload

    same_bad = [
        event for event in same_events
        if event.get("rejected")
        or event.get("off_target")
        or not event.get("method_get", True)
        or not event.get("strict_target", True)
    ]
    connect_only_events = [
        event for event in same_events
        if event.get("type") == "connect_only" or event.get("kind") == "connect_only"
    ]
    rejected_requests = [
        event for event in idle_events if event.get("rejected")
    ]
    off_target_requests = [
        event for event in idle_events
        if event.get("off_target")
        or (event.get("peer_attribution") == "same_measured_process" and not event.get("strict_target", True))
    ]

    screen_info: Optional[dict[str, Any]] = None
    screen_ok = True
    if screen_evidence is not None:
        screen_info = {
            "snapshots": int(screen_evidence.get("snapshots", 0)),
            "distinct_text_states": int(screen_evidence.get("distinct_text_states", 0)),
            "fixture_token_seen": bool(screen_evidence.get("fixture_token_seen", False)),
        }
        if fixture_tokens and not screen_info["fixture_token_seen"]:
            screen_ok = False
            reasons.append("fixture_screen_token_missing")
        if screen_info["snapshots"] >= 2 and screen_info["distinct_text_states"] < 2:
            screen_ok = False
            reasons.append("frozen_interactive_screen")

    native_ok = bool(
        same_accepted
        and inventory_advancing
        and stats_advancing
        and inspect_advancing
        and interactive_workload
        and not same_bad
        and screen_ok
    )
    desc_accepted = [
        event for event in desc_events if usable_accepted(event)
    ]
    desc_workload = any(
        event.get("kind") == "inventory" and int(event.get("running_count") or 0) > 0
        for event in desc_accepted
    )
    legacy_interactive = bool(desc_accepted and desc_workload)
    legacy_workload = probe_ok and int(probe_running or 0) > 0
    legacy_ok = bool(
        (observed_docker_child or legacy_interactive)
        and legacy_workload
        and screen_ok
    )

    if native_ok and legacy_ok:
        transport = "mixed"
    elif native_ok:
        transport = "native_socket"
    elif legacy_ok:
        transport = "legacy_cli"
    elif same_events:
        transport = "native_socket"
    elif observed_docker_child or desc_events:
        transport = "legacy_cli"
    else:
        transport = "none"

    if not probe_ok:
        reasons.append("docker_probe_unavailable")
    if same_bad:
        reasons.append("native_off_target_or_rejected_requests")
    if connect_only_events and not same_accepted:
        reasons.append("connect_only_activity_no_valid_requests")
    if not same_events and not observed_docker_child and not legacy_interactive:
        if connect_only_events:
            pass
        elif any(event.get("peer_attribution") == "other" for event in idle_events):
            reasons.append("interactive_traffic_not_from_measured_process")
            reasons.append("missing_interactive_docker_activity")
        else:
            reasons.append("missing_interactive_docker_activity")
    elif same_events:
        if not inventory_seen:
            reasons.append("native_inventory_observations_missing")
        elif not inventory_advancing:
            reasons.append("native_inventory_observations_not_advancing")
        if not stats_events:
            reasons.append("native_stats_observations_missing")
        elif not stats_advancing:
            reasons.append("native_stats_observations_not_advancing")
        if not inspect_events:
            reasons.append("native_inspect_observations_missing")
        elif not inspect_advancing:
            reasons.append("native_inspect_observations_not_advancing")
        if empty_inventory:
            reasons.append("workload_empty_or_no_running_containers")
        if same_events and not same_accepted and not same_bad and not connect_only_events:
            reasons.append("interactive_requests_without_valid_responses")
    elif observed_docker_child:
        if not probe_ok:
            reasons.append("legacy_cli_probe_unavailable")
        elif not legacy_workload:
            reasons.append("legacy_cli_probe_empty_workload")
    if not legacy_ok and not native_ok and observed_docker_child and legacy_workload and not screen_ok:
        # screen reason already recorded
        pass
    if empty_inventory and "workload_empty_or_no_running_containers" not in reasons:
        reasons.append("workload_empty_or_no_running_containers")
    if dropped_flag_evidence:
        reasons.append("dropped_flag_evidence")
    # Preserve policy/screen failures for every transport; legacy acceptance
    # must never exempt itself from same-process off-target/rejected requests.
    # Any evicted flag is a fail-closed condition regardless of which
    # representative peer chains survived in bounded retained storage.
    blocking = {
        "docker_probe_unavailable",
        "native_off_target_or_rejected_requests",
        "frozen_interactive_screen",
        "fixture_screen_token_missing",
        "dropped_flag_evidence",
    }
    if legacy_ok and not native_ok:
        reasons = [item for item in reasons if item in blocking]
    if native_ok or legacy_ok:
        # Other completeness reasons are noise once a transport is accepted.
        reasons = [item for item in reasons if item in blocking]
    complete = bool(
        probe_ok
        and (native_ok or legacy_ok)
        and screen_ok
        and not same_bad
        and not dropped_flag_evidence
    )

    accepted_by_kind = {
        "inventory": len(inventory_events),
        "stats": len(stats_events),
        "inspect": len(inspect_events),
        "version": len(version_events),
    }
    interactive_summary = {
        "session": "idle_interactive",
        "session_pid": root_pid,
        "events": idle_events,
        "accepted_requests": len(same_accepted),
        "accepted_by_kind": accepted_by_kind,
        "same_measured_process_requests": sum(
            1 for event in same_events if event.get("type") != "connect_only"
        ),
        "measured_descendant_requests": sum(
            1 for event in desc_events if event.get("type") != "connect_only"
        ),
        "other_process_events": sum(
            1 for event in idle_events
            if event.get("peer_attribution") not in ("same_measured_process", "measured_descendant")
        ),
        "connect_only_events": len(connect_only_events),
        "rejected_requests": len(rejected_requests),
        "off_target_requests": len(off_target_requests),
        "inventory_observations": len(inventory_events),
        "stats_observations": len(stats_events),
        "inspect_observations": len(inspect_events),
        "inventory_advancing": inventory_advancing,
        "stats_advancing": stats_advancing,
        "inspect_advancing": inspect_advancing,
        "workload_nonempty": interactive_workload,
        "empty_inventory": empty_inventory,
    }
    return {
        "schema_version": 1,
        "mode": mode,
        "observer_kind": observer_kind,
        "complete": complete,
        "accepted": complete,
        "transport": transport,
        "reasons": reasons,
        "probe": probe_summary,
        "interactive": interactive_summary,
        "legacy_cli": {
            "child_observed": bool(observed_docker_child),
            "interactive_descendant_requests": len(desc_accepted),
            "interactive_evidence": legacy_interactive,
            "probe_workload_nonempty": bool(legacy_workload),
            "observed_helpers": helpers,
        },
        "native": {
            "same_measured_process": bool(same_accepted),
            "off_target_rejected": bool(same_bad),
            "required_kinds": ["inventory", "stats", "inspect"],
            "present_kinds": sorted(k for k, v in accepted_by_kind.items() if v and k != "version"),
        },
        "screen": screen_info,
        "evidence_drops": drops_info,
        "dropped_events": drops_info["dropped_events"],
        "dropped_flag_events": drops_info["dropped_flag_events"],
    }


def resolve_harness_docker_upstream(env: dict[str, str]) -> Optional[Path]:
    """Resolve only an explicitly selected trusted local Unix endpoint.

    The native observer proxy is opt-in and must fail closed: it accepts an
    explicit, exactly formatted, validated unix:/// DOCKER_HOST or
    DOCKER_CONTEXT=default only. It never strips values, reads client config,
    trusts a synthetic/isolated HOME, or silently falls back to a default socket.
    """
    if "DOCKER_HOST" in env and env.get("DOCKER_HOST") is not None:
        host = env["DOCKER_HOST"]
        if not isinstance(host, str) or not host.startswith("unix:///"):
            return None
        path = host[len("unix://"):]
        if len(os.fsencode(path)) > 107:
            return None
        if any(ord(ch) <= 32 or ord(ch) == 127 for ch in path):
            return None
        parts = path.split("/")
        if len(parts) < 2 or any(part in ("", ".", "..") for part in parts[1:]):
            return None
        return Path(path)
    context = env.get("DOCKER_CONTEXT")
    if context is not None:
        if isinstance(context, str) and context == "default":
            return TRUSTED_DEFAULT_DOCKER_SOCKET
        return None
    return None


def _setup_docker_observer(
    root: Path,
    env: dict[str, str],
    mode: str,
    synthetic_fixture: Optional[FixtureProfile],
    *,
    native_docker_observer: bool = False,
) -> tuple[Optional[ObservingUnixRelay], dict[str, str], dict[str, str]]:
    """Create a bounded observer/relay for measured sessions when appropriate.

    Legacy CLI baselines stay completely direct (no relay, no DOCKER_HOST
    rewrite). A proxy observer is created only with the explicit harness-only
    native opt-in and a validated trusted upstream. Synthetic fixtures and the
    off-mode trap remain harness-owned observation paths.
    """
    relay: Optional[ObservingUnixRelay] = None
    measured_env = env
    probe_env = env
    if synthetic_fixture is not None:
        relay = ObservingUnixRelay(
            root / "docker-observer.sock",
            mode="fixture",
            fixture=synthetic_fixture,
        )
        relay.start()
        endpoint = f"unix://{relay.socket_path}"
        measured_env = env.copy()
        measured_env["DOCKER_HOST"] = endpoint
        probe_env = measured_env.copy()
    elif mode == "off":
        relay = ObservingUnixRelay(root / "docker-observer.sock", mode="trap")
        relay.start()
        endpoint = f"unix://{relay.socket_path}"
        measured_env = env.copy()
        measured_env["DOCKER_HOST"] = endpoint
        probe_env = measured_env.copy()
    elif native_docker_observer:
        upstream = resolve_harness_docker_upstream(env)
        if upstream is not None:
            relay = ObservingUnixRelay(
                root / "docker-observer.sock",
                mode="proxy",
                upstream_path=upstream,
            )
            relay.start()
            endpoint = f"unix://{relay.socket_path}"
            measured_env = env.copy()
            measured_env["DOCKER_HOST"] = endpoint
            probe_env = env
    return relay, measured_env, probe_env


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
        "running_container_count": None,
        "workload_nonempty": False,
    }
    if res.timed_out:
        out["error"] = "probe_timeout"
        return out
    if res.returncode != 0:
        out["error"] = f"probe_exit_{res.returncode}"
        return out
    try:
        record = ac.parse_json_strict(res.stdout)
        source = record.get("sources", {}).get("docker", {})
        out["source_status"] = source.get("status")
        out["reason"] = source.get("reason")
        containers = record.get("docker", {}).get("containers", [])
        if isinstance(containers, list):
            out["container_count"] = len(containers)
            running = 0
            for item in containers:
                if isinstance(item, dict) and str(item.get("state", "")).lower() == "running":
                    running += 1
            out["running_container_count"] = running
            out["workload_nonempty"] = running > 0
        else:
            out["container_count"] = 0
            out["running_container_count"] = 0
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"probe_parse_error:{type(exc).__name__}"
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
    native_docker_observer: bool = False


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
    *,
    observer: Optional[ObservingUnixRelay] = None,
    screen_tokens: Sequence[str] = (),
) -> dict[str, Any]:
    argv = candidate_argv(candidate, mode, settings.candidate_refresh)
    hostname = socket.gethostname()
    if observer is not None:
        observer.begin_phase("idle")
    session = ac.PtySession(
        argv, cols=settings.pty_cols, rows=settings.pty_rows,
        term="xterm-256color", env=env, cwd=work,
    )
    root_info = read_proc_info(session.proc.pid)
    session_starttime_ticks = (
        int(root_info["starttime_ticks"]) if root_info is not None else None
    )
    start = session.spawn_started_at
    total_window = settings.warmup_s + settings.duration_s
    first_useful_ms: Optional[float] = None
    samples: list[dict[str, Any]] = []
    last_sample_at = -1e9
    exit_code: Optional[int] = None
    quit_latency_ms: Optional[float] = None
    error: Optional[str] = None
    screen_snapshots = 0
    screen_hashes: set[bytes] = set()
    fixture_token_seen = False

    def observe_screen() -> None:
        nonlocal screen_snapshots, fixture_token_seen
        text = session.screen.text()
        if not text.strip():
            return
        screen_snapshots += 1
        screen_hashes.add(hashlib.sha256(text.encode("utf-8", "replace")).digest())
        if screen_tokens and any(token in text for token in screen_tokens):
            fixture_token_seen = True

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
                observe_screen()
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
        "writable_regular_fds_seen": sorted({fd for s in samples for fd in (s["app_writable_regular_fds"] or [])}),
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
        "session_pid": session.proc.pid,
        "session_starttime_ticks": session_starttime_ticks,
        "first_useful_frame_ms": None if first_useful_ms is None else round(first_useful_ms, 3),
        "exit_code": exit_code,
        "quit_latency_ms": None if quit_latency_ms is None else round(quit_latency_ms, 3),
        "wait4_rusage": rusage,
        "survivors_ok": survivors_ok,
        "error": error,
        "screen_evidence": {
            "snapshots": screen_snapshots,
            "distinct_text_states": len(screen_hashes),
            "fixture_token_seen": bool(fixture_token_seen) if screen_tokens else True,
        },
        "stats": stats,
        "samples": samples,
    }


def measure_first_frames(
    candidate: Path,
    mode: str,
    settings: Settings,
    env: dict[str, str],
    work: Path,
    *,
    observer: Optional[ObservingUnixRelay] = None,
) -> dict[str, Any]:
    hostname = socket.gethostname()
    argv = candidate_argv(candidate, mode, settings.candidate_refresh)
    if observer is not None:
        observer.begin_phase("first_frames")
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
    *,
    observer: Optional[ObservingUnixRelay] = None,
) -> dict[str, Any]:
    hostname = socket.gethostname()
    argv = candidate_argv(candidate, mode, settings.candidate_refresh)
    if observer is not None:
        observer.begin_phase("input")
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


def measure_mode(
    candidate: Path,
    mode: str,
    settings: Settings,
    *,
    synthetic_fixture: Optional[FixtureProfile] = None,
) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    retained_events: list[dict[str, Any]] = []
    evidence_drops: dict[str, Any] = {}
    observer_kind = "none"
    with tempfile.TemporaryDirectory(prefix=f"bloodstat-measure-{mode}-") as tmp:
        root = Path(tmp)
        env, work, dirs = make_measure_env(root)
        before = snapshot_dirs(dirs)
        relay, measured_env, probe_env = _setup_docker_observer(
            root,
            env,
            mode,
            synthetic_fixture,
            native_docker_observer=settings.native_docker_observer,
        )
        try:
            if relay is not None:
                relay.begin_phase("probe")
            probe = probe_docker_source(candidate, probe_env, work, mode)
            screen_tokens = synthetic_fixture.tokens() if synthetic_fixture is not None else ()
            idle = measure_idle_interactive(
                candidate,
                mode,
                settings,
                measured_env,
                work,
                observer=relay,
                screen_tokens=screen_tokens,
            )
            frames = measure_first_frames(
                candidate, mode, settings, measured_env, work, observer=relay
            )
            input_resp = measure_input_response(
                candidate, mode, settings, measured_env, work, observer=relay
            )
            if relay is not None:
                events = relay.export_events(
                    root_pid=idle.get("session_pid"),
                    root_starttime_ticks=idle.get("session_starttime_ticks"),
                )
                retained_events = list(getattr(events, "retained_events", ()))
                evidence_drops = dict(getattr(events, "evidence_drops", {}))
                observer_kind = relay.kind
        finally:
            if relay is not None:
                relay.close()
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
    activity = evaluate_docker_activity(
        mode,
        probe=probe,
        events=events,
        observed_docker_child=stats["observed_docker_child"],
        observed_helpers=stats["observed_helpers"],
        root_pid=idle.get("session_pid"),
        observer_kind=observer_kind,
        screen_evidence=idle.get("screen_evidence"),
        fixture_tokens=synthetic_fixture.tokens() if synthetic_fixture is not None else (),
        retained_events=retained_events,
        evidence_drops=evidence_drops,
    )
    off_no_docker = True if mode != "off" else bool(activity["complete"])
    docker_available = probe.get("source_status") == "ok"
    mode_complete = True
    mode_notes: list[str] = []
    if (
        settings.native_docker_observer
        and synthetic_fixture is None
        and mode != "off"
        and observer_kind == "none"
    ):
        mode_complete = False
        mode_notes.append(
            "native Docker observer was requested but no explicit validated trusted local "
            "upstream (DOCKER_HOST=unix:///... or DOCKER_CONTEXT=default) was available; "
            "refusing implicit rerouting"
        )
    if mode == "auto" and not docker_available:
        mode_complete = False
        mode_notes.append(
            f"Docker-available evidence incomplete: probe status={probe.get('source_status')!r}, "
            f"reason={probe.get('reason')!r}, cli={shutil.which('docker')}"
        )
    if not activity["complete"]:
        mode_complete = False
        for reason in activity["reasons"]:
            mode_notes.append(f"Docker activity evidence incomplete: {reason}")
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
            "socket_traffic_observed": bool(
                activity.get("off_mode", {}).get("socket_traffic_observed", False)
            ),
            "activity_reasons": list(activity.get("reasons", [])),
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
        "docker_activity": activity,
        "evidence_drops": activity.get("evidence_drops", _empty_evidence_drops()),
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
            "activity_evidence_complete": activity["complete"],
            "activity_transport": activity["transport"],
            "wait4_rusage": idle["wait4_rusage"],
        },
        "gates": gates,
        "files_unchanged_in_isolated_dirs": files_unchanged,
        "all_measured_gates_pass": all(bool(g["pass"]) for g in gates.values()),
    }


def soak_slot_decision(
    *,
    elapsed_s: float,
    next_slot: int,
    sample_interval_s: float,
    late_tolerance_s: float,
) -> tuple[int, int, int]:
    """Return (sample_slot or -1, next_slot, missed_slots) for start-anchored slots."""
    slot = max(0, int(next_slot))
    if not (
        math.isfinite(elapsed_s)
        and math.isfinite(sample_interval_s)
        and sample_interval_s > 0.0
    ):
        return -1, slot, 0
    tolerance = max(0.0, late_tolerance_s)
    due = slot * sample_interval_s
    if elapsed_s + 1e-9 < due:
        return -1, slot, 0
    if elapsed_s - due <= tolerance:
        return slot, slot + 1, 0
    current_slot = int(math.floor(elapsed_s / sample_interval_s))
    if current_slot <= slot:
        return -1, slot + 1, 1
    missed = current_slot - slot
    current_due = current_slot * sample_interval_s
    if elapsed_s - current_due <= tolerance:
        return current_slot, current_slot + 1, missed
    return -1, current_slot + 1, missed + 1


def evaluate_soak_writes(samples: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Check writes from raw sample keys; missing/unreadable evidence fails closed."""
    write_bytes: list[int] = []
    writable_fds: set[str] = set()
    missing_evidence_samples = 0
    for sample in samples:
        sample_ok = True
        io = sample.get("app_io")
        if isinstance(io, dict):
            raw = io.get("write_bytes")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                write_bytes.append(raw)
            else:
                sample_ok = False
        else:
            sample_ok = False
        fds = sample.get("app_writable_regular_fds")
        app_fds = sample.get("app_fds")
        if (
            isinstance(app_fds, int) and not isinstance(app_fds, bool) and app_fds >= 0
            and isinstance(fds, (list, tuple))
            and all(isinstance(fd, str) for fd in fds)
        ):
            writable_fds.update(fds)
        else:
            sample_ok = False
        if not sample_ok:
            missing_evidence_samples += 1
    increases = [
        write_bytes[index] - write_bytes[index - 1]
        for index in range(1, len(write_bytes))
        if write_bytes[index] > write_bytes[index - 1]
    ]
    max_write_bytes = max(write_bytes, default=0)
    evidence_complete = bool(samples) and missing_evidence_samples == 0
    return {
        "evidence_complete": evidence_complete,
        "missing_evidence_samples": missing_evidence_samples,
        "io_counter_available": len(write_bytes) >= 2 and missing_evidence_samples == 0,
        "write_bytes_max": max_write_bytes,
        "write_bytes_delta": (
            max(0, write_bytes[-1] - write_bytes[0])
            if len(write_bytes) >= 2 else 0
        ),
        "write_bytes_increases": sum(increases),
        "writable_regular_fds_seen": sorted(writable_fds),
        "writes_observed": bool(max_write_bytes > 0 or writable_fds),
    }

def evaluate_soak_continuity(
    *,
    requested_duration_s: float,
    measured_duration_s: float,
    sample_interval_s: float,
    sample_elapsed_s: Sequence[float],
    sample_failures: int = 0,
    missed_slots: int = 0,
    early_exit: bool = False,
) -> dict[str, Any]:
    """Fail closed on invalid, sparse, gapped (including ends), truncated or exited soak samples."""
    requested = max(0.0, float(requested_duration_s))
    measured = max(0.0, float(measured_duration_s))
    interval = float(sample_interval_s)
    failures = max(0, int(sample_failures))
    missed = max(0, int(missed_slots))
    reasons: list[str] = []
    elapsed: list[float] = []
    for raw in sample_elapsed_s:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            reasons.append("invalid_sample_time")
            continue
        if not math.isfinite(value):
            reasons.append("non_finite_sample_time")
            continue
        if value < 0.0:
            reasons.append("negative_sample_time")
            continue
        if value > measured + 1e-6:
            reasons.append("out_of_window_sample_time")
            continue
        elapsed.append(value)

    duration_tolerance = (
        max(0.05, min(2.0, interval * 0.5)) if interval > 0 else 0.05
    )
    duration_truncated = measured + duration_tolerance < requested
    if early_exit:
        reasons.append("early_exit")
    if duration_truncated:
        reasons.append("truncated_measurement")
    if failures > 0:
        reasons.append("missing_samples")
    if missed > 0:
        reasons.append("missed_scheduled_slots")

    gap_limit = (
        interval + max(SOAK_SAMPLE_GAP_TOLERANCE_S, interval * 0.5)
        if interval > 0 and math.isfinite(interval) else SOAK_SAMPLE_GAP_TOLERANCE_S
    )
    head_limit = (
        max(0.5, interval * 0.5)
        if interval > 0 and math.isfinite(interval) else 0.5
    )
    expected_min_samples = max(
        2,
        int(math.floor(measured / interval))
        if interval > 0 and math.isfinite(interval) else 2,
    )
    if len(elapsed) < expected_min_samples:
        reasons.append("sparse_samples")

    max_gap: Optional[float] = None
    leading_gap = elapsed[0] if elapsed else None
    trailing_gap: Optional[float] = None
    if not elapsed:
        reasons.append("missing_samples")
    else:
        if leading_gap is not None and leading_gap > head_limit:
            reasons.append("leading_sample_gap")
        if len(elapsed) > 1:
            gaps = [
                elapsed[index] - elapsed[index - 1]
                for index in range(1, len(elapsed))
            ]
            max_gap = max(gaps)
            if any(gap < -1e-12 for gap in gaps):
                reasons.append("non_monotonic_samples")
            if any(abs(gap) <= 1e-12 for gap in gaps):
                reasons.append("duplicate_sample_time")
            if any(gap > gap_limit for gap in gaps):
                reasons.append("gapped_samples")
        trailing_gap = max(0.0, measured - elapsed[-1])
        if trailing_gap > gap_limit:
            reasons.append("trailing_sample_gap")
    reasons = list(dict.fromkeys(reasons))
    truncated = bool(
        early_exit
        or duration_truncated
        or failures > 0
        or missed > 0
        or "trailing_sample_gap" in reasons
    )
    return {
        "sample_evidence_ok": not reasons,
        "continuity_reasons": reasons,
        "truncated": truncated,
        "early_exit": bool(early_exit),
        "missed_slots": missed,
        "sample_failures": failures,
        "expected_min_samples": expected_min_samples,
        "leading_gap_seconds": None if leading_gap is None else round(leading_gap, 4),
        "trailing_gap_seconds": None if trailing_gap is None else round(trailing_gap, 4),
        "max_sample_gap_seconds": None if max_gap is None else round(max_gap, 4),
    }


def evaluate_soak_evidence(
    *,
    requested_duration_s: float,
    measured_duration_s: float,
    sample_interval_s: float,
    sample_elapsed_s: Sequence[float],
    sample_failures: int = 0,
    missed_slots: int = 0,
    early_exit: bool = False,
    exit_code: Optional[int] = None,
    quit_latency_ms: Optional[float] = None,
    error: Optional[str] = None,
    no_leaks: bool = True,
    writes_ok: bool = True,
    write_evidence_complete: bool = True,
    activity_complete: bool = True,
    evidence_drops: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Combine measured duration, continuity, writes, exit, leak and activity guards."""
    continuity = evaluate_soak_continuity(
        requested_duration_s=requested_duration_s,
        measured_duration_s=measured_duration_s,
        sample_interval_s=sample_interval_s,
        sample_elapsed_s=sample_elapsed_s,
        sample_failures=sample_failures,
        missed_slots=missed_slots,
        early_exit=early_exit,
    )
    requested = max(0.0, float(requested_duration_s))
    measured = max(0.0, float(measured_duration_s))
    interval = float(sample_interval_s)
    clean_exit = bool(
        exit_code == 0
        and quit_latency_ms is not None
        and quit_latency_ms < EXIT_LIMIT_MS
    )
    interval_sane_for_release = bool(
        math.isfinite(interval)
        and SOAK_RELEASE_MIN_INTERVAL_S <= interval <= SOAK_RELEASE_MAX_INTERVAL_S
    )
    is_24h = bool(
        measured >= SOAK_24H_SECONDS
        and not continuity["early_exit"]
        and not continuity["truncated"]
    )
    drops = evidence_drops or {}
    try:
        dropped_flag_events = max(0, int(drops.get("dropped_flag_events", 0) or 0))
    except (TypeError, ValueError):
        dropped_flag_events = 1  # fail closed on malformed drop evidence

    evidence_reasons: list[str] = list(continuity["continuity_reasons"])
    if measured < SOAK_24H_SECONDS:
        evidence_reasons.append("measured_duration_below_24h")
    if requested < SOAK_24H_SECONDS:
        evidence_reasons.append("requested_duration_below_24h")
    if not interval_sane_for_release:
        evidence_reasons.append("interval_not_release_sane")
    if not clean_exit:
        evidence_reasons.append("not_clean_exit")
    if error:
        evidence_reasons.append("soak_error")
    if not no_leaks:
        evidence_reasons.append("leak_or_file_flag")
    if not write_evidence_complete:
        evidence_reasons.append("missing_raw_write_evidence")
    if not writes_ok:
        evidence_reasons.append("monitoring_writes_observed")
    if not activity_complete:
        evidence_reasons.append("activity_incomplete")
    if dropped_flag_events > 0:
        evidence_reasons.append("dropped_flag_evidence")
    evidence_reasons = list(dict.fromkeys(evidence_reasons))
    return {
        "requested_duration_seconds": round(requested, 4),
        "duration_seconds": round(measured, 4),
        "is_24h": is_24h,
        "clean_exit": clean_exit,
        "interval_sane_for_release": interval_sane_for_release,
        "evidence_complete_for_24h": bool(is_24h and not evidence_reasons),
        "evidence_reasons": evidence_reasons,
        **continuity,
    }

def measure_soak(
    candidate: Path,
    soak_docker: str,
    settings: Settings,
    *,
    synthetic_fixture: Optional[FixtureProfile] = None,
) -> dict[str, Any]:
    if settings.soak_seconds <= 0:
        return {
            "performed": False,
            "detail": "not run; a 24h soak remains required V1/V2 evidence and is not performed by default",
            "duration_seconds": 0.0,
            "requested_duration_seconds": 0.0,
            "sample_count": 0,
            "sample_evidence_ok": False,
            "evidence_reasons": ["not_run"],
            "is_24h": False,
            "evidence_complete_for_24h": False,
            "evidence_drops": _empty_evidence_drops(),
        }
    events: list[dict[str, Any]] = []
    retained_events: list[dict[str, Any]] = []
    evidence_drops: dict[str, Any] = {}
    observer_kind = "none"
    probe: dict[str, Any] = {}
    session_pid: Optional[int] = None
    with tempfile.TemporaryDirectory(prefix="bloodstat-soak-") as tmp:
        root = Path(tmp)
        env, work, dirs = make_measure_env(root)
        before = snapshot_dirs(dirs)
        relay, measured_env, probe_env = _setup_docker_observer(
            root,
            env,
            soak_docker,
            synthetic_fixture,
            native_docker_observer=settings.native_docker_observer,
        )
        try:
            if relay is not None:
                relay.begin_phase("probe")
            probe = probe_docker_source(candidate, probe_env, work, soak_docker)
            if relay is not None:
                relay.begin_phase("soak")
            argv = candidate_argv(candidate, soak_docker, settings.candidate_refresh)
            session = ac.PtySession(
                argv, cols=settings.pty_cols, rows=settings.pty_rows,
                term="xterm-256color", env=measured_env, cwd=work,
            )
            session_pid = session.proc.pid
            soak_root_info = read_proc_info(session_pid)
            soak_starttime_ticks = (
                int(soak_root_info["starttime_ticks"])
                if soak_root_info is not None
                else None
            )
            start = session.spawn_started_at
            samples: list[dict[str, Any]] = []
            sample_times: list[float] = []
            sample_failures = 0
            missed_slots = 0
            early_exit = False
            next_slot = 0
            slot_late_tolerance = max(
                0.25, min(1.0, settings.soak_interval_s * 0.25)
            )
            error: Optional[str] = None
            code: Optional[int] = None
            exit_ms: Optional[float] = None
            measured_end = start
            try:
                while True:
                    now = time.monotonic()
                    elapsed = now - start
                    if elapsed >= settings.soak_seconds:
                        break
                    session._poll_child()
                    if session.returncode is not None:
                        code = session.returncode
                        early_exit = True
                        error = error or f"candidate exited early with code {code}"
                        break
                    take_slot, next_slot, skipped = soak_slot_decision(
                        elapsed_s=elapsed,
                        next_slot=next_slot,
                        sample_interval_s=settings.soak_interval_s,
                        late_tolerance_s=slot_late_tolerance,
                    )
                    missed_slots += skipped
                    if take_slot >= 0:
                        snap = sample_tree(session.proc.pid)
                        if snap is not None:
                            samples.append(_sample_record(snap, elapsed))
                            sample_times.append(elapsed)
                        else:
                            sample_failures += 1
                    session.read_available(0.05)
                # Measured monotonic soak window excludes quit/shutdown time.
                measured_end = time.monotonic()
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
            if relay is not None:
                events = relay.export_events(
                    root_pid=session_pid,
                    root_starttime_ticks=soak_starttime_ticks,
                )
                retained_events = list(getattr(events, "retained_events", ()))
                evidence_drops = dict(getattr(events, "evidence_drops", {}))
                observer_kind = relay.kind
        finally:
            if relay is not None:
                relay.close()
        after = snapshot_dirs(dirs)
        files_unchanged = before == after

    observed_docker_child = any(
        any("docker" in comm for comm in sample.get("child_comms", []))
        for sample in samples
    )
    observed_helpers = sorted({
        comm for sample in samples for comm in sample.get("child_comms", [])
    })
    activity = evaluate_docker_activity(
        soak_docker,
        probe=probe,
        events=events,
        observed_docker_child=observed_docker_child,
        observed_helpers=observed_helpers,
        root_pid=session_pid,
        observer_kind=observer_kind,
        session_phase="soak",
        retained_events=retained_events,
        evidence_drops=evidence_drops,
    )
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
    measured_duration_s = max(0.0, measured_end - start)
    soak_writes = evaluate_soak_writes(samples)
    no_leaks = not any(flags.values()) and files_unchanged and last_children <= max_children
    soak_evidence = evaluate_soak_evidence(
        requested_duration_s=settings.soak_seconds,
        measured_duration_s=measured_duration_s,
        sample_interval_s=settings.soak_interval_s,
        sample_elapsed_s=sample_times,
        sample_failures=sample_failures,
        missed_slots=missed_slots,
        early_exit=early_exit,
        exit_code=code,
        quit_latency_ms=exit_ms,
        error=error,
        no_leaks=no_leaks,
        writes_ok=not soak_writes["writes_observed"],
        write_evidence_complete=soak_writes["evidence_complete"],
        activity_complete=activity["complete"],
        evidence_drops=activity.get("evidence_drops", _empty_evidence_drops()),
    )
    return {
        "performed": True,
        "requested_duration_seconds": soak_evidence["requested_duration_seconds"],
        "duration_seconds": soak_evidence["duration_seconds"],
        "sample_interval_seconds": settings.soak_interval_s,
        "interval_sane_for_release": soak_evidence["interval_sane_for_release"],
        "docker_mode": soak_docker,
        "argv": argv[1:],
        "sample_count": len(samples),
        "sample_failures": soak_evidence["sample_failures"],
        "missed_slots": soak_evidence["missed_slots"],
        "early_exit": soak_evidence["early_exit"],
        "truncated": soak_evidence["truncated"],
        "sample_evidence_ok": soak_evidence["sample_evidence_ok"],
        "continuity_reasons": soak_evidence["continuity_reasons"],
        "evidence_reasons": soak_evidence["evidence_reasons"],
        "expected_min_samples": soak_evidence["expected_min_samples"],
        "leading_gap_seconds": soak_evidence["leading_gap_seconds"],
        "trailing_gap_seconds": soak_evidence["trailing_gap_seconds"],
        "max_sample_gap_seconds": soak_evidence["max_sample_gap_seconds"],
        "is_24h": soak_evidence["is_24h"],
        "flags": flags,
        "max_fds": max_fds,
        "max_children": max_children,
        "last_children": last_children,
        "files_unchanged": files_unchanged,
        "raw_write_evidence": soak_writes,
        "exit_code": code,
        "quit_latency_ms": None if exit_ms is None else round(exit_ms, 3),
        "error": error,
        "clean_exit": soak_evidence["clean_exit"],
        "no_leaks_observed": no_leaks,
        "docker_probe": probe,
        "docker_activity": activity,
        "evidence_drops": activity.get("evidence_drops", _empty_evidence_drops()),
        "activity_ok": activity["complete"],
        "evidence_complete_for_24h": soak_evidence["evidence_complete_for_24h"],
        "samples": samples,
        "detail": (
            "24h measured monotonic duration reached; review raw samples before treating as release evidence"
            if soak_evidence["is_24h"] else
            "bounded short soak only; this is NOT 24h evidence"
        ),
    }


def build_report(
    candidate: Path,
    settings: Settings,
    modes: list[str],
    revision: Optional[str],
    *,
    synthetic_fixture: Optional[FixtureProfile] = None,
) -> dict[str, Any]:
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
            "native_docker_observer": settings.native_docker_observer,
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
        "soak": measure_soak(
            candidate,
            settings.soak_docker,
            settings,
            synthetic_fixture=synthetic_fixture,
        ),
    }
    for mode in modes:
        report["modes"][mode] = measure_mode(
            candidate,
            mode,
            settings,
            synthetic_fixture=synthetic_fixture,
        )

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


FIXTURE_HELPER = r'''#!__PYTHON__
import ctypes, time
try:
    ctypes.CDLL(None).prctl(15, b"docker", 0, 0, 0)
except Exception:
    pass
end = time.monotonic() + 30.0
while time.monotonic() < end:
    time.sleep(0.05)
'''


NATIVE_FIXTURE = r'''#!__PYTHON__
import fcntl, json, os, select, signal, socket, struct, sys, termios, threading, time, tty

args = sys.argv[1:]
def arg_value(name):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return None
mode = arg_value("--docker") or "auto"
IGNORE_OFF = __IGNORE_OFF__
NOOP = __NOOP__
FREEZE = __FREEZE__
CONNECT_ONLY = __CONNECT_ONLY__
EARLY_EXIT = __EARLY_EXIT__
REFRESH = 0.08
HOST = socket.gethostname()

def endpoint():
    value = os.environ.get("DOCKER_HOST", "")
    if value.startswith("unix://"):
        return value[7:]
    return None

def http_get(target, timeout=1.0):
    path = endpoint()
    if not path:
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        sock.sendall(
            ("GET " + target + " HTTP/1.1\r\nHost: localhost\r\n"
             "Accept: application/json\r\nConnection: close\r\n\r\n").encode()
        )
        chunks = bytearray()
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.extend(data)
            if len(chunks) > 1200000:
                break
        head, sep, body = bytes(chunks).partition(b"\r\n\r\n")
        if not sep:
            return None
        parts = head.split(b" ", 2)
        if len(parts) < 2 or parts[1] != b"200":
            return None
        return json.loads(body.decode("utf-8"))
    except Exception:
        return None
    finally:
        try:
            sock.close()
        except Exception:
            pass

def collect_once(state):
    inventory = http_get("/containers/json?all=1")
    if inventory is None:
        return False
    stats = {}
    inspects = {}
    for item in inventory:
        if not isinstance(item, dict):
            continue
        cid = item.get("Id")
        if not isinstance(cid, str) or len(cid) != 64:
            continue
        if str(item.get("State", "")).lower() == "running":
            data = http_get("/containers/" + cid + "/stats?stream=false&one-shot=true")
            if data is not None:
                stats[cid] = data
        info = http_get("/containers/" + cid + "/json")
        if info is not None:
            inspects[cid] = info
    state["inventory"] = inventory
    state["stats"] = stats
    state["inspects"] = inspects
    state["seq"] += 1
    return True

if "docker" in args and "--json" in args:
    status = "disabled"
    containers = []
    if mode != "off" or IGNORE_OFF:
        inventory = http_get("/containers/json?all=1")
        if inventory is None:
            status = "unavailable"
        else:
            status = "ok"
            for item in inventory:
                if not isinstance(item, dict):
                    continue
                names = item.get("Names") if isinstance(item.get("Names"), list) else []
                containers.append({
                    "name": str(names[0]).lstrip("/") if names else "",
                    "state": item.get("State", ""),
                    "status": item.get("Status", ""),
                })
    record = {
        "sources": {"docker": {"status": status, "reason": "disabled" if status == "disabled" else None}},
        "docker": {"containers": containers},
    }
    sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.exit(0)
if "--help" in args:
    sys.stdout.write("Usage: bloodstat --once --watch --json --help\n")
    sys.exit(0)
if not sys.stdin.isatty() or not sys.stdout.isatty():
    sys.stdout.write("Host " + HOST + " CPU 1.0% Mem 40.0%\n")
    sys.exit(0)

old = termios.tcgetattr(0)
tty.setraw(0)
START_TIME = time.monotonic()
state = {"paused": False, "stop": False, "seq": 0, "inventory": [], "stats": {}, "inspects": {}, "view": "Overview"}
thread = None
if mode == "auto" or IGNORE_OFF:
    if CONNECT_ONLY:
        def worker():
            path = endpoint()
            sock = None
            try:
                if path:
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock.connect(path)
                    while not state["stop"]:
                        time.sleep(0.05)
            except Exception:
                pass
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
    elif not NOOP:
        def worker():
            while not state["stop"]:
                if mode == "off" and not IGNORE_OFF:
                    break
                try:
                    collect_once(state)
                except Exception:
                    pass
                time.sleep(REFRESH)
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

def size():
    try:
        raw = fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8)
        rows, cols = struct.unpack("HHHH", raw)[:2]
        return max(1, cols), max(1, rows)
    except Exception:
        return 80, 24

first_drawn = False
def build_text():
    lines = [
        "bloodstat [" + state["view"] + "]" + (" PAUSED" if state["paused"] else ""),
        HOST + " CPU " + ("%.1f" % (10.0 + (time.monotonic() % 7.0))) + "% Mem 40.0% Disk / 10.0%",
    ]
    if mode == "off" and not IGNORE_OFF:
        lines.append("Docker: disabled")
    elif state["inventory"]:
        for item in state["inventory"]:
            if not isinstance(item, dict):
                continue
            names = item.get("Names") if isinstance(item.get("Names"), list) else []
            name = str(names[0]).lstrip("/") if names else "container"
            cid = str(item.get("Id", ""))
            stats = state["stats"].get(cid)
            mem = None
            if isinstance(stats, dict) and isinstance(stats.get("memory_stats"), dict):
                mem = stats["memory_stats"].get("usage")
            info = state["inspects"].get(cid)
            restarts = info.get("RestartCount") if isinstance(info, dict) else None
            lines.append(
                "Docker " + name + " " + str(item.get("State", "")) + " " +
                str(item.get("Status", "")) + " mem=" + str(mem) +
                " restarts=" + str(restarts) + " seq=" + str(state["seq"])
            )
    else:
        lines.append("Docker: collecting")
    lines.append("1-6 views ? help q quit")
    return "\r\n".join(lines[:max(1, size()[1])])[:2000]

def draw(force=False):
    global first_drawn
    if FREEZE and first_drawn and not force:
        return
    sys.stdout.write("\x1b[2J\x1b[H" + build_text())
    sys.stdout.flush()
    first_drawn = True

def on_signal(signum, frame):
    state["stop"] = True
for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    try:
        signal.signal(sig, on_signal)
    except Exception:
        pass

sys.stdout.write("\x1b[?1049h\x1b[?25l")
try:
    draw(force=True)
    last_draw = time.monotonic()
    while not state["stop"]:
        if EARLY_EXIT and time.monotonic() - START_TIME > 0.15:
            break
        if select.select([0], [], [], 0.03)[0]:
            ch = os.read(0, 1)
            if not ch or ch == b"q":
                break
            if ch == b"p":
                state["paused"] = not state["paused"]
                draw(force=True)
                last_draw = time.monotonic()
            elif ch in (b"1", b"2", b"3", b"4", b"5", b"6"):
                state["view"] = {
                    b"1": "Overview", b"2": "Processes", b"3": "Docker",
                    b"4": "Network", b"5": "Storage", b"6": "System",
                }[ch]
                draw(force=True)
                last_draw = time.monotonic()
        now = time.monotonic()
        if not state["paused"] and now - last_draw >= REFRESH:
            draw()
            last_draw = now
finally:
    state["stop"] = True
    if thread is not None:
        thread.join(timeout=0.4)
    sys.stdout.write("\x1b[0m\x1b[?25h\x1b[?1049l")
    sys.stdout.flush()
    termios.tcsetattr(0, termios.TCSADRAIN, old)
sys.exit(0)
'''


LEGACY_FIXTURE = r'''#!__PYTHON__
import fcntl, json, os, select, signal, socket, struct, subprocess, sys, termios, time, tty

args = sys.argv[1:]
def arg_value(name):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return None
mode = arg_value("--docker") or "auto"
HELPER = __LEGACY_HELPER__
HOST = socket.gethostname()

if "docker" in args and "--json" in args:
    if mode == "off":
        record = {
            "sources": {"docker": {"status": "disabled", "reason": "disabled"}},
            "docker": {"containers": []},
        }
    else:
        record = {
            "sources": {"docker": {"status": "ok", "reason": None}},
            "docker": {"containers": [{
                "name": "fixture-alpha",
                "state": "running",
                "status": "Up 2 minutes (healthy)",
            }]},
        }
    sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.exit(0)
if "--help" in args:
    sys.stdout.write("Usage: bloodstat --once --watch --json --help\n")
    sys.exit(0)
if not sys.stdin.isatty() or not sys.stdout.isatty():
    sys.stdout.write("Host " + HOST + " CPU 1.0% Mem 40.0%\n")
    sys.exit(0)

old = termios.tcgetattr(0)
tty.setraw(0)
state = {"paused": False, "stop": False, "view": "Overview", "frame": 0}
helper = None
if mode == "auto":
    helper = subprocess.Popen(
        [sys.executable, HELPER],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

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
    state["frame"] += 1
    lines = [
        "bloodstat [" + state["view"] + "]" + (" PAUSED" if state["paused"] else "") + " " + HOST,
        "CPU " + ("%.1f" % (2.0 + (state["frame"] % 9) * 0.1)) + "% Mem 40.0% Disk / 10.0%",
        "Docker fixture-alpha running Up 2 minutes frame=" + str(state["frame"]),
        "1-6 views ? help q quit",
    ]
    sys.stdout.write("\x1b[2J\x1b[H" + "\r\n".join(lines[:max(1, size()[1])])[:2000])
    sys.stdout.flush()

sys.stdout.write("\x1b[?1049h\x1b[?25l")
try:
    draw()
    last_draw = time.monotonic()
    while not state["stop"]:
        if select.select([0], [], [], 0.03)[0]:
            ch = os.read(0, 1)
            if not ch or ch == b"q":
                break
            if ch == b"p":
                state["paused"] = not state["paused"]
                draw()
                last_draw = time.monotonic()
            elif ch in (b"1", b"2", b"3", b"4", b"5", b"6"):
                state["view"] = {
                    b"1": "Overview", b"2": "Processes", b"3": "Docker",
                    b"4": "Network", b"5": "Storage", b"6": "System",
                }[ch]
                draw()
                last_draw = time.monotonic()
        now = time.monotonic()
        if not state["paused"] and now - last_draw >= 0.08:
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


def render_fixture_helper() -> str:
    return FIXTURE_HELPER.replace("__PYTHON__", sys.executable)


def render_synthetic_candidate(
    kind: str,
    *,
    legacy_helper: str = "",
    noop_interactive: bool = False,
    freeze_display: bool = False,
    connect_only: bool = False,
    early_exit: bool = False,
    ignore_off: bool = False,
) -> str:
    if kind == "legacy":
        return LEGACY_FIXTURE.replace("__PYTHON__", sys.executable).replace(
            "__LEGACY_HELPER__", repr(legacy_helper)
        )
    if kind != "native":
        raise ValueError(f"unknown synthetic fixture kind: {kind}")
    return (
        NATIVE_FIXTURE.replace("__PYTHON__", sys.executable)
        .replace("__IGNORE_OFF__", repr(bool(ignore_off)))
        .replace("__NOOP__", repr(bool(noop_interactive)))
        .replace("__FREEZE__", repr(bool(freeze_display)))
        .replace("__CONNECT_ONLY__", repr(bool(connect_only)))
        .replace("__EARLY_EXIT__", repr(bool(early_exit)))
    )


def _write_synthetic_candidate(
    root: Path, name: str, kind: str, **flags: Any
) -> Path:
    if kind == "legacy":
        helper = root / "docker-helper"
        helper.write_text(render_fixture_helper(), encoding="utf-8")
        helper.chmod(0o755)
        flags["legacy_helper"] = str(helper)
    candidate = root / name
    candidate.write_text(render_synthetic_candidate(kind, **flags), encoding="utf-8")
    candidate.chmod(0o755)
    return candidate


def _self_settings(*, soak_seconds: float = 0.0, key_events: int = 2) -> Settings:
    return Settings(
        warmup_s=0.2,
        duration_s=0.65,
        sample_interval_s=0.05,
        launches=1,
        key_events=key_events,
        soak_seconds=soak_seconds,
        soak_interval_s=0.15,
        soak_docker="auto",
        candidate_refresh=None,
        pty_cols=80,
        pty_rows=24,
        launch_timeout_s=3.0,
        input_timeout_s=0.5,
        protocol="self-check",
    )


def run_self_check() -> int:
    ac.self_check(verbose=True)
    old_path = os.environ.get("PATH", "")
    with tempfile.TemporaryDirectory(prefix="bloodstat-perf-self-") as tmp:
        root = Path(tmp)

        # Positive childless native fixture: same measured process performs
        # advancing inventory/stats/inspect requests against the test relay.
        native = _write_synthetic_candidate(root, "native_candidate.py", "native")
        settings = _self_settings(soak_seconds=0.45)
        report = build_report(
            native,
            settings,
            ["off", "auto"],
            "self-check-fixture",
            synthetic_fixture=FixtureProfile(marker="SELF_CHECK_SECRET_MARKER_X"),
        )
        serialized = json.dumps(report, sort_keys=True)
        ac.check("SELF_CHECK_SECRET_MARKER_X" not in serialized, "secret marker leaked into report")
        ac.check(report["release_claim"] is False, "self-check report must not claim release")
        ac.check(report["harness"] == "bloodstat-performance", "bad harness name")
        ac.check(report["binary_size"]["pass"] is True, "stub binary size gate failed unexpectedly")
        ac.check("off" in report["modes"] and "auto" in report["modes"], "self-check modes missing")
        off = report["modes"]["off"]
        auto = report["modes"]["auto"]
        ac.check(off["complete_evidence_for_mode"] is True, f"native off incomplete: {off['notes']}")
        ac.check(auto["complete_evidence_for_mode"] is True, f"native auto incomplete: {auto['notes']}")
        ac.check(auto["docker_activity"]["complete"] is True, f"native activity failed: {auto['docker_activity']}")
        ac.check(auto["docker_activity"]["transport"] == "native_socket", "native transport wrong")
        inter = auto["docker_activity"]["interactive"]
        ac.check(inter["accepted_requests"] > 0, "no accepted native requests")
        ac.check(inter["inventory_advancing"] and inter["stats_advancing"] and inter["inspect_advancing"],
                 f"native observations did not advance: {inter}")
        ac.check(inter["workload_nonempty"] is True, "native workload not recorded")
        ac.check(auto["accounting"]["max_concurrent_children"] == 0,
                 f"childless fixture had children: {auto['accounting']}")
        ac.check(auto["accounting"]["activity_evidence_complete"] is True, "activity accounting flag missing")
        ac.check(off["accounting"]["max_concurrent_children"] == 0,
                 f"off mode unexpectedly observed children: {off['accounting']}")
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
            for sample in mode["idle"]["samples"]:
                ac.check(sample["total_cpu_ticks"] >= sample["app_cpu_ticks"],
                         "tree CPU accounting below application CPU")
        ac.check(report["soak"]["performed"] is True, "self-check soak was not performed")
        ac.check(report["soak"]["is_24h"] is False, "short self-check soak must not count as 24h")
        ac.check(report["soak"]["sample_count"] >= 2, "soak did not collect samples")
        ac.check(report["soak"]["requested_duration_seconds"] == settings.soak_seconds,
                 "soak requested duration missing")
        ac.check(report["soak"]["duration_seconds"] >= settings.soak_seconds,
                 f"soak measured duration too short: {report['soak']}")
        ac.check("measured_duration_below_24h" in report["soak"]["evidence_reasons"],
                 f"short soak evidence reasons missing: {report['soak']['evidence_reasons']}")
        ac.check(report["soak"]["raw_write_evidence"]["writes_observed"] is False
                 and report["soak"]["raw_write_evidence"]["writable_regular_fds_seen"] == [],
                 f"soak raw write evidence not checked: {report['soak']['raw_write_evidence']}")
        ac.check(report["soak"]["activity_ok"] is True, f"soak activity failed: {report['soak']['docker_activity']}")
        ac.check(any("24h" in item for item in report["evidence_required"]),
                 "evidence_required did not flag missing 24h soak")
        ac.check(report["measurement_complete_for_v2"] is False,
                 "non-full self-check must not claim complete V2 evidence")

        # Compact deterministic soak evidence checks: valid 24h passes; every
        # invalid/sparse/gapped/truncated/early-exit/bad-write/low-request case
        # fails closed.
        valid_samples = [index * 5.0 for index in range(int(SOAK_24H_SECONDS // 5.0))]
        shared_soak = {
            "requested_duration_s": SOAK_24H_SECONDS,
            "measured_duration_s": SOAK_24H_SECONDS,
            "sample_interval_s": 5.0,
            "sample_elapsed_s": valid_samples,
            "exit_code": 0,
            "quit_latency_ms": 25.0,
        }
        soak_cases = [
            ("valid-24h", {}, True, None),
            ("short-request", {"requested_duration_s": 3600.0}, False, "requested_duration_below_24h"),
            ("truncated", {"requested_duration_s": 200.0, "measured_duration_s": 100.0,
                           "sample_elapsed_s": [index * 5.0 for index in range(20)]}, False, "truncated_measurement"),
            ("sparse", {"requested_duration_s": 1000.0, "measured_duration_s": 1000.0,
                        "sample_elapsed_s": [index * (1000.0 / 189.0) for index in range(190)]}, False, "sparse_samples"),
            ("leading-gap", {"requested_duration_s": 100.0, "measured_duration_s": 100.0,
                             "sample_elapsed_s": [5.0 * (index + 1) for index in range(20)]}, False, "leading_sample_gap"),
            ("trailing-gap", {"requested_duration_s": 100.0, "measured_duration_s": 100.0,
                              "sample_elapsed_s": [index * 4.8 for index in range(20)]}, False, "trailing_sample_gap"),
            ("internal-gap", {"requested_duration_s": 20.0, "measured_duration_s": 20.0,
                              "sample_elapsed_s": [0.0, 5.0, 10.0, 20.0]}, False, "gapped_samples"),
            ("missed-slots", {"missed_slots": 1}, False, "missed_scheduled_slots"),
            ("early-exit", {"requested_duration_s": SOAK_24H_SECONDS, "measured_duration_s": 100.0,
                            "sample_elapsed_s": [index * 5.0 for index in range(20)],
                            "early_exit": True}, False, "early_exit"),
            ("bad-interval", {"sample_interval_s": 3600.0}, False, "interval_not_release_sane"),
            ("nonfinite", {"sample_elapsed_s": [0.0, float("nan")]}, False, "non_finite_sample_time"),
            ("negative", {"sample_elapsed_s": [-1.0, 0.0]}, False, "negative_sample_time"),
            ("duplicate", {"sample_elapsed_s": [0.0, 5.0, 5.0]}, False, "duplicate_sample_time"),
            ("out-of-window", {"sample_elapsed_s": [0.0, 5.0, SOAK_24H_SECONDS + 1.0]}, False, "out_of_window_sample_time"),
            ("leak", {"no_leaks": False}, False, "leak_or_file_flag"),
            ("raw-writes", {"writes_ok": False}, False, "monitoring_writes_observed"),
            ("missing-write-evidence", {"write_evidence_complete": False}, False, "missing_raw_write_evidence"),
            ("dropped-flags", {"evidence_drops": {"dropped_flag_events": 1}}, False, "dropped_flag_evidence"),
            ("bad-exit", {"exit_code": 1}, False, "not_clean_exit"),
        ]
        for label, overrides, expected_complete, reason in soak_cases:
            case = dict(shared_soak)
            case.update(overrides)
            evidence = evaluate_soak_evidence(**case)
            ac.check(evidence["evidence_complete_for_24h"] is expected_complete,
                     f"{label} soak evidence wrong: {evidence}")
            if reason is not None:
                ac.check(reason in evidence["evidence_reasons"],
                         f"{label} soak reason missing {reason}: {evidence['evidence_reasons']}")
        ac.check(evaluate_soak_writes([
            {"app_io": {"write_bytes": 0}, "app_fds": 3, "app_writable_regular_fds": []},
            {"app_io": {"write_bytes": 4}, "app_fds": 3, "app_writable_regular_fds": []},
        ])["writes_observed"] is True, "raw write_bytes increase not detected")
        ac.check(evaluate_soak_writes([
            {"app_io": {"write_bytes": 0}, "app_fds": 3, "app_writable_regular_fds": ["/tmp/x"]},
        ])["writes_observed"] is True, "raw writable regular fd not detected")
        ac.check(evaluate_soak_writes([
            {"app_io": {"write_bytes": 0}, "app_fds": None, "app_writable_regular_fds": []},
        ])["evidence_complete"] is False, "missing app_fds evidence not fail-closed")

        early_candidate = _write_synthetic_candidate(
            root, "early_exit_candidate.py", "native", early_exit=True
        )
        early_settings = _self_settings(soak_seconds=0.6)
        early_settings.soak_interval_s = 0.05
        early_soak = measure_soak(
            early_candidate, "auto", early_settings, synthetic_fixture=FixtureProfile()
        )
        ac.check(early_soak["performed"] is True and early_soak["early_exit"] is True,
                 f"early-exit soak not detected: {early_soak}")
        ac.check(early_soak["duration_seconds"] < early_settings.soak_seconds,
                 f"early-exit soak duration wrong: {early_soak}")
        ac.check(early_soak["sample_evidence_ok"] is False
                 and "early_exit" in early_soak["continuity_reasons"]
                 and early_soak["evidence_complete_for_24h"] is False,
                 f"early-exit soak not fail-closed: {early_soak}")
        ac.check(early_soak["activity_ok"] in (True, False)
                 and "evidence_drops" in early_soak,
                 "early-exit soak lost observer evidence fields")
        print("PASS [self-check] soak evidence rejects sparse/gapped/truncated/early-exit/bad-interval")
        print("PASS [self-check] advancing childless native fixture accepted with sanitized proof")
        print("PASS [self-check] off mode shows no Docker socket traffic or helper child")

        # Positive legacy CLI fixture with an observed docker child and nonempty probe.
        legacy = _write_synthetic_candidate(root, "legacy_candidate.py", "legacy")
        legacy_report = build_report(
            legacy,
            _self_settings(),
            ["auto"],
            "self-check-legacy",
            synthetic_fixture=FixtureProfile(),
        )
        legacy_auto = legacy_report["modes"]["auto"]
        ac.check(legacy_auto["complete_evidence_for_mode"] is True,
                 f"legacy auto incomplete: {legacy_auto['notes']}")
        ac.check(legacy_auto["docker_activity"]["transport"] == "legacy_cli",
                 f"legacy transport wrong: {legacy_auto['docker_activity']}")
        ac.check(legacy_auto["accounting"]["max_concurrent_children"] >= 1,
                 "subprocess accounting missed the legacy docker helper child")
        ac.check("docker" in legacy_auto["accounting"]["observed_helpers"],
                 f"legacy helper comm not recorded: {legacy_auto['accounting']['observed_helpers']}")
        ac.check(legacy_auto["accounting"]["app_mean_cpu_percent"] is not None
                 and legacy_auto["accounting"]["children_mean_cpu_percent"] is not None,
                 "legacy child/app CPU accounting missing")
        print("PASS [self-check] legacy CLI fixture accepted and child accounting preserved")

        # Negative: legacy setup must stay direct; native opt-in must fail
        # closed when no explicit trusted endpoint is configured.
        direct_env = {
            "PATH": old_path,
            "HOME": str(root / "isolated-home"),
            "DOCKER_HOST": "unix:///run/docker.sock",
        }
        relay_direct, measured_direct, probe_direct = _setup_docker_observer(
            root, direct_env, "auto", None
        )
        ac.check(relay_direct is None, "legacy auto setup unexpectedly created a relay")
        ac.check(measured_direct is direct_env and probe_direct is direct_env,
                 "legacy auto setup unexpectedly rewrote env")
        fail_env = {"PATH": old_path, "HOME": str(root / "isolated-home")}
        relay_fail, measured_fail, _ = _setup_docker_observer(
            root, fail_env, "auto", None, native_docker_observer=True
        )
        ac.check(relay_fail is None and "DOCKER_HOST" not in measured_fail,
                 "native observer implicitly rerouted without explicit trusted endpoint")
        ac.check(
            resolve_harness_docker_upstream({"DOCKER_HOST": " unix:///run/docker.sock"}) is None,
            "resolver stripped whitespace from DOCKER_HOST",
        )
        ac.check(
            resolve_harness_docker_upstream({"HOME": str(root / "isolated-home")}) is None,
            "resolver implicitly trusted synthetic HOME",
        )
        print("PASS [self-check] legacy runs stay direct and native observer setup fails closed")

        # Negative: no-op dashboard with a successful standalone probe.
        noop = _write_synthetic_candidate(root, "noop_candidate.py", "native", noop_interactive=True)
        noop_mode = build_report(
            noop, _self_settings(), ["auto"], "self-check-noop",
            synthetic_fixture=FixtureProfile(),
        )["modes"]["auto"]
        ac.check(noop_mode["docker_probe"]["source_status"] == "ok"
                 and noop_mode["docker_probe"]["running_container_count"] > 0,
                 "no-op fixture probe was not successful")
        ac.check(noop_mode["complete_evidence_for_mode"] is False, "no-op dashboard accepted")
        ac.check(noop_mode["docker_activity"]["complete"] is False, "no-op brisk activity accepted")
        ac.check("missing_interactive_docker_activity" in noop_mode["docker_activity"]["reasons"],
                 f"no-op reason missing: {noop_mode['docker_activity']['reasons']}")
        print("PASS [self-check] no-op dashboard rejected despite successful standalone probe")

        # Negative: connect-only interactive activity.
        connect = _write_synthetic_candidate(root, "connect_candidate.py", "native", connect_only=True)
        connect_mode = build_report(
            connect, _self_settings(), ["auto"], "self-check-connect",
            synthetic_fixture=FixtureProfile(),
        )["modes"]["auto"]
        ac.check(connect_mode["complete_evidence_for_mode"] is False, "connect-only accepted")
        ac.check("connect_only_activity_no_valid_requests" in connect_mode["docker_activity"]["reasons"],
                 f"connect-only reason missing: {connect_mode['docker_activity']['reasons']}")
        print("PASS [self-check] connect-only activity rejected")

        # Negative: frozen screen observations while background requests advance.
        frozen = _write_synthetic_candidate(root, "frozen_candidate.py", "native", freeze_display=True)
        frozen_mode = build_report(
            frozen, _self_settings(), ["auto"], "self-check-frozen",
            synthetic_fixture=FixtureProfile(),
        )["modes"]["auto"]
        ac.check(frozen_mode["complete_evidence_for_mode"] is False, "frozen dashboard accepted")
        ac.check("frozen_interactive_screen" in frozen_mode["docker_activity"]["reasons"],
                 f"frozen reason missing: {frozen_mode['docker_activity']['reasons']}")
        print("PASS [self-check] frozen observations rejected")

        # Negative: empty workload.
        empty = _write_synthetic_candidate(root, "empty_candidate.py", "native")
        empty_mode = build_report(
            empty, _self_settings(), ["auto"], "self-check-empty",
            synthetic_fixture=FixtureProfile(inventory_empty=True),
        )["modes"]["auto"]
        ac.check(empty_mode["docker_probe"]["source_status"] == "ok"
                 and empty_mode["docker_probe"]["container_count"] == 0,
                 "empty fixture probe mismatch")
        ac.check(empty_mode["complete_evidence_for_mode"] is False, "empty workload accepted")
        ac.check("workload_empty_or_no_running_containers" in empty_mode["docker_activity"]["reasons"],
                 f"empty workload reason missing: {empty_mode['docker_activity']['reasons']}")
        print("PASS [self-check] empty workload rejected")

        # Negative: off-mode Docker socket traffic.
        off_candidate = _write_synthetic_candidate(root, "off_candidate.py", "native", ignore_off=True)
        off_mode = build_report(
            off_candidate, _self_settings(), ["off"], "self-check-off",
            synthetic_fixture=FixtureProfile(),
        )["modes"]["off"]
        ac.check(off_mode["complete_evidence_for_mode"] is False, "off-mode traffic accepted")
        ac.check(off_mode["gates"]["docker_off_no_helper_invocation"]["pass"] is False,
                 "off-mode gate passed despite socket traffic")
        ac.check(off_mode["docker_activity"]["off_mode"]["socket_traffic_observed"] is True,
                 f"off traffic not recorded: {off_mode['docker_activity']}")
        print("PASS [self-check] off-mode socket traffic rejected")

        # Negative: missing proof via direct sanitized evaluation.
        probe_ok = {
            "source_status": "ok", "returncode": 0, "timed_out": False,
            "container_count": 2, "running_container_count": 1, "workload_nonempty": True,
        }
        missing = evaluate_docker_activity(
            "auto", probe=probe_ok,
            events=[{
                "phase": "probe", "index": 0, "elapsed_s": 0.0, "type": "request",
                "kind": "inventory", "method_get": True, "strict_target": True,
                "allowed": True, "forwarded": False, "rejected": False, "off_target": False,
                "status": 200, "response_valid": True, "accepted": True,
                "response_changed": False, "inventory_count": 2, "running_count": 1,
                "peer_attribution": "other",
            }],
            observed_docker_child=False, observed_helpers=[], root_pid=1234,
            observer_kind="proxy",
        )
        ac.check(missing["complete"] is False, "standalone probe counted as interactive proof")
        ac.check("missing_interactive_docker_activity" in missing["reasons"],
                 f"missing proof reason missing: {missing['reasons']}")
        print("PASS [self-check] missing interactive proof rejected")

        # Directly verify child CPU accounting with a controlled busy child.
        busy_child = root / "busy_child.py"
        busy_parent = root / "busy_parent.py"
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
            if snap1 is not None:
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
    os.environ["PATH"] = old_path
    print("ok: measure_performance self-check passed")
    return 0


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Measure installed bloodstat candidate overhead against v0.1.0 V2 budgets (no release claim)."
    )
    parser.add_argument("--candidate", help="candidate executable (default: ./bloodstat or $BLOODSTAT_CANDIDATE)")
    parser.add_argument("--docker", choices=["off", "auto", "both"], default="both",
                        help="Docker modes to measure (default: both); legacy CLI runs stay direct")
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
    parser.add_argument("--native-docker-observer", action="store_true",
                        help="explicit harness-only opt-in: route native in-process Docker GETs "
                             "through a read-only local observer proxy; requires explicit "
                             "DOCKER_HOST=unix:///... or DOCKER_CONTEXT=default, is never passed to "
                             "the candidate, and never proxies legacy CLI runs")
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
            native_docker_observer=args.native_docker_observer,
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
            native_docker_observer=args.native_docker_observer,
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
