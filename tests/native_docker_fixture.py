#!/usr/bin/env python3
"""Synthetic recording Unix-socket Docker Engine fixture for the acceptance harness.

The fixture speaks just enough bounded HTTP/1.1 for the native Docker socket
collector: versioned inventory, per-container inspect and one-shot stats. It is
stdlib-only, records every accepted connection and exact request target, and
drives its responses from the same tab-separated synthetic data files used by
the legacy CLI stubs. No real Docker daemon, host container data or credentials
are ever contacted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

SOCKET_LABEL_MARKER = "BSAC_SOCKET_LABEL_MARKER"
SOCKET_PAYLOAD_MARKER = "BSAC_SOCKET_PAYLOAD_MARKER"
SOCKET_ENV_MARKER = "BSAC_SOCKET_ENV_MARKER"
SOCKET_ARG_MARKER = "BSAC_SOCKET_ARG_MARKER"
SOCKET_DENIED_BODY_MARKER = "BSAC_SOCKET_DENIED_BODY_MARKER"

DEFAULT_PS = (
    "aaa111111111\tprod-alpha-0001\trunning\tUp 2 hours (healthy)\n"
    "bbb222222222\tprod-alpha-0002\trunning\tUp 1 minute (unhealthy)\n"
)
DEFAULT_STATS = (
    "aaa111111111\tprod-alpha-0001\t1.50%\t12.5MiB / 100MiB\n"
    "bbb222222222\tprod-alpha-0002\t0.25%\t5MiB / 100MiB\n"
)
DEFAULT_INSPECT = (
    "aaa111111111\t/prod-alpha-0001\trunning\t2\n"
    "bbb222222222\t/prod-alpha-0002\trunning\t1\n"
)
HOSTILE_PS = (
    "aaa111111111\tabcdefghijkAAAA0123456789\trunning\tUp 2 hours (healthy)\n"
    "bbb222222222\tabcdefghijkBBBB0123456789\trunning\tUp 1 minute (unhealthy)\n"
    "ccc333333333\tbad\x1b[31mINJECT\x1b[2Jname\trunning\tUp 1m \x1b[2J\n"
)

# Deterministic N3 parity fixture: two running containers and one stopped row.
# Running containers have distinct CPU/memory/restart values; the stopped row
# must be inventoried/inspected without ever receiving a stats request.
N3_PS = (
    "aaa111111111\tprod-alpha-0001\trunning\tUp 2 hours (healthy)\n"
    "bbb222222222\tprod-alpha-0002\trunning\tUp 1 minute (unhealthy)\n"
    "ccc333333333\tprod-alpha-0003\texited\tExited (0) 1m ago\n"
)
N3_STATS = (
    "aaa111111111\tprod-alpha-0001\t1.50%\t12.5MiB / 100MiB\n"
    "bbb222222222\tprod-alpha-0002\t0.25%\t5MiB / 100MiB\n"
)
N3_INSPECT = (
    "aaa111111111\t/prod-alpha-0001\trunning\t2\n"
    "bbb222222222\t/prod-alpha-0002\trunning\t1\n"
    "ccc333333333\t/prod-alpha-0003\texited\t0\n"
)
N3_EXPECTED = {
    "prod-alpha-0001": {
        "raw_id": "aaa111111111",
        "state": "running",
        "status": "Up 2 hours (healthy)",
        "health": "healthy",
        "restart_count": 2,
        "cpu_percent": 1.5,
        "memory_usage_bytes": 13_107_200,
        "memory_limit_bytes": 104_857_600,
    },
    "prod-alpha-0002": {
        "raw_id": "bbb222222222",
        "state": "running",
        "status": "Up 1 minute (unhealthy)",
        "health": "unhealthy",
        "restart_count": 1,
        "cpu_percent": 0.25,
        "memory_usage_bytes": 5 * 1048576,
        "memory_limit_bytes": 100 * 1048576,
    },
    "prod-alpha-0003": {
        "raw_id": "ccc333333333",
        "state": "exited",
        "status": "Exited (0) 1m ago",
        "health": "none",
        "restart_count": 0,
        "cpu_percent": None,
        "memory_usage_bytes": None,
        "memory_limit_bytes": None,
    },
}


def full_id(raw: str) -> str:
    """Return a stable full 64-hex Docker ID for a fixture row ID."""
    text = raw.strip()
    if 1 <= len(text) <= 64 and all(ch in "0123456789abcdefABCDEF" for ch in text):
        return text.lower() + ("0" * (64 - len(text)))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def classify_target(target: str) -> tuple[str, Optional[str]]:
    if target == "/version":
        return "version", None
    match = re.fullmatch(r"/v[0-9]+\.[0-9]+/containers/json\?all=1", target)
    if match:
        return "inventory", None
    match = re.fullmatch(r"/v[0-9]+\.[0-9]+/containers/([0-9a-fA-F]{64})/json", target)
    if match:
        return "inspect", match.group(1)
    match = re.fullmatch(
        r"/v[0-9]+\.[0-9]+/containers/([0-9a-fA-F]{64})/stats\?stream=false&one-shot=true",
        target,
    )
    if match:
        return "stats", match.group(1)
    return "unknown", None


def _parse_size(text: str) -> Optional[int]:
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]?i?B|B)?\s*", text.strip(), re.I)
    if not match:
        return None
    value = float(match.group(1))
    unit = (match.group(2) or "B").lower()
    multipliers = {
        "b": 1.0,
        "kb": 1000.0,
        "kib": 1024.0,
        "mb": 1000.0 ** 2,
        "mib": 1024.0 ** 2,
        "gb": 1000.0 ** 3,
        "gib": 1024.0 ** 3,
        "tb": 1000.0 ** 4,
        "tib": 1024.0 ** 4,
    }
    if unit not in multipliers:
        return None
    return int(round(value * multipliers[unit]))


def parse_mem_pair(text: str) -> tuple[int, int]:
    parts = text.split("/", 1)
    if len(parts) == 2:
        usage = _parse_size(parts[0])
        limit = _parse_size(parts[1])
        if usage is not None and limit is not None:
            return usage, limit
    return 10 * 1048576, 100 * 1048576


def parse_inventory_text(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        raw_id, name, state = parts[0], parts[1], parts[2]
        status = "\t".join(parts[3:])
        rows.append({
            "raw_id": raw_id,
            "id": full_id(raw_id),
            "name": name.lstrip("/"),
            "state": state,
            "status": status,
        })
    return rows


def parse_stats_text(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        raw_id, name, cpu_text = parts[0], parts[1], parts[2]
        cpu_text = cpu_text.strip()
        if cpu_text.endswith("%"):
            cpu_text = cpu_text[:-1].strip()
        try:
            cpu = float(cpu_text)
        except ValueError:
            cpu = 1.0
        usage, limit = parse_mem_pair("\t".join(parts[3:]))
        rows.append({
            "raw_id": raw_id,
            "id": full_id(raw_id),
            "name": name.lstrip("/"),
            "cpu_percent": cpu if cpu >= 0.0 else 0.0,
            "memory_usage_bytes": usage,
            "memory_limit_bytes": limit,
        })
    return rows


def parse_inspect_text(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        raw_id, name, state = parts[0], parts[1], parts[2]
        rest = parts[3:]
        health = ""
        restart_text = rest[-1] if rest else ""
        if len(rest) >= 2:
            health = rest[0].strip().lower()
            restart_text = rest[1]
        try:
            restart = int(restart_text.strip())
        except ValueError:
            restart = None
        rows.append({
            "raw_id": raw_id,
            "id": full_id(raw_id),
            "name": name.lstrip("/"),
            "state": state,
            "health": health,
            "restart_count": restart,
        })
    return rows


class NativeDockerServer:
    """Threaded synthetic Unix socket HTTP server with bounded recording."""

    def __init__(
        self,
        socket_path: Path | str,
        *,
        mode_file: Optional[Path | str] = None,
        ps_file: Optional[Path | str] = None,
        stats_file: Optional[Path | str] = None,
        inspect_file: Optional[Path | str] = None,
        fixed_mode: Optional[str] = None,
        fixed_ps: Optional[str] = None,
        fixed_stats: Optional[str] = None,
        fixed_inspect: Optional[str] = None,
        version_max: str = "1.56",
        version_min: str = "1.40",
        stall_seconds: float = 12.0,
        name: str = "native-docker-fixture",
    ) -> None:
        self.socket_path = Path(socket_path)
        self.mode_file = Path(mode_file) if mode_file is not None else None
        self.ps_file = Path(ps_file) if ps_file is not None else None
        self.stats_file = Path(stats_file) if stats_file is not None else None
        self.inspect_file = Path(inspect_file) if inspect_file is not None else None
        self.fixed_mode = fixed_mode
        self.fixed_ps = fixed_ps
        self.fixed_stats = fixed_stats
        self.fixed_inspect = fixed_inspect
        self.version_max = version_max
        self.version_min = version_min
        self.stall_seconds = stall_seconds
        self.name = name
        self._lock = threading.RLock()
        self._requests: list[dict[str, Any]] = []
        self._connections: list[dict[str, Any]] = []
        self._active = 0
        self._max_active = 0
        self._seq = 0
        self._stats_counts: dict[str, int] = {}
        self._conns: set[socket.socket] = set()
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._listener: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "NativeDockerServer":
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists() or self.socket_path.is_symlink():
            self.socket_path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.socket_path))
        listener.listen(64)
        listener.settimeout(0.05)
        self._listener = listener
        self._thread = threading.Thread(target=self._accept_loop, name=f"{self.name}-accept", daemon=True)
        self._thread.start()
        return self

    def __enter__(self) -> "NativeDockerServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _read_text(self, path: Optional[Path], fixed: Optional[str], default: str) -> str:
        if path is not None:
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                pass
        if fixed is not None:
            return fixed
        return default

    def _current_mode(self) -> str:
        if self.mode_file is not None:
            try:
                mode = self.mode_file.read_text(encoding="utf-8").strip()
                if mode:
                    return mode
            except OSError:
                pass
        return self.fixed_mode or "ok"

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            listener = self._listener
            if listener is None:
                break
            try:
                conn, _addr = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._seq += 1
                conn_seq = self._seq
                self._connections.append({
                    "seq": conn_seq,
                    "time": time.time(),
                    "monotonic": time.monotonic(),
                })
                self._active += 1
                if self._active > self._max_active:
                    self._max_active = self._active
                self._conns.add(conn)
            thread = threading.Thread(
                target=self._handle_conn,
                args=(conn, conn_seq),
                name=f"{self.name}-conn-{conn_seq}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def _reply(
        self,
        conn: socket.socket,
        status: int,
        reason: str,
        body: bytes,
        *,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        lines = [
            f"HTTP/1.1 {status} {reason}",
            "Content-Type: application/json",
            f"Content-Length: {len(body)}",
            "Connection: close",
        ]
        for key, value in (headers or {}).items():
            lines.append(f"{key}: {value}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
        try:
            conn.sendall(raw)
        except OSError:
            pass

    def _json_reply(self, conn: socket.socket, body: Any) -> None:
        payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self._reply(conn, 200, "OK", payload)

    def _json_not_found(self, conn: socket.socket) -> None:
        self._reply(conn, 404, "Not Found", SOCKET_DENIED_BODY_MARKER.encode())

    def _handle_conn(self, conn: socket.socket, conn_seq: int) -> None:
        event: Optional[dict[str, Any]] = None
        try:
            conn.settimeout(0.5)
            data = bytearray()
            while b"\r\n\r\n" not in data and len(data) < 65536:
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    break
                except OSError:
                    break
                if not chunk:
                    break
                data.extend(chunk)
            if not data:
                return
            head = bytes(data).split(b"\r\n\r\n", 1)[0]
            text = head.decode("latin-1", "replace")
            first_line = text.split("\r\n", 1)[0]
            parts = first_line.split(" ")
            method = parts[0] if len(parts) > 0 else ""
            target = parts[1] if len(parts) > 1 else ""
            kind, container_id = classify_target(target)
            mode = self._current_mode()
            event = {
                "connection": conn_seq,
                "time": time.time(),
                "monotonic": time.monotonic(),
                "method": method,
                "target": target,
                "first_line": first_line,
                "kind": kind,
                "container_id": container_id,
                "mode": mode,
                "stalled": False,
                "status": None,
                "response_bytes": 0,
            }
            with self._lock:
                self._requests.append(event)
            stall = (
                mode in ("stall", "hang", "hang-all")
                or (mode in ("hang-ps", "stall-inventory", "stall-ps") and kind == "inventory")
                or (mode in ("hang-stats", "stall-stats") and kind == "stats")
            )
            if stall:
                with self._lock:
                    event["stalled"] = True
                deadline = time.monotonic() + self.stall_seconds
                while time.monotonic() < deadline and not self._stop.is_set():
                    try:
                        ready, _, _ = select_select([conn], [], [], 0.05)
                    except (OSError, ValueError):
                        break
                    if ready:
                        try:
                            chunk = conn.recv(1)
                        except OSError:
                            chunk = b""
                        if not chunk:
                            with self._lock:
                                event["client_closed"] = True
                            break
                return

            if mode == "denied":
                self._reply(conn, 403, "Forbidden", SOCKET_DENIED_BODY_MARKER.encode())
                with self._lock:
                    event["status"] = 403
                    event["response_bytes"] = len(SOCKET_DENIED_BODY_MARKER)
                return

            if method != "GET":
                self._reply(conn, 405, "Method Not Allowed", b"")
                with self._lock:
                    event["status"] = 405
                return

            if kind == "version":
                body = {"ApiVersion": self.version_max, "MinAPIVersion": self.version_min}
                self._json_reply(conn, body)
                with self._lock:
                    event["status"] = 200
                return

            if kind == "inventory":
                if mode == "empty":
                    rows: list[dict[str, Any]] = []
                else:
                    ps_text = self._read_text(
                        self.ps_file,
                        self.fixed_ps,
                        HOSTILE_PS if mode == "hostile" else DEFAULT_PS,
                    )
                    if mode == "hostile":
                        ps_text = HOSTILE_PS
                    rows = parse_inventory_text(ps_text)
                payload = []
                for row in rows:
                    payload.append({
                        "Id": row["id"],
                        "Names": ["/" + row["name"]],
                        "State": row["state"],
                        "Status": row["status"],
                        "Labels": {"bloodstat.synthetic": SOCKET_LABEL_MARKER, "secret": SOCKET_PAYLOAD_MARKER},
                        "Env": [f"{SOCKET_ENV_MARKER}=1"],
                        "Command": "synthetic-fixture",
                        "Args": [SOCKET_ARG_MARKER],
                    })
                self._json_reply(conn, payload)
                with self._lock:
                    event["status"] = 200
                return

            if kind == "inspect":
                inventory_text = self._read_text(
                    self.ps_file,
                    self.fixed_ps,
                    HOSTILE_PS if mode == "hostile" else DEFAULT_PS,
                )
                if mode == "hostile":
                    inventory_text = HOSTILE_PS
                inventory = parse_inventory_text(inventory_text)
                row = next((item for item in inventory if item["id"] == container_id), None)
                if row is None:
                    self._json_not_found(conn)
                    with self._lock:
                        event["status"] = 404
                    return
                inspect_text = self._read_text(self.inspect_file, self.fixed_inspect, DEFAULT_INSPECT)
                inspect_rows = parse_inspect_text(inspect_text)
                inspect_row = next(
                    (item for item in inspect_rows if item["id"] == container_id or item["raw_id"] == row["raw_id"]),
                    None,
                )
                if inspect_row is None:
                    self._json_not_found(conn)
                    with self._lock:
                        event["status"] = 404
                    return
                state: dict[str, Any] = {"Status": inspect_row["state"] or row["state"]}
                if inspect_row["health"]:
                    state["Health"] = {"Status": inspect_row["health"]}
                body: dict[str, Any] = {
                    "Id": row["id"],
                    "State": state,
                    "Config": {"Env": [f"{SOCKET_ENV_MARKER}=1"]},
                    "Args": [SOCKET_ARG_MARKER],
                    "Labels": {"secret": SOCKET_PAYLOAD_MARKER},
                }
                if inspect_row["restart_count"] is not None:
                    body["RestartCount"] = inspect_row["restart_count"]
                self._json_reply(conn, body)
                with self._lock:
                    event["status"] = 200
                return

            if kind == "stats":
                inventory_text = self._read_text(
                    self.ps_file,
                    self.fixed_ps,
                    HOSTILE_PS if mode == "hostile" else DEFAULT_PS,
                )
                if mode == "hostile":
                    inventory_text = HOSTILE_PS
                inventory = parse_inventory_text(inventory_text)
                row = next((item for item in inventory if item["id"] == container_id), None)
                if row is None or row["state"] != "running":
                    self._json_not_found(conn)
                    with self._lock:
                        event["status"] = 404
                    return
                stats_text = self._read_text(self.stats_file, self.fixed_stats, DEFAULT_STATS)
                stats_rows = parse_stats_text(stats_text)
                stats_row = next(
                    (item for item in stats_rows if item["id"] == container_id or item["raw_id"] == row["raw_id"]),
                    None,
                )
                if stats_row is None:
                    cpu_percent = 1.0
                    usage, limit = 10 * 1048576, 100 * 1048576
                else:
                    cpu_percent = stats_row["cpu_percent"]
                    usage = stats_row["memory_usage_bytes"]
                    limit = stats_row["memory_limit_bytes"]
                with self._lock:
                    sample = self._stats_counts.get(container_id, 0) + 1
                    self._stats_counts[container_id] = sample
                delta_total = int(round(cpu_percent * 100.0))
                delta_system = 20000
                body = {
                    "id": row["id"],
                    "name": SOCKET_PAYLOAD_MARKER,
                    "cpu_stats": {
                        "cpu_usage": {"total_usage": (sample + 1) * delta_total},
                        "system_cpu_usage": (sample + 1) * delta_system,
                        "online_cpus": 2,
                    },
                    "precpu_stats": {
                        "cpu_usage": {"total_usage": sample * delta_total},
                        "system_cpu_usage": sample * delta_system,
                    },
                    "memory_stats": {
                        "usage": usage,
                        "limit": limit,
                        "stats": {"inactive_file": 0, "total_inactive_file": 0},
                    },
                    "labels": {"secret": SOCKET_PAYLOAD_MARKER},
                }
                self._json_reply(conn, body)
                with self._lock:
                    event["status"] = 200
                return

            self._json_not_found(conn)
            with self._lock:
                event["status"] = 404
        except Exception:
            pass
        finally:
            # Decrement before close so a sequential next connection cannot be
            # counted as overlapping with this one.
            with self._lock:
                self._conns.discard(conn)
                if self._active > 0:
                    self._active -= 1
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        listener = self._listener
        self._listener = None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        with self._lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        for worker in list(self._threads):
            if worker.is_alive():
                worker.join(timeout=0.5)
        self._threads.clear()
        try:
            if self.socket_path.exists() or self.socket_path.is_symlink():
                self.socket_path.unlink()
        except OSError:
            pass

    def clear_events(self) -> None:
        with self._lock:
            self._requests.clear()
            self._connections.clear()
            self._max_active = 0
            self._seq = 0
            self._stats_counts.clear()

    def requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._requests]

    def connections(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._connections]

    def request_count(self) -> int:
        with self._lock:
            return len(self._requests)

    def connection_count(self) -> int:
        with self._lock:
            return len(self._connections)

    def max_active_connections(self) -> int:
        with self._lock:
            return self._max_active

    def active_connections(self) -> int:
        with self._lock:
            return self._active

    def targets(self) -> list[str]:
        return [item["target"] for item in self.requests()]

    def wait_for_request(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for item in self.requests():
                if predicate(item):
                    return item
            time.sleep(0.01)
        raise TimeoutError(f"timed out waiting for fixture request; events={self.requests()!r}")


def select_select(*args: Any, **kwargs: Any) -> Any:
    # Small indirection keeps the module import surface minimal and testable.
    import select
    return select.select(*args, **kwargs)


def bwrap_argv(default_socket: Path | str, argv: list[str]) -> list[str]:
    """Wrap argv so /var/run/docker.sock resolves to a synthetic fixture socket."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise AssertionError("bwrap is required to bind the synthetic default Docker socket")
    return [
        bwrap,
        "--unshare-user",
        "--dev-bind", "/", "/",
        "--bind", str(default_socket), "/run/docker.sock",
        "--",
        *[str(item) for item in argv],
    ]


def write_fifo(path: Path) -> Path:
    if path.exists() or path.is_symlink():
        path.unlink()
    os.mkfifo(path)
    return path


if __name__ == "__main__":
    # Tiny standalone fixture self-check over a raw AF_UNIX HTTP request.
    import tempfile

    with tempfile.TemporaryDirectory(prefix="bs-native-fixture-") as tmp:
        root = Path(tmp)
        socket_path = root / "d.sock"
        server = NativeDockerServer(socket_path, fixed_ps=N3_PS, fixed_stats=N3_STATS, fixed_inspect=N3_INSPECT)
        server.start()
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(socket_path))
            client.sendall(b"GET /version HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            response = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                response += chunk
            client.close()
            assert b"1.56" in response, response
            assert server.targets() == ["/version"], server.targets()
            assert server.max_active_connections() == 1
        finally:
            server.close()
        assert not socket_path.exists()
    print("ok: native_docker_fixture self-check passed")
