#!/usr/bin/env python3
"""Targeted tests for native/legacy Docker activity evidence in measure_performance.

These tests exercise only temporary Unix sockets, synthetic fixtures and
sanitized activity records. They never contact a real Docker daemon.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO = Path(__file__).resolve().parent.parent


def load_measure_module():
    path = REPO / "scripts" / "measure_performance.py"
    spec = importlib.util.spec_from_file_location("measure_performance_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mp = load_measure_module()


def unix_http(path: Path, raw_request: bytes, timeout: float = 2.0) -> bytes:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(str(path))
    try:
        sock.sendall(raw_request)
        chunks = bytearray()
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.extend(data)
            if len(chunks) > 1_048_576 + 65_536:
                break
        return bytes(chunks)
    finally:
        sock.close()


def get(path: Path, target: str) -> tuple[int, bytes]:
    response = unix_http(
        path,
        f"GET {target} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode(),
    )
    head, _, body = response.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, body


def wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class ObservingRelayFixtureTests(unittest.TestCase):
    def test_fixture_relay_serves_valid_advancing_responses_and_rejects_off_traffic(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsrelay-") as tmp:
            sock_path = Path(tmp) / "docker.sock"
            relay = mp.ObservingUnixRelay(sock_path, mode="fixture", fixture=mp.FixtureProfile())
            relay.start()
            try:
                status, body = get(sock_path, "/containers/json?all=1")
                self.assertEqual(status, 200)
                inventory = json.loads(body)
                self.assertGreaterEqual(len(inventory), 1)
                self.assertTrue(any(item.get("State") == "running" for item in inventory))
                first_id = inventory[0]["Id"]
                self.assertEqual(len(first_id), 64)

                status, body = get(
                    sock_path,
                    f"/containers/{first_id}/stats?stream=false&one-shot=true",
                )
                self.assertEqual(status, 200)
                stats = json.loads(body)
                self.assertIn("cpu_stats", stats)
                self.assertIn("memory_stats", stats)

                status, body = get(sock_path, f"/containers/{first_id}/json")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["Id"], first_id)

                # Rejected off traffic: arbitrary path, query injection and non-GET.
                bad_status, _ = get(sock_path, "/secret-marker-target")
                self.assertEqual(bad_status, 404)
                post_status_body = unix_http(
                    sock_path,
                    b"POST /containers/json?all=1 HTTP/1.1\r\nHost: x\r\n\r\n",
                )
                self.assertTrue(post_status_body.startswith(b"HTTP/1.1 405"))

                # A connect-only peer must be recorded too.
                bare = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                bare.connect(str(sock_path))
                bare.close()

                self.assertTrue(
                    wait_for(
                        lambda: any(
                            e["phase"] == "idle" and e["type"] == "connect_only"
                            for e in relay.export_events(root_pid=os.getpid())
                        )
                    )
                )
                events = relay.export_events(root_pid=os.getpid())
                serialized = json.dumps(events, sort_keys=True)
                self.assertNotIn("secret-marker-target", serialized)
                self.assertNotIn("fixture-alpha", serialized)
                self.assertNotIn("fixture-beta", serialized)

                accepted = [
                    e for e in events
                    if e["phase"] == "idle" and e["accepted"]
                    and e["peer_attribution"] == "same_measured_process"
                ]
                kinds = [e["kind"] for e in accepted]
                self.assertGreaterEqual(kinds.count("inventory"), 1)
                self.assertGreaterEqual(kinds.count("stats"), 1)
                self.assertGreaterEqual(kinds.count("inspect"), 1)
                rejected = [e for e in events if e["phase"] == "idle" and e["rejected"]]
                self.assertGreaterEqual(len(rejected), 2)
            finally:
                relay.close()

    def test_upstream_resolver_does_not_redirect_remote_or_ambiguous_contexts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsresolve-") as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            self.assertIsNone(
                mp.resolve_harness_docker_upstream({"DOCKER_HOST": "tcp://127.0.0.1:2375"})
            )
            self.assertIsNone(
                mp.resolve_harness_docker_upstream({"DOCKER_CONTEXT": "prod"})
            )
            (home / ".docker").mkdir()
            (home / ".docker" / "config.json").write_text("{}", encoding="utf-8")
            self.assertIsNone(mp.resolve_harness_docker_upstream({"HOME": str(home)}))
            self.assertEqual(
                mp.resolve_harness_docker_upstream({"DOCKER_HOST": "unix:///run/docker.sock"}),
                Path("/run/docker.sock"),
            )
            self.assertEqual(
                mp.resolve_harness_docker_upstream({"DOCKER_CONTEXT": "default"}),
                Path("/var/run/docker.sock"),
            )

    def test_proxy_relay_forwards_get_and_blocks_mutations(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsproxy-") as tmp:
            root = Path(tmp)
            upstream_path = root / "upstream.sock"
            proxy_path = root / "proxy.sock"
            upstream_hits: list[bytes] = []
            stop = threading.Event()
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(upstream_path))
            listener.listen(4)
            listener.settimeout(0.05)

            def upstream() -> None:
                while not stop.is_set():
                    try:
                        conn, _ = listener.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with conn:
                        conn.settimeout(0.5)
                        data = b""
                        while b"\r\n\r\n" not in data and len(data) < 65536:
                            chunk = conn.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                        upstream_hits.append(data)
                        if b"/stats?" in data:
                            body = b'{"cpu_stats":{"cpu_usage":{"total_usage":1}},"memory_stats":{"usage":1}}'
                        elif data.startswith(b"GET ") and data.split(b" ")[1].endswith(b"/json"):
                            body = b'{"Id":"' + b"a" * 64 + b'"}'
                        else:
                            body = b'[{"Id":"' + b"a" * 64 + b'","Names":["/upstream"],"State":"running","Status":"Up 1 second"}]'
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                            + body
                        )

            thread = threading.Thread(target=upstream, daemon=True)
            thread.start()
            relay = mp.ObservingUnixRelay(
                proxy_path, mode="proxy", upstream_path=upstream_path
            )
            relay.start()
            try:
                container_id = "a" * 64
                status, body = get(proxy_path, "/containers/json?all=1")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)[0]["Names"], ["/upstream"])
                stats_status, stats_body = get(
                    proxy_path,
                    f"/containers/{container_id}/stats?stream=false&one-shot=true",
                )
                self.assertEqual(stats_status, 200)
                self.assertIn("cpu_stats", json.loads(stats_body))
                inspect_status, inspect_body = get(
                    proxy_path, f"/containers/{container_id}/json"
                )
                self.assertEqual(inspect_status, 200)
                self.assertEqual(json.loads(inspect_body)["Id"], container_id)
                post = unix_http(
                    proxy_path,
                    b"POST /containers/abc/json HTTP/1.1\r\nHost: x\r\n\r\n",
                )
                self.assertTrue(post.startswith(b"HTTP/1.1 405"))
                unknown_status, _ = get(proxy_path, "/secret-unvalidated-target")
                self.assertEqual(unknown_status, 404)
                self.assertEqual(len(upstream_hits), 3)
                for hit in upstream_hits:
                    self.assertIn(b"Connection: close", hit)
                events = relay.export_events(root_pid=os.getpid())
                inventory = [e for e in events if e["kind"] == "inventory" and e["accepted"]]
                self.assertEqual(len(inventory), 1)
                self.assertEqual(inventory[0]["inventory_count"], 1)
                self.assertEqual(inventory[0]["running_count"], 1)
                self.assertTrue(
                    any(
                        e["kind"] == "stats" and e["forwarded"] and e["accepted"]
                        for e in events
                    )
                )
                self.assertTrue(
                    any(
                        e["kind"] == "inspect" and e["forwarded"] and e["accepted"]
                        for e in events
                    )
                )
                self.assertTrue(any(e["kind"] == "unknown" and e["rejected"] for e in events))
                serialized = json.dumps(events, sort_keys=True)
                self.assertNotIn("upstream.sock", serialized)
                self.assertNotIn("/upstream", serialized)
                self.assertNotIn(container_id, serialized)
            finally:
                relay.close()
                stop.set()
                listener.close()
                thread.join(timeout=1.0)

    def test_upstream_resolver_requires_explicit_validated_endpoint(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsresolve2-") as tmp:
            home = Path(tmp) / "home"
            (home / ".docker").mkdir(parents=True)
            (home / ".docker" / "config.json").write_text("{}", encoding="utf-8")
            rejected = [
                {},
                {"HOME": str(home)},
                {"HOME": str(home), "DOCKER_CONFIG": str(home / ".docker")},
                {"DOCKER_HOST": " unix:///run/docker.sock"},
                {"DOCKER_HOST": "unix:///run/docker.sock "},
                {"DOCKER_HOST": "unix://"},
                {"DOCKER_HOST": "unix:///"},
                {"DOCKER_HOST": "unix:////run/docker.sock"},
                {"DOCKER_HOST": "unix:///run//docker.sock"},
                {"DOCKER_HOST": "unix:///run/../run/docker.sock"},
                {"DOCKER_HOST": "unix:///run/docker.sock/"},
                {"DOCKER_HOST": "unix:/run/docker.sock"},
                {"DOCKER_HOST": "tcp://127.0.0.1:2375"},
                {"DOCKER_HOST": ""},
                {"DOCKER_CONTEXT": " default"},
                {"DOCKER_CONTEXT": "default "},
                {"DOCKER_CONTEXT": "prod"},
                {"DOCKER_CONTEXT": ""},
                {"DOCKER_HOST": "tcp://127.0.0.1:2375", "DOCKER_CONTEXT": "default"},
                {"DOCKER_HOST": "unix:///" + "a" * 120},
            ]
            for env in rejected:
                with self.subTest(env=env):
                    self.assertIsNone(mp.resolve_harness_docker_upstream(env))
            self.assertEqual(
                mp.resolve_harness_docker_upstream({"DOCKER_HOST": "unix:///run/docker.sock"}),
                Path("/run/docker.sock"),
            )
            self.assertEqual(
                mp.resolve_harness_docker_upstream({"DOCKER_CONTEXT": "default"}),
                Path("/var/run/docker.sock"),
            )

    def test_observer_setup_legacy_direct_and_native_proxy_explicit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bssetup-") as tmp:
            root = Path(tmp)
            env = {
                "PATH": "/usr/bin",
                "HOME": str(root / "isolated-home"),
                "DOCKER_HOST": "unix:///run/docker.sock",
            }
            relay, measured, probe = mp._setup_docker_observer(
                root, env, "auto", None
            )
            self.assertIsNone(relay)
            self.assertIs(measured, env)
            self.assertIs(probe, env)
            self.assertEqual(measured["DOCKER_HOST"], "unix:///run/docker.sock")

            # The off-mode trap remains available without opening a proxy.
            off_relay, off_measured, off_probe = mp._setup_docker_observer(
                root, env, "off", None
            )
            try:
                self.assertIsNotNone(off_relay)
                assert off_relay is not None
                self.assertEqual(off_relay.kind, "trap")
                self.assertNotEqual(off_measured.get("DOCKER_HOST"), env["DOCKER_HOST"])
                self.assertEqual(off_measured.get("DOCKER_HOST"), off_probe.get("DOCKER_HOST"))
            finally:
                if off_relay is not None:
                    off_relay.close()

            # Explicit opt-in still fails closed without a trusted explicit endpoint.
            implicit_env = {"PATH": "/usr/bin", "HOME": str(root / "isolated-home")}
            relay_fail, measured_fail, probe_fail = mp._setup_docker_observer(
                root, implicit_env, "auto", None, native_docker_observer=True
            )
            self.assertIsNone(relay_fail)
            self.assertIs(measured_fail, implicit_env)
            self.assertIs(probe_fail, implicit_env)
            self.assertNotIn("DOCKER_HOST", measured_fail)

            # Explicit opt-in + validated unix path routes only the measured env.
            relay_proxy, measured_proxy, probe_proxy = mp._setup_docker_observer(
                root, env, "auto", None, native_docker_observer=True
            )
            try:
                self.assertIsNotNone(relay_proxy)
                assert relay_proxy is not None
                self.assertEqual(relay_proxy.kind, "proxy")
                self.assertTrue(
                    str(measured_proxy.get("DOCKER_HOST", "")).startswith("unix://")
                )
                self.assertNotEqual(measured_proxy.get("DOCKER_HOST"), env["DOCKER_HOST"])
                self.assertIs(probe_proxy, env)
            finally:
                if relay_proxy is not None:
                    relay_proxy.close()

    def test_proxy_rebuilds_fixed_get_headers_and_rejects_ping(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsheaders-") as tmp:
            root = Path(tmp)
            upstream_path = root / "upstream.sock"
            proxy_path = root / "proxy.sock"
            upstream_hits: list[bytes] = []
            stop = threading.Event()
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(upstream_path))
            listener.listen(4)
            listener.settimeout(0.05)

            def upstream() -> None:
                while not stop.is_set():
                    try:
                        conn, _ = listener.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with conn:
                        conn.settimeout(0.5)
                        data = b""
                        while b"\r\n\r\n" not in data and len(data) < 65536:
                            chunk = conn.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                        upstream_hits.append(data)
                        body = b"[]"
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                            + body
                        )

            thread = threading.Thread(target=upstream, daemon=True)
            thread.start()
            relay = mp.ObservingUnixRelay(
                proxy_path, mode="proxy", upstream_path=upstream_path
            )
            relay.start()
            try:
                response = unix_http(
                    proxy_path,
                    b"GET /containers/json?all=1 HTTP/1.1\r\n"
                    b"Host: attacker.invalid\r\n"
                    b"User-Agent: secret-agent\r\n"
                    b"X-Secret: secret-header-value\r\n"
                    b"Cookie: secret-cookie\r\n"
                    b"Connection: keep-alive\r\n\r\n",
                )
                self.assertTrue(response.startswith(b"HTTP/1.1 200"))
                self.assertEqual(len(upstream_hits), 1)
                self.assertEqual(
                    upstream_hits[0],
                    b"GET /containers/json?all=1 HTTP/1.1\r\n"
                    b"Host: localhost\r\n"
                    b"Accept: application/json\r\n"
                    b"Accept-Encoding: identity\r\n"
                    b"Connection: close\r\n\r\n",
                )
                serialized = upstream_hits[0].decode("latin-1")
                self.assertNotIn("secret", serialized)
                self.assertNotIn("attacker", serialized)

                head_ping = unix_http(
                    proxy_path,
                    b"HEAD /_ping HTTP/1.1\r\nHost: x\r\n\r\n",
                )
                self.assertTrue(head_ping.startswith(b"HTTP/1.1 405"))
                get_ping = unix_http(
                    proxy_path,
                    b"GET /_ping HTTP/1.1\r\nHost: x\r\n\r\n",
                )
                self.assertTrue(get_ping.startswith(b"HTTP/1.1 404"))
                legacy_stats = unix_http(
                    proxy_path,
                    b"GET /containers/" + b"a" * 64 + b"/stats?stream=false HTTP/1.1\r\n"
                    b"Host: x\r\n\r\n",
                )
                self.assertTrue(legacy_stats.startswith(b"HTTP/1.1 404"))
                self.assertEqual(len(upstream_hits), 1)
                events = relay.export_events(root_pid=os.getpid())
                self.assertTrue(any(e["kind"] == "ping" and e["rejected"] for e in events))
                self.assertTrue(
                    any(
                        e["kind"] in ("stats", "unknown") and e["rejected"]
                        for e in events
                    )
                )
            finally:
                relay.close()
                stop.set()
                listener.close()
                thread.join(timeout=1.0)

    def test_evicted_negative_flags_still_reject_evaluator(self) -> None:
        probe = {
            "source_status": "ok",
            "returncode": 0,
            "timed_out": False,
            "container_count": 2,
            "running_container_count": 1,
            "workload_nonempty": True,
        }
        with tempfile.TemporaryDirectory(prefix="bsretain-") as tmp:
            sock_path = Path(tmp) / "docker.sock"
            relay = mp.ObservingUnixRelay(sock_path, mode="fixture", max_events=6)
            relay.start()
            try:
                # Fill the entire bounded deque with negative flags, putting a
                # single connect-only probe first so it is the flag evicted by
                # the first subsequent valid GET.
                bare = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                bare.connect(str(sock_path))
                bare.close()

                def connect_only_recorded() -> bool:
                    with relay._lock:
                        return any(
                            event.get("kind") == "connect_only"
                            or event.get("type") == "connect_only"
                            for event in relay._events
                        )

                self.assertTrue(
                    wait_for(connect_only_recorded),
                    "connect-only probe was not recorded before subsequent requests",
                )
                for _ in range(2):
                    status, _ = get(sock_path, "/secret-rejected-target")
                    self.assertEqual(status, 404)
                for _ in range(2):
                    malformed = unix_http(sock_path, b"BROKEN-REQUEST\r\n\r\n")
                    self.assertTrue(malformed.startswith(b"HTTP/1.1 400"))
                status, _ = get(sock_path, "/secret-rejected-target-2")
                self.assertEqual(status, 404)
                with relay._lock:
                    self.assertEqual(len(relay._events), 6)

                # Now drive valid GETs through the relay so the evicted
                # connect-only evidence is no longer in the deque.
                for _ in range(4):
                    status, _ = get(sock_path, "/containers/json?all=1")
                    self.assertEqual(status, 200)
                    status, _ = get(
                        sock_path,
                        f"/containers/{mp.FIXTURE_RUNNING_ID}/stats?stream=false&one-shot=true",
                    )
                    self.assertEqual(status, 200)
                    status, _ = get(
                        sock_path,
                        f"/containers/{mp.FIXTURE_RUNNING_ID}/json",
                    )
                    self.assertEqual(status, 200)
                    time.sleep(0.001)
                with relay._lock:
                    self.assertEqual(len(relay._events), 6)
                    self.assertTrue(
                        all(
                            event.get("kind") != "connect_only"
                            for event in relay._events
                        )
                    )
                self.assertGreaterEqual(relay.dropped_flag_events, 1)

                events = relay.export_events(
                    root_pid=os.getpid(),
                    root_starttime_ticks=int(
                        mp.read_proc_info(os.getpid())["starttime_ticks"]
                    ),
                )
                self.assertLessEqual(len(events), 6)
                result = mp.evaluate_docker_activity(
                    "auto",
                    probe=probe,
                    events=events,
                    observed_docker_child=False,
                    observed_helpers=[],
                    root_pid=os.getpid(),
                    observer_kind="fixture",
                )
                self.assertFalse(result["complete"], result)
                self.assertIn(
                    "native_off_target_or_rejected_requests", result["reasons"]
                )
                self.assertGreater(result["interactive"]["connect_only_events"], 0)
                self.assertEqual(
                    result["evidence_drops"]["retained_by_phase"]["idle"][
                        "connect_only"
                    ],
                    1,
                )
                self.assertGreaterEqual(
                    result["evidence_drops"]["dropped_flag_events"], 1
                )
            finally:
                relay.close()

    def test_evicted_malformed_flag_is_retained_for_evaluator(self) -> None:
        probe = {
            "source_status": "ok",
            "returncode": 0,
            "timed_out": False,
            "container_count": 2,
            "running_container_count": 1,
            "workload_nonempty": True,
        }
        with tempfile.TemporaryDirectory(prefix="bsretain-malformed-") as tmp:
            sock_path = Path(tmp) / "docker.sock"
            relay = mp.ObservingUnixRelay(sock_path, mode="fixture", max_events=6)
            relay.start()
            try:
                malformed = unix_http(sock_path, b"BROKEN-REQUEST\r\n\r\n")
                self.assertTrue(malformed.startswith(b"HTTP/1.1 400"))
                for _ in range(5):
                    status, _ = get(sock_path, "/secret-rejected-target")
                    self.assertEqual(status, 404)
                for _ in range(4):
                    status, _ = get(sock_path, "/containers/json?all=1")
                    self.assertEqual(status, 200)
                    time.sleep(0.001)
                with relay._lock:
                    self.assertTrue(
                        all(
                            event.get("kind") != "malformed"
                            for event in relay._events
                        )
                    )
                events = relay.export_events(
                    root_pid=os.getpid(),
                    root_starttime_ticks=int(
                        mp.read_proc_info(os.getpid())["starttime_ticks"]
                    ),
                )
                result = mp.evaluate_docker_activity(
                    "auto",
                    probe=probe,
                    events=events,
                    observed_docker_child=False,
                    observed_helpers=[],
                    root_pid=os.getpid(),
                    observer_kind="fixture",
                )
                self.assertFalse(result["complete"], result)
                self.assertEqual(
                    result["evidence_drops"]["retained_by_phase"]["idle"][
                        "malformed"
                    ],
                    1,
                )
                retained_malformed = [
                    event
                    for event in result["interactive"]["events"]
                    if event.get("retained_evidence")
                    and event.get("retained_category") == "malformed"
                ]
                self.assertTrue(retained_malformed)
                self.assertTrue(retained_malformed[0]["off_target"])
            finally:
                relay.close()

    def test_long_run_successes_survive_ordinary_roll_and_report_drops(self) -> None:
        probe = {
            "source_status": "ok",
            "returncode": 0,
            "timed_out": False,
            "container_count": 2,
            "running_container_count": 1,
            "workload_nonempty": True,
        }
        with tempfile.TemporaryDirectory(prefix="bsretain-ok-") as tmp:
            sock_path = Path(tmp) / "docker.sock"
            relay = mp.ObservingUnixRelay(sock_path, mode="fixture", max_events=6)
            relay.start()
            try:
                for _ in range(12):
                    status, _ = get(sock_path, "/containers/json?all=1")
                    self.assertEqual(status, 200)
                    status, _ = get(
                        sock_path,
                        f"/containers/{mp.FIXTURE_RUNNING_ID}/stats?stream=false&one-shot=true",
                    )
                    self.assertEqual(status, 200)
                    status, _ = get(
                        sock_path,
                        f"/containers/{mp.FIXTURE_RUNNING_ID}/json",
                    )
                    self.assertEqual(status, 200)
                    time.sleep(0.001)
                self.assertGreater(relay.dropped_events, 0)
                events = relay.export_events(
                    root_pid=os.getpid(),
                    root_starttime_ticks=int(
                        mp.read_proc_info(os.getpid())["starttime_ticks"]
                    ),
                )
                self.assertLessEqual(len(events), 6)
                result = mp.evaluate_docker_activity(
                    "auto",
                    probe=probe,
                    events=events,
                    observed_docker_child=False,
                    observed_helpers=[],
                    root_pid=os.getpid(),
                    observer_kind="fixture",
                )
                self.assertTrue(result["complete"], result)
                self.assertGreaterEqual(
                    result["evidence_drops"]["dropped_events"], 1
                )
            finally:
                relay.close()

    def test_evicted_flags_are_retained_per_phase(self) -> None:
        probe = {
            "source_status": "ok",
            "returncode": 0,
            "timed_out": False,
            "container_count": 2,
            "running_container_count": 1,
            "workload_nonempty": True,
        }
        with tempfile.TemporaryDirectory(prefix="bsretain-phase-") as tmp:
            sock_path = Path(tmp) / "docker.sock"
            relay = mp.ObservingUnixRelay(sock_path, mode="fixture", max_events=2)
            relay.start()
            try:
                relay.begin_phase("probe")
                status, _ = get(sock_path, "/containers/json?all=1")
                self.assertEqual(status, 200)
                status, _ = get(sock_path, "/secret-probe-target")
                self.assertEqual(status, 404)
                relay.begin_phase("idle")
                for _ in range(4):
                    status, _ = get(sock_path, "/containers/json?all=1")
                    self.assertEqual(status, 200)
                    status, _ = get(sock_path, "/secret-idle-target")
                    self.assertEqual(status, 404)
                    time.sleep(0.001)
                    status, _ = get(sock_path, "/containers/json?all=1")
                    self.assertEqual(status, 200)
                    status, _ = get(sock_path, "/secret-idle-target-2")
                    self.assertEqual(status, 404)
                    time.sleep(0.001)
                    status, _ = get(sock_path, "/containers/json?all=1")
                    self.assertEqual(status, 200)
                    time.sleep(0.001)
                events = relay.export_events(
                    root_pid=os.getpid(),
                    root_starttime_ticks=int(
                        mp.read_proc_info(os.getpid())["starttime_ticks"]
                    ),
                )
                # Probe-phase rejection stays attached to probe, while idle's
                # evicted rejection keeps blocking the idle evaluation.
                retained = list(getattr(events, "retained_events", []))
                retained_by_phase = {event["phase"] for event in retained}
                self.assertIn("probe", retained_by_phase)
                self.assertIn("idle", retained_by_phase)
                result = mp.evaluate_docker_activity(
                    "auto",
                    probe=probe,
                    events=events,
                    observed_docker_child=False,
                    observed_helpers=[],
                    root_pid=os.getpid(),
                    observer_kind="fixture",
                )
                self.assertFalse(result["complete"], result)
                self.assertIn(
                    "native_off_target_or_rejected_requests", result["reasons"]
                )
            finally:
                relay.close()

    def test_off_traffic_eviction_is_reported_and_retained(self) -> None:
        off_probe = {
            "source_status": "disabled",
            "returncode": 0,
            "timed_out": False,
            "container_count": 0,
            "running_container_count": 0,
            "workload_nonempty": False,
        }
        with tempfile.TemporaryDirectory(prefix="bsretain-off-") as tmp:
            sock_path = Path(tmp) / "docker.sock"
            relay = mp.ObservingUnixRelay(sock_path, mode="trap", max_events=2)
            relay.start()
            try:
                for index in range(5):
                    status, _ = get(sock_path, f"/off-traffic-{index}")
                    self.assertEqual(status, 403)
                events = relay.export_events(
                    root_pid=os.getpid(),
                    root_starttime_ticks=int(
                        mp.read_proc_info(os.getpid())["starttime_ticks"]
                    ),
                )
                retained = list(getattr(events, "retained_events", []))
                self.assertTrue(retained)
                self.assertTrue(all(event.get("off_target") for event in retained))
                result = mp.evaluate_docker_activity(
                    "off",
                    probe=off_probe,
                    events=events,
                    observed_docker_child=False,
                    observed_helpers=[],
                    root_pid=os.getpid(),
                    observer_kind="trap",
                )
                self.assertFalse(result["complete"], result)
                self.assertIn("off_mode_docker_socket_traffic", result["reasons"])
                self.assertGreaterEqual(
                    result["evidence_drops"]["dropped_flag_events"], 1
                )
            finally:
                relay.close()

    def test_dropped_measured_flag_fails_closed_despite_other_peer_representatives(self) -> None:
        probe = {
            "source_status": "ok",
            "returncode": 0,
            "timed_out": False,
            "container_count": 2,
            "running_container_count": 1,
            "workload_nonempty": True,
        }
        root_starttime = int(mp.read_proc_info(os.getpid())["starttime_ticks"])

        def flag_with_chain(chain: list[list[int]]) -> dict[str, Any]:
            event = accepted_event("unknown", 0.01, phase="idle", rejected=True)
            event.update({
                "type": "request",
                "method_get": False,
                "strict_target": False,
                "allowed": False,
                "forwarded": False,
                "accepted": False,
                "response_valid": False,
                "_peer_chain": chain,
                "_peer_pid": chain[0][0],
                "upstream_error": None,
            })
            return event

        with tempfile.TemporaryDirectory(prefix="bsretain-peers-") as tmp:
            sock_path = Path(tmp) / "docker.sock"
            relay = mp.ObservingUnixRelay(sock_path, mode="fixture", max_events=1)
            relay.start()
            try:
                relay.begin_phase("idle")
                # Eight distinct other peer chains fill every retained flag
                # representative slot for this phase/category.
                for index in range(8):
                    relay._record(
                        flag_with_chain([[900000 + index, index + 1]])
                    )
                # The measured candidate's bad request is the ninth flag and
                # is evicted by the first valid GET without a representative.
                relay._record(
                    flag_with_chain([[os.getpid(), root_starttime]])
                )
                status, _ = get(sock_path, "/containers/json?all=1")
                self.assertEqual(status, 200)
                with relay._lock:
                    relay.max_events = 6
                for _ in range(4):
                    status, _ = get(sock_path, "/containers/json?all=1")
                    self.assertEqual(status, 200)
                    status, _ = get(
                        sock_path,
                        f"/containers/{mp.FIXTURE_RUNNING_ID}/stats?stream=false&one-shot=true",
                    )
                    self.assertEqual(status, 200)
                    status, _ = get(
                        sock_path,
                        f"/containers/{mp.FIXTURE_RUNNING_ID}/json",
                    )
                    self.assertEqual(status, 200)
                    time.sleep(0.001)
                self.assertGreaterEqual(relay.dropped_flag_events, 9)
                events = relay.export_events(
                    root_pid=os.getpid(),
                    root_starttime_ticks=root_starttime,
                )
                self.assertEqual(
                    events.evidence_drops["dropped_flag_events"],
                    relay.dropped_flag_events,
                )
                self.assertTrue(events.retained_events)
                self.assertTrue(
                    all(
                        event["peer_attribution"] == "other"
                        for event in events.retained_events
                    )
                )
                result = mp.evaluate_docker_activity(
                    "auto",
                    probe=probe,
                    events=events,
                    observed_docker_child=False,
                    observed_helpers=[],
                    root_pid=os.getpid(),
                    observer_kind="fixture",
                )
                self.assertFalse(result["complete"], result)
                self.assertIn("dropped_flag_evidence", result["reasons"])
            finally:
                relay.close()

    def test_relay_bounds_events_digest_cache_and_workers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsbounds-") as tmp:
            sock_path = Path(tmp) / "docker.sock"
            relay = mp.ObservingUnixRelay(
                sock_path,
                mode="fixture",
                max_events=6,
                max_digest_entries=4,
                max_workers=2,
            )
            relay.start()
            lingering: list[socket.socket] = []
            try:
                bad_status, _ = get(sock_path, "/rejected-first")
                self.assertEqual(bad_status, 404)
                for _ in range(20):
                    status, _ = get(sock_path, "/containers/json?all=1")
                    self.assertEqual(status, 200)
                self.assertLessEqual(len(relay._events), 6)
                self.assertGreater(relay.dropped_events, 0)
                events = relay.export_events(
                    root_pid=os.getpid(),
                    root_starttime_ticks=int(
                        mp.read_proc_info(os.getpid())["starttime_ticks"]
                    ),
                )
                self.assertLessEqual(len(events), 6)
                self.assertTrue(any(e["rejected"] for e in events))
                self.assertTrue(
                    any(
                        e["accepted"] and e["peer_attribution"] == "same_measured_process"
                        for e in events
                    )
                )
                wrong_start = relay.export_events(
                    root_pid=os.getpid(),
                    root_starttime_ticks=-1,
                )
                self.assertTrue(
                    all(e["peer_attribution"] == "other" for e in wrong_start)
                )

                for index in range(20):
                    ident = f"{index:064x}"
                    relay._remember_digest("stats", ident, b"digest")
                self.assertLessEqual(len(relay._digest_cache), 4)
                self.assertFalse(
                    any("f" * 64 in key for key in relay._digest_cache)
                )

                for _ in range(8):
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock.connect(str(sock_path))
                    lingering.append(sock)
                time.sleep(0.05)
                with relay._lock:
                    self.assertLessEqual(len(relay._workers), 2)
            finally:
                for sock in lingering:
                    try:
                        sock.close()
                    except OSError:
                        pass
                relay.close()

    def test_attribution_requires_matching_starttime(self) -> None:
        chain = [[111, 555], [222, 444]]
        self.assertEqual(
            mp._peer_attribution(chain, 111, 555), "same_measured_process"
        )
        self.assertEqual(mp._peer_attribution(chain, 111, 556), "other")
        self.assertEqual(
            mp._peer_attribution([[222, 444], [111, 555]], 111, 555),
            "measured_descendant",
        )
        self.assertEqual(
            mp._peer_attribution([[222, 444], [111, 555]], 111, 999), "other"
        )
        self.assertEqual(
            mp._peer_attribution(chain, 111, None), "same_measured_process"
        )
        self.assertEqual(mp._peer_attribution([], 111, 555), "unattributed")

    def test_native_observer_flag_is_harness_only_and_documented(self) -> None:
        default_args = mp.parse_args([])
        self.assertFalse(default_args.native_docker_observer)
        opt_in = mp.parse_args(["--native-docker-observer"])
        self.assertTrue(opt_in.native_docker_observer)
        candidate_args = mp.candidate_argv(Path("/tmp/candidate"), "auto", None)
        self.assertNotIn("--native-docker-observer", candidate_args)
        help_result = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "measure_performance.py"), "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=10.0,
        )
        self.assertEqual(help_result.returncode, 0)
        help_flat = " ".join(help_result.stdout.split())
        self.assertIn("--native-docker-observer", help_result.stdout)
        self.assertIn("never passed to the candidate", help_flat)
        self.assertIn("legacy", help_result.stdout.lower())


def accepted_event(
    kind: str,
    elapsed: float,
    *,
    peer: str = "same_measured_process",
    inventory_count: int | None = None,
    running_count: int | None = None,
    phase: str = "idle",
    rejected: bool = False,
    connect_only: bool = False,
) -> dict[str, Any]:
    return {
        "phase": phase,
        "index": 0,
        "elapsed_s": elapsed,
        "type": "connect_only" if connect_only else ("request" if not rejected else "rejected"),
        "kind": "connect_only" if connect_only else kind,
        "method_get": not rejected,
        "strict_target": not rejected,
        "allowed": not rejected,
        "forwarded": False,
        "rejected": rejected,
        "off_target": rejected,
        "status": None if rejected or connect_only else 200,
        "response_valid": not rejected and not connect_only,
        "accepted": not rejected and not connect_only,
        "response_changed": not rejected and not connect_only,
        "inventory_count": inventory_count,
        "running_count": running_count,
        "peer_attribution": peer,
    }


def native_events(
    count: int = 2,
    *,
    start: float = 0.0,
    step: float = 0.2,
    phase: str = "idle",
    running_count: int = 1,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i in range(count):
        t = start + i * step
        out.append(
            accepted_event(
                "inventory",
                t,
                inventory_count=2,
                running_count=running_count,
                phase=phase,
            )
        )
        out.append(accepted_event("stats", t + 0.01, phase=phase))
        out.append(accepted_event("inspect", t + 0.02, phase=phase))
    return out


class ActivityEvaluationTests(unittest.TestCase):
    def base_probe(self) -> dict[str, Any]:
        return {
            "source_status": "ok",
            "returncode": 0,
            "timed_out": False,
            "container_count": 2,
            "running_container_count": 1,
            "workload_nonempty": True,
        }

    def test_accepts_advancing_childless_same_process_evidence(self) -> None:
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=native_events(),
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="proxy",
        )
        self.assertTrue(result["complete"], result)
        self.assertEqual(result["transport"], "native_socket")
        self.assertTrue(result["interactive"]["inventory_advancing"])
        self.assertTrue(result["interactive"]["stats_advancing"])
        self.assertTrue(result["interactive"]["inspect_advancing"])
        self.assertTrue(result["interactive"]["workload_nonempty"])

    def test_accepts_legacy_cli_helper_with_nonempty_probe(self) -> None:
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=[],
            observed_docker_child=True,
            observed_helpers=["docker"],
            root_pid=1234,
            observer_kind="proxy",
        )
        self.assertTrue(result["complete"], result)
        self.assertEqual(result["transport"], "legacy_cli")
        self.assertTrue(result["legacy_cli"]["child_observed"])

    def test_accepts_legacy_descendant_requests_when_child_sampling_misses(self) -> None:
        events = [
            accepted_event("inventory", 0.1, peer="measured_descendant", inventory_count=2, running_count=1)
        ]
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=events,
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="proxy",
        )
        self.assertTrue(result["complete"], result)
        self.assertEqual(result["transport"], "legacy_cli")
        self.assertTrue(result["legacy_cli"]["interactive_evidence"])

    def test_rejects_standalone_probe_without_interactive_requests(self) -> None:
        probe_events = native_events(count=1, phase="probe")
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=probe_events,
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="proxy",
        )
        self.assertFalse(result["complete"])
        self.assertIn("missing_interactive_docker_activity", result["reasons"])

    def test_rejects_connect_only_activity(self) -> None:
        events = [accepted_event("connect_only", 0.1, connect_only=True)]
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=events,
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="proxy",
        )
        self.assertFalse(result["complete"])
        self.assertIn("connect_only_activity_no_valid_requests", result["reasons"])

    def test_rejects_empty_or_stopped_only_workload(self) -> None:
        for running in (0,):
            events = native_events()
            for event in events:
                if event["kind"] == "inventory":
                    event["inventory_count"] = 1
                    event["running_count"] = running
            result = mp.evaluate_docker_activity(
                "auto",
                probe=self.base_probe(),
                events=events,
                observed_docker_child=False,
                observed_helpers=[],
                root_pid=1234,
                observer_kind="proxy",
            )
            self.assertFalse(result["complete"])
            self.assertIn("workload_empty_or_no_running_containers", result["reasons"])

        empty_probe = self.base_probe()
        empty_probe.update(container_count=0, running_container_count=0, workload_nonempty=False)
        result = mp.evaluate_docker_activity(
            "auto",
            probe=empty_probe,
            events=native_events(count=1, running_count=0),
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="proxy",
        )
        self.assertIn("workload_empty_or_no_running_containers", result["reasons"])

    def test_rejects_frozen_observations_and_non_advancing_requests(self) -> None:
        # Only one observation of each kind: timestamps cannot advance.
        single = native_events(count=1)
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=single,
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="proxy",
        )
        self.assertFalse(result["complete"])
        self.assertIn("native_inventory_observations_not_advancing", result["reasons"])

        # Repeated requests but frozen UI must be rejected when screen evidence
        # is supplied for a synthetic fixture.
        frozen_screen = {
            "snapshots": 5,
            "distinct_text_states": 1,
            "fixture_token_seen": True,
        }
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=native_events(),
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="fixture",
            screen_evidence=frozen_screen,
            fixture_tokens=("fixture-alpha",),
        )
        self.assertFalse(result["complete"])
        self.assertIn("frozen_interactive_screen", result["reasons"])

        advancing_screen = {
            "snapshots": 5,
            "distinct_text_states": 3,
            "fixture_token_seen": True,
        }
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=native_events(),
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="fixture",
            screen_evidence=advancing_screen,
            fixture_tokens=("fixture-alpha",),
        )
        self.assertTrue(result["complete"], result)

    def test_rejects_off_mode_socket_or_child_activity(self) -> None:
        off_probe = {
            "source_status": "disabled",
            "returncode": 0,
            "timed_out": False,
            "container_count": 0,
            "running_container_count": 0,
            "workload_nonempty": False,
        }
        clean = mp.evaluate_docker_activity(
            "off",
            probe=off_probe,
            events=[],
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="trap",
        )
        self.assertTrue(clean["complete"], clean)
        self.assertEqual(clean["transport"], "off")

        traffic = mp.evaluate_docker_activity(
            "off",
            probe=off_probe,
            events=[
                accepted_event(
                    "inventory", 0.1, inventory_count=1, running_count=1, phase="probe"
                )
            ],
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="trap",
        )
        self.assertFalse(traffic["complete"])
        self.assertIn("off_mode_docker_socket_traffic", traffic["reasons"])
        self.assertTrue(traffic["off_mode"]["socket_traffic_observed"])

        child = mp.evaluate_docker_activity(
            "off",
            probe=off_probe,
            events=[],
            observed_docker_child=True,
            observed_helpers=["docker"],
            root_pid=1234,
            observer_kind="trap",
        )
        self.assertFalse(child["complete"])
        self.assertIn("off_mode_docker_helper_child", child["reasons"])

    def test_rejects_same_process_off_target_or_rejected_requests(self) -> None:
        events = native_events()
        events.append(
            accepted_event("unknown", 0.4, rejected=True)
        )
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=events,
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="fixture",
        )
        self.assertFalse(result["complete"])
        self.assertIn("native_off_target_or_rejected_requests", result["reasons"])

    def test_off_mode_requires_disabled_probe_without_traffic_or_child(self) -> None:
        bad_probe = {
            "source_status": "ok",
            "returncode": 0,
            "timed_out": False,
            "container_count": 1,
            "running_container_count": 1,
            "workload_nonempty": True,
        }
        result = mp.evaluate_docker_activity(
            "off",
            probe=bad_probe,
            events=[],
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="trap",
        )
        self.assertFalse(result["complete"])
        self.assertIn("off_mode_probe_not_disabled", result["reasons"])
        self.assertFalse(result["off_mode"]["probe_disabled"])

    def test_fails_closed_on_any_dropped_flag_evidence_for_all_proof_paths(self) -> None:
        drops = {"dropped_events": 4, "dropped_flag_events": 1}
        auto = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=native_events(),
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="fixture",
            evidence_drops=drops,
        )
        self.assertFalse(auto["complete"], auto)
        self.assertIn("dropped_flag_evidence", auto["reasons"])

        legacy = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=[],
            observed_docker_child=True,
            observed_helpers=["docker"],
            root_pid=1234,
            observer_kind="proxy",
            evidence_drops=drops,
        )
        self.assertFalse(legacy["complete"], legacy)
        self.assertIn("dropped_flag_evidence", legacy["reasons"])

        off_probe = {
            "source_status": "disabled",
            "returncode": 0,
            "timed_out": False,
            "container_count": 0,
            "running_container_count": 0,
            "workload_nonempty": False,
        }
        off = mp.evaluate_docker_activity(
            "off",
            probe=off_probe,
            events=[],
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="trap",
            evidence_drops=drops,
        )
        self.assertFalse(off["complete"], off)
        self.assertIn("dropped_flag_evidence", off["reasons"])

        soak = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=native_events(phase="soak"),
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="fixture",
            session_phase="soak",
            evidence_drops=drops,
        )
        self.assertFalse(soak["complete"], soak)
        self.assertIn("dropped_flag_evidence", soak["reasons"])

        accepted_only_roll = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=native_events(),
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="fixture",
            evidence_drops={"dropped_events": 4, "dropped_flag_events": 0},
        )
        self.assertTrue(accepted_only_roll["complete"], accepted_only_roll)

    def test_legacy_checks_are_not_exempt(self) -> None:
        # A rejected event from a measured descendant must not count as proof.
        events = [
            accepted_event(
                "inventory",
                0.1,
                peer="measured_descendant",
                inventory_count=2,
                running_count=1,
            )
        ]
        events[0]["rejected"] = True
        result = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=events,
            observed_docker_child=False,
            observed_helpers=[],
            root_pid=1234,
            observer_kind="none",
        )
        self.assertFalse(result["complete"])
        self.assertFalse(result["legacy_cli"]["interactive_evidence"])
        self.assertIn("missing_interactive_docker_activity", result["reasons"])

        # A legacy child cannot hide same-process policy violations or a failed probe.
        bad_same = accepted_event("unknown", 0.2, rejected=True)
        rejected = mp.evaluate_docker_activity(
            "auto",
            probe=self.base_probe(),
            events=[bad_same],
            observed_docker_child=True,
            observed_helpers=["docker"],
            root_pid=1234,
            observer_kind="proxy",
        )
        self.assertFalse(rejected["complete"])
        self.assertIn(
            "native_off_target_or_rejected_requests", rejected["reasons"]
        )
        unavailable = dict(
            self.base_probe(),
            source_status="unavailable",
            returncode=0,
            container_count=0,
            running_container_count=0,
            workload_nonempty=False,
        )
        failed_probe = mp.evaluate_docker_activity(
            "auto",
            probe=unavailable,
            events=[],
            observed_docker_child=True,
            observed_helpers=["docker"],
            root_pid=1234,
            observer_kind="none",
        )
        self.assertFalse(failed_probe["complete"])
        self.assertIn("docker_probe_unavailable", failed_probe["reasons"])


class SoakEvidenceTests(unittest.TestCase):
    def test_valid_24h_evidence_passes_and_existing_guards_fail_closed(self) -> None:
        samples = [
            index * 5.0
            for index in range(int(mp.SOAK_24H_SECONDS // 5.0))
        ]
        base = {
            "requested_duration_s": mp.SOAK_24H_SECONDS,
            "measured_duration_s": mp.SOAK_24H_SECONDS,
            "sample_interval_s": 5.0,
            "sample_elapsed_s": samples,
            "exit_code": 0,
            "quit_latency_ms": 25.0,
            "no_leaks": True,
            "activity_complete": True,
        }
        valid = mp.evaluate_soak_evidence(**base)
        self.assertTrue(valid["evidence_complete_for_24h"], valid)
        self.assertTrue(valid["is_24h"])
        self.assertTrue(valid["clean_exit"])
        self.assertTrue(valid["interval_sane_for_release"])
        self.assertTrue(valid["sample_evidence_ok"])
        self.assertEqual(valid["continuity_reasons"], [])
        self.assertEqual(valid["evidence_reasons"], [])
        self.assertEqual(valid["duration_seconds"], mp.SOAK_24H_SECONDS)

        failures = (
            ({"no_leaks": False}, "leak_or_file_flag"),
            ({"activity_complete": False}, "activity_incomplete"),
            ({"error": "candidate exited early with code 0"}, "soak_error"),
            ({"exit_code": 1}, "not_clean_exit"),
            ({"quit_latency_ms": mp.EXIT_LIMIT_MS + 1.0}, "not_clean_exit"),
            ({"quit_latency_ms": None}, "not_clean_exit"),
            (
                {"evidence_drops": {"dropped_flag_events": 1}},
                "dropped_flag_evidence",
            ),
            (
                {"evidence_drops": {"dropped_flag_events": "bad"}},
                "dropped_flag_evidence",
            ),
        )
        for override, reason in failures:
            with self.subTest(reason=reason, override=override):
                case = dict(base)
                case.update(override)
                result = mp.evaluate_soak_evidence(**case)
                self.assertFalse(result["evidence_complete_for_24h"], result)
                self.assertIn(reason, result["evidence_reasons"])

    def test_slot_schedule_is_anchored_and_skips_missed_without_bursts(self) -> None:
        interval = 0.15
        tolerance = 0.1
        self.assertEqual(
            mp.soak_slot_decision(
                elapsed_s=0.01, next_slot=0,
                sample_interval_s=interval, late_tolerance_s=tolerance,
            ),
            (0, 1, 0),
        )
        self.assertEqual(
            mp.soak_slot_decision(
                elapsed_s=0.20, next_slot=1,
                sample_interval_s=interval, late_tolerance_s=tolerance,
            ),
            (1, 2, 0),
        )
        # Past slot 1, slot 3 is due and within tolerance: skip only missed
        # slots 1 and 2, then take slot 3 without a burst.
        self.assertEqual(
            mp.soak_slot_decision(
                elapsed_s=0.50, next_slot=1,
                sample_interval_s=interval, late_tolerance_s=tolerance,
            ),
            (3, 4, 2),
        )
        # Review regression: 5s interval/1s tolerance, slot 1 missed, slot 2
        # due at 10s with 0.2s lateness is still sampled (not skipped).
        self.assertEqual(
            mp.soak_slot_decision(
                elapsed_s=10.2, next_slot=1,
                sample_interval_s=5.0, late_tolerance_s=1.0,
            ),
            (2, 3, 1),
        )
        self.assertEqual(
            mp.soak_slot_decision(
                elapsed_s=11.2, next_slot=1,
                sample_interval_s=5.0, late_tolerance_s=1.0,
            ),
            (-1, 3, 2),
        )

        # Anchored 24h samples satisfy the count; relative-schedule drift fails.
        anchored = [
            index * 5.0
            for index in range(int(mp.SOAK_24H_SECONDS // 5.0))
        ]
        anchored_evidence = mp.evaluate_soak_evidence(
            requested_duration_s=mp.SOAK_24H_SECONDS,
            measured_duration_s=mp.SOAK_24H_SECONDS,
            sample_interval_s=5.0,
            sample_elapsed_s=anchored,
            exit_code=0,
            quit_latency_ms=25.0,
        )
        self.assertTrue(anchored_evidence["evidence_complete_for_24h"], anchored_evidence)
        drifted: list[float] = [0.0]
        elapsed = 0.0
        while elapsed + 5.04 < mp.SOAK_24H_SECONDS:
            elapsed += 5.04
            drifted.append(elapsed)
        drifted_evidence = mp.evaluate_soak_evidence(
            requested_duration_s=mp.SOAK_24H_SECONDS,
            measured_duration_s=mp.SOAK_24H_SECONDS,
            sample_interval_s=5.0,
            sample_elapsed_s=drifted,
            exit_code=0,
            quit_latency_ms=25.0,
        )
        self.assertIn("sparse_samples", drifted_evidence["evidence_reasons"])
        self.assertFalse(drifted_evidence["evidence_complete_for_24h"])

    def test_invalid_sample_times_missed_slots_and_short_request_fail_closed(self) -> None:
        def evaluate(**overrides: Any) -> dict[str, Any]:
            case: dict[str, Any] = {
                "requested_duration_s": 20.0,
                "measured_duration_s": 20.0,
                "sample_interval_s": 5.0,
                "sample_elapsed_s": [0.0, 5.0, 10.0, 15.0],
                "exit_code": 0,
                "quit_latency_ms": 25.0,
            }
            case.update(overrides)
            return mp.evaluate_soak_evidence(**case)

        continuity_cases = (
            ({"sample_elapsed_s": [0.0, 5.0, float("inf")]}, "non_finite_sample_time"),
            ({"sample_elapsed_s": [0.0, 5.0, float("nan")]}, "non_finite_sample_time"),
            ({"sample_elapsed_s": [0.0, 5.0, -1.0]}, "negative_sample_time"),
            ({"sample_elapsed_s": [0.0, 5.0, 5.0, 10.0, 15.0]}, "duplicate_sample_time"),
            ({"sample_elapsed_s": [0.0, 5.0, 10.0, 25.0]}, "out_of_window_sample_time"),
            ({"missed_slots": 1}, "missed_scheduled_slots"),
        )
        for override, reason in continuity_cases:
            with self.subTest(reason=reason, override=override):
                result = evaluate(**override)
                self.assertFalse(result["sample_evidence_ok"], result)
                self.assertFalse(result["evidence_complete_for_24h"], result)
                self.assertIn(reason, result["evidence_reasons"])

        # Write evidence affects evidence completeness, not continuity.
        for override, reason in (
            ({"writes_ok": False}, "monitoring_writes_observed"),
            ({"write_evidence_complete": False}, "missing_raw_write_evidence"),
        ):
            with self.subTest(reason=reason, override=override):
                result = evaluate(**override)
                self.assertTrue(result["sample_evidence_ok"], result)
                self.assertFalse(result["evidence_complete_for_24h"], result)
                self.assertIn(reason, result["evidence_reasons"])

        # is_24h true from measured duration still cannot pass a short request.
        short_request = evaluate(
            requested_duration_s=3600.0,
            measured_duration_s=mp.SOAK_24H_SECONDS,
            sample_elapsed_s=[index * 5.0 for index in range(int(mp.SOAK_24H_SECONDS // 5.0))],
        )
        self.assertTrue(short_request["is_24h"], short_request)
        self.assertIn("requested_duration_below_24h", short_request["evidence_reasons"])
        self.assertFalse(short_request["evidence_complete_for_24h"])

    def test_raw_sample_write_evidence_fails_closed(self) -> None:
        clean = mp.evaluate_soak_writes([
            {"app_io": {"write_bytes": 0}, "app_fds": 4, "app_writable_regular_fds": []},
            {"app_io": {"write_bytes": 0}, "app_fds": 4, "app_writable_regular_fds": []},
        ])
        self.assertTrue(clean["evidence_complete"], clean)
        self.assertFalse(clean["writes_observed"], clean)
        self.assertTrue(clean["io_counter_available"])
        grown = mp.evaluate_soak_writes([
            {"app_io": {"write_bytes": 0}, "app_fds": 4, "app_writable_regular_fds": []},
            {"app_io": {"write_bytes": 8}, "app_fds": 4, "app_writable_regular_fds": []},
        ])
        self.assertTrue(grown["writes_observed"], grown)
        fd_seen = mp.evaluate_soak_writes([
            {"app_io": {"write_bytes": 0}, "app_fds": 4, "app_writable_regular_fds": ["/tmp/out"]},
        ])
        self.assertTrue(fd_seen["writes_observed"], fd_seen)
        self.assertEqual(fd_seen["writable_regular_fds_seen"], ["/tmp/out"])

        missing_cases = (
            [{"app_io": None, "app_fds": 4, "app_writable_regular_fds": []}],
            [{"app_io": {"write_bytes": "0"}, "app_fds": 4, "app_writable_regular_fds": []}],
            [{"app_io": {"write_bytes": 0}, "app_fds": None, "app_writable_regular_fds": []}],
            [{"app_io": {"write_bytes": 0}, "app_fds": 4, "app_writable_regular_fds": None}],
            [],
        )
        for samples in missing_cases:
            with self.subTest(samples=samples):
                result = mp.evaluate_soak_writes(samples)
                self.assertFalse(result["evidence_complete"], result)
                self.assertFalse(result["io_counter_available"], result)
        missing_result = mp.evaluate_soak_evidence(
            requested_duration_s=20.0,
            measured_duration_s=20.0,
            sample_interval_s=5.0,
            sample_elapsed_s=[0.0, 5.0, 10.0, 15.0],
            exit_code=0,
            quit_latency_ms=25.0,
            write_evidence_complete=False,
        )
        self.assertIn("missing_raw_write_evidence", missing_result["evidence_reasons"])
        self.assertFalse(missing_result["evidence_complete_for_24h"])

    def test_sparse_gapped_truncated_early_exit_and_bad_interval_fail_closed(self) -> None:
        def evaluate(**overrides: Any) -> dict[str, Any]:
            case: dict[str, Any] = {
                "requested_duration_s": 100.0,
                "measured_duration_s": 100.0,
                "sample_interval_s": 5.0,
                "sample_elapsed_s": [index * 5.0 for index in range(20)],
                "exit_code": 0,
                "quit_latency_ms": 25.0,
            }
            case.update(overrides)
            return mp.evaluate_soak_evidence(**case)

        # Sparse: enough spacing cover but too few samples for the interval.
        sparse = evaluate(
            measured_duration_s=1000.0,
            sample_elapsed_s=[index * (1000.0 / 189.0) for index in range(190)],
        )
        self.assertFalse(sparse["sample_evidence_ok"], sparse)
        self.assertIn("sparse_samples", sparse["continuity_reasons"])

        # Internal gap.
        gapped = evaluate(sample_elapsed_s=[0.0, 5.0, 10.0, 20.0], measured_duration_s=20.0)
        self.assertIn("gapped_samples", gapped["continuity_reasons"])
        self.assertFalse(gapped["sample_evidence_ok"])

        # Leading end gap: first sample arrives too late.
        leading = evaluate(sample_elapsed_s=[5.0 * (index + 1) for index in range(20)])
        self.assertIn("leading_sample_gap", leading["continuity_reasons"])
        self.assertFalse(leading["sample_evidence_ok"])

        # Trailing end gap: last sample stops before the measured end.
        trailing = evaluate(sample_elapsed_s=[index * 4.8 for index in range(20)])
        self.assertIn("trailing_sample_gap", trailing["continuity_reasons"])
        self.assertTrue(trailing["truncated"])
        self.assertFalse(trailing["sample_evidence_ok"])

        # Truncated window: measured monotonic time ended before requested.
        truncated = evaluate(
            requested_duration_s=200.0,
            measured_duration_s=100.0,
        )
        self.assertTrue(truncated["truncated"])
        self.assertIn("truncated_measurement", truncated["continuity_reasons"])
        self.assertFalse(truncated["sample_evidence_ok"])

        # Early exit before the requested 24h window cannot count as 24h.
        early = evaluate(
            requested_duration_s=mp.SOAK_24H_SECONDS,
            measured_duration_s=100.0,
            early_exit=True,
        )
        self.assertTrue(early["early_exit"])
        self.assertIn("early_exit", early["continuity_reasons"])
        self.assertFalse(early["is_24h"])
        self.assertFalse(early["evidence_complete_for_24h"])

        # Missing sample_tree reads fail closed.
        missing = evaluate(sample_failures=1)
        self.assertIn("missing_samples", missing["continuity_reasons"])
        self.assertFalse(missing["sample_evidence_ok"])

        # Sane interval is required for release-eligible 24h evidence.
        for interval in (0.05, 3600.0):
            with self.subTest(interval=interval):
                interval_evidence = evaluate(
                    requested_duration_s=mp.SOAK_24H_SECONDS,
                    measured_duration_s=mp.SOAK_24H_SECONDS,
                    sample_interval_s=interval,
                    sample_elapsed_s=[index * 5.0 for index in range(20)],
                )
                self.assertFalse(interval_evidence["interval_sane_for_release"])
                self.assertIn(
                    "interval_not_release_sane", interval_evidence["evidence_reasons"]
                )
                self.assertFalse(interval_evidence["evidence_complete_for_24h"])


class SyntheticIntegrationTests(unittest.TestCase):
    def short_settings(self):
        return mp.Settings(
            warmup_s=0.2,
            duration_s=0.7,
            sample_interval_s=0.05,
            launches=1,
            key_events=0,
            soak_seconds=0.0,
            protocol="self-check",
        )

    def write_candidate(self, root: Path, name: str, kind: str, **flags) -> Path:
        script = root / name
        if kind == "legacy":
            helper = root / "docker-helper"
            helper.write_text(mp.render_fixture_helper(), encoding="utf-8")
            helper.chmod(0o755)
            flags["legacy_helper"] = str(helper)
        script.write_text(
            mp.render_synthetic_candidate(kind, **flags).replace(
                "#!{python}", f"#!{sys.executable}"
            ),
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script

    def test_native_childless_report_is_complete_and_sanitized(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsnative-") as tmp:
            root = Path(tmp)
            candidate = self.write_candidate(root, "native", "native")
            profile = mp.FixtureProfile(marker="SELF_CHECK_SECRET_MARKER_X")
            report = mp.build_report(
                candidate,
                self.short_settings(),
                ["auto"],
                "unittest-native",
                synthetic_fixture=profile,
            )
            serialized = json.dumps(report, sort_keys=True)
            self.assertNotIn("SELF_CHECK_SECRET_MARKER_X", serialized)
            mode = report["modes"]["auto"]
            self.assertTrue(mode["complete_evidence_for_mode"], mode["notes"])
            activity = mode["docker_activity"]
            self.assertTrue(activity["complete"], activity)
            self.assertEqual(activity["transport"], "native_socket")
            self.assertEqual(activity["interactive"]["accepted_requests"] > 0, True)
            self.assertTrue(activity["interactive"]["inventory_advancing"])
            self.assertTrue(activity["interactive"]["stats_advancing"])
            self.assertTrue(activity["interactive"]["inspect_advancing"])
            self.assertEqual(mode["accounting"]["max_concurrent_children"], 0)
            self.assertFalse(mode["accounting"]["interactive_docker_child_observed"])
            # Accounting fields and samples stay intact.
            for accepted in mode["idle"]["samples"]:
                self.assertGreaterEqual(accepted["total_cpu_ticks"], accepted["app_cpu_ticks"])

    def test_noop_dashboard_with_successful_probe_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsnoop-") as tmp:
            root = Path(tmp)
            candidate = self.write_candidate(
                root, "noop", "native", noop_interactive=True
            )
            report = mp.build_report(
                candidate,
                self.short_settings(),
                ["auto"],
                "unittest-noop",
                synthetic_fixture=mp.FixtureProfile(),
            )
            mode = report["modes"]["auto"]
            self.assertEqual(mode["docker_probe"]["source_status"], "ok")
            self.assertGreater(mode["docker_probe"]["running_container_count"], 0)
            self.assertFalse(mode["complete_evidence_for_mode"])
            self.assertFalse(mode["docker_activity"]["complete"])
            self.assertIn(
                "missing_interactive_docker_activity",
                mode["docker_activity"]["reasons"],
            )

    def test_frozen_dashboard_with_advancing_requests_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsfrozen-") as tmp:
            root = Path(tmp)
            candidate = self.write_candidate(
                root, "frozen", "native", freeze_display=True
            )
            report = mp.build_report(
                candidate,
                self.short_settings(),
                ["auto"],
                "unittest-frozen",
                synthetic_fixture=mp.FixtureProfile(),
            )
            mode = report["modes"]["auto"]
            self.assertFalse(mode["complete_evidence_for_mode"])
            self.assertFalse(mode["docker_activity"]["complete"])
            self.assertIn("frozen_interactive_screen", mode["docker_activity"]["reasons"])
            self.assertGreater(
                mode["docker_activity"]["interactive"]["accepted_requests"], 0
            )

    def test_off_mode_traffic_and_empty_workload_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsoff-") as tmp:
            root = Path(tmp)
            off_candidate = self.write_candidate(
                root, "offtraffic", "native", ignore_off=True
            )
            off_report = mp.build_report(
                off_candidate,
                self.short_settings(),
                ["off"],
                "unittest-off",
                synthetic_fixture=mp.FixtureProfile(),
            )
            off_mode = off_report["modes"]["off"]
            self.assertFalse(off_mode["complete_evidence_for_mode"])
            self.assertFalse(off_mode["gates"]["docker_off_no_helper_invocation"]["pass"])
            self.assertTrue(
                off_mode["docker_activity"]["off_mode"]["socket_traffic_observed"]
            )

            empty_candidate = self.write_candidate(root, "empty", "native")
            empty_report = mp.build_report(
                empty_candidate,
                self.short_settings(),
                ["auto"],
                "unittest-empty",
                synthetic_fixture=mp.FixtureProfile(inventory_empty=True),
            )
            empty_mode = empty_report["modes"]["auto"]
            self.assertEqual(empty_mode["docker_probe"]["source_status"], "ok")
            self.assertEqual(empty_mode["docker_probe"]["container_count"], 0)
            self.assertFalse(empty_mode["complete_evidence_for_mode"])
            self.assertIn(
                "workload_empty_or_no_running_containers",
                empty_mode["docker_activity"]["reasons"],
            )

    def test_mode_and_soak_report_evidence_drops_without_losing_success(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsdrops-") as tmp:
            root = Path(tmp)
            settings = self.short_settings()
            settings.soak_seconds = 0.9
            settings.soak_interval_s = 0.05
            native = self.write_candidate(root, "drops-native", "native")
            with mock.patch.object(mp, "MAX_OBSERVED_EVENTS", 20):
                report = mp.build_report(
                    native,
                    settings,
                    ["auto"],
                    "unittest-drops",
                    synthetic_fixture=mp.FixtureProfile(),
                )
                mode = report["modes"]["auto"]
                self.assertTrue(mode["complete_evidence_for_mode"], mode["notes"])
                self.assertGreater(mode["evidence_drops"]["dropped_events"], 0)
                self.assertEqual(
                    mode["docker_activity"]["evidence_drops"],
                    mode["evidence_drops"],
                )
                soak = mp.measure_soak(
                    native, "auto", settings, synthetic_fixture=mp.FixtureProfile()
                )
                self.assertTrue(soak["activity_ok"], soak["docker_activity"])
                self.assertGreater(soak["evidence_drops"]["dropped_events"], 0)
                self.assertEqual(
                    soak["docker_activity"]["evidence_drops"],
                    soak["evidence_drops"],
                )

    def test_soak_records_measured_duration_and_valid_short_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bssoak-valid-") as tmp:
            root = Path(tmp)
            settings = self.short_settings()
            settings.soak_seconds = 0.9
            settings.soak_interval_s = 0.15
            native = self.write_candidate(root, "soak-valid", "native")
            soak = mp.measure_soak(
                native, "auto", settings, synthetic_fixture=mp.FixtureProfile()
            )
            self.assertTrue(soak["performed"])
            self.assertEqual(soak["requested_duration_seconds"], 0.9)
            self.assertGreaterEqual(soak["duration_seconds"], 0.9)
            self.assertTrue(soak["sample_evidence_ok"], soak)
            self.assertEqual(soak["continuity_reasons"], [])
            self.assertFalse(soak["early_exit"])
            self.assertFalse(soak["is_24h"])
            self.assertFalse(soak["evidence_complete_for_24h"])
            self.assertIn("measured_duration_below_24h", soak["evidence_reasons"])
            self.assertTrue(soak["activity_ok"], soak["docker_activity"])
            self.assertIn("evidence_drops", soak)

    def test_soak_early_exit_and_sample_failures_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bssoak-failclosed-") as tmp:
            root = Path(tmp)
            settings = self.short_settings()
            settings.soak_seconds = 0.6
            settings.soak_interval_s = 0.05
            early = self.write_candidate(
                root, "soak-early", "native", early_exit=True
            )
            early_soak = mp.measure_soak(
                early, "auto", settings, synthetic_fixture=mp.FixtureProfile()
            )
            self.assertTrue(early_soak["performed"])
            self.assertTrue(early_soak["early_exit"], early_soak)
            self.assertLess(early_soak["duration_seconds"], 0.6)
            self.assertIn("early_exit", early_soak["continuity_reasons"])
            self.assertFalse(early_soak["sample_evidence_ok"])
            self.assertFalse(early_soak["is_24h"])
            self.assertFalse(early_soak["evidence_complete_for_24h"])
            self.assertIn("docker_activity", early_soak)
            self.assertIn("evidence_drops", early_soak)

            # Truncated sample stream: sample_tree stops yielding after one read.
            native = self.write_candidate(root, "soak-missing", "native")
            original_sample_tree = mp.sample_tree
            calls = {"count": 0}

            def flaky_sample_tree(pid: int, *args: Any, **kwargs: Any):
                calls["count"] += 1
                if calls["count"] > 1:
                    return None
                return original_sample_tree(pid, *args, **kwargs)

            with mock.patch.object(mp, "sample_tree", side_effect=flaky_sample_tree):
                missing_soak = mp.measure_soak(
                    native, "auto", settings, synthetic_fixture=mp.FixtureProfile()
                )
            self.assertTrue(missing_soak["performed"])
            self.assertGreaterEqual(missing_soak["sample_failures"], 1)
            self.assertIn("missing_samples", missing_soak["continuity_reasons"])
            self.assertFalse(missing_soak["sample_evidence_ok"])
            self.assertFalse(missing_soak["evidence_complete_for_24h"])

    def test_soak_evidence_requires_complete_activity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bssoak-") as tmp:
            root = Path(tmp)
            settings = self.short_settings()
            settings.soak_seconds = 0.3
            settings.soak_interval_s = 0.05
            noop = self.write_candidate(
                root, "soak-noop", "native", noop_interactive=True
            )
            noop_soak = mp.measure_soak(
                noop, "auto", settings, synthetic_fixture=mp.FixtureProfile()
            )
            self.assertTrue(noop_soak["performed"])
            self.assertFalse(noop_soak["is_24h"])
            self.assertFalse(noop_soak["activity_ok"])
            self.assertFalse(noop_soak["evidence_complete_for_24h"])

            native = self.write_candidate(root, "soak-native", "native")
            good_soak = mp.measure_soak(
                native, "auto", settings, synthetic_fixture=mp.FixtureProfile()
            )
            self.assertTrue(good_soak["performed"])
            self.assertTrue(good_soak["activity_ok"], good_soak["docker_activity"])
            self.assertFalse(good_soak["is_24h"])
            self.assertFalse(good_soak["evidence_complete_for_24h"])
            self.assertGreaterEqual(good_soak["sample_count"], 2)


if __name__ == "__main__":
    unittest.main()
