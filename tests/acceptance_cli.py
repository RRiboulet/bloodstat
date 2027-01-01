#!/usr/bin/env python3
"""Independent stdlib CLI/JSON/config/privacy acceptance checks for bloodstat v0.1.0-22.

These checks exercise the candidate executable through its public command-line
interface only. They use temporary XDG/HOME/work directories and PATH stubs for
df and docker, never the Blood toolchain or implementation modules.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import acceptance_common as ac  # noqa: E402
import native_docker_fixture as ndf  # noqa: E402


@dataclasses.dataclass
class CliContext:
    candidate: Path
    repo: Path
    tmp_root: Path | None = None
    native_docker: bool = False

    @contextlib.contextmanager
    def fixture(self, **kwargs: Any) -> Iterator[ac.Fixture]:
        prefix = "bloodstat-accept-cli-"
        kwargs.setdefault("native_docker", self.native_docker)
        with tempfile.TemporaryDirectory(prefix=prefix, dir=self.tmp_root) as tmp:
            fixture = ac.make_fixture(Path(tmp), **kwargs)
            try:
                yield fixture
            finally:
                fixture.close()


def _merge_env(base: dict[str, str], extra: Optional[dict[str, Optional[str]]]) -> dict[str, str]:
    env = base.copy()
    if extra:
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return env


def run_candidate(
    ctx: CliContext,
    fixture: ac.Fixture,
    args: list[str],
    *,
    timeout: float = 5.0,
    env_extra: Optional[dict[str, Optional[str]]] = None,
    stdin_bytes: Optional[bytes] = None,
) -> ac.ProcResult:
    env = _merge_env(fixture.env, env_extra)
    return ac.run_proc([str(ctx.candidate), *args], env=env, cwd=fixture.work, timeout=timeout, stdin_bytes=stdin_bytes)


def start_candidate(
    ctx: CliContext,
    fixture: ac.Fixture,
    args: list[str],
    *,
    env_extra: Optional[dict[str, Optional[str]]] = None,
) -> subprocess.Popen:
    env = _merge_env(fixture.env, env_extra)
    return subprocess.Popen(
        [str(ctx.candidate), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=str(fixture.work),
        start_new_session=True,
        close_fds=True,
    )


def read_bytes_until(proc: subprocess.Popen, predicate, timeout: float) -> bytes:
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while not predicate(bytes(buf)):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        ready, _, _ = select.select([fd], [], [], min(remaining, 0.1))
        if ready:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
        elif proc.poll() is not None:
            # One final non-blocking drain.
            try:
                chunk = os.read(fd, 65536)
                if chunk:
                    buf.extend(chunk)
                    continue
            except (BlockingIOError, OSError):
                pass
            break
    return bytes(buf)


def stop_group(proc: subprocess.Popen, sig: int = signal.SIGINT, timeout: float = 2.5) -> tuple[Optional[int], bytes]:
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        pass
    try:
        proc.wait(timeout=timeout)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        code = None
    stderr = b""
    if proc.stderr is not None:
        try:
            if proc.stderr.readable():
                stderr = proc.stderr.read() or b""
        except Exception:
            pass
        try:
            proc.stderr.close()
        except Exception:
            pass
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except Exception:
            pass
    return code, stderr


def parse_single_record(result: ac.ProcResult, label: str) -> dict[str, Any]:
    ac.assert_machine_clean(result.stdout, f"{label} stdout")
    lines = result.stdout.splitlines()
    ac.check(len(lines) == 1, f"{label}: expected exactly one stdout line, got {len(lines)}: {result.stdout[:200]!r}")
    ac.check(result.stdout.endswith(b"\n"), f"{label}: stdout must end with exactly one newline")
    ac.check(result.stdout.count(b"\n") == 1, f"{label}: stdout must contain exactly one newline")
    record = ac.parse_json_strict(lines[0])
    ac.validate_schema_or_raise(record)
    ac.assert_source_invariants(record)
    ac.assert_diagnostic_order(record)
    return record


def watch_ready(raw: bytes) -> bool:
    nonempty = [line for line in raw.splitlines() if line.strip()]
    if not nonempty:
        return False
    first = nonempty[0]
    return sum(1 for line in nonempty if line == first) >= 2


# ---------------------------------------------------------------------------
# C1/C2: CLI modes, channels and exit behavior
# ---------------------------------------------------------------------------


def check_help(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        res = run_candidate(ctx, fx, ["--help"])
        ac.check(res.returncode == 0, f"--help exit {res.returncode} stderr={res.stderr!r}")
        ac.check(not res.timed_out, "--help timed out")
        ac.assert_machine_clean(res.stdout, "--help stdout")
        text = res.stdout.decode("utf-8", "replace")
        for token in ("Usage", "--once", "--watch", "--json", "--help", "-h", "processes", "docker", "storage", "diagnose"):
            ac.check(token in text, f"--help output missing {token!r}")
        ac.check("source" in text.lower(), "--help output should name data sources")
        ac.check(not fx.docker_calls(), "--help invoked docker")
        ac.check(not fx.socket_connections(), "--help contacted the Docker socket")
        ac.check(not fx.df_calls(), "--help invoked df")
        ac.check(not [p for p in fx.xdg.rglob("*") if p.is_file()], "--help created files in XDG config dir")
        return "help exits 0 without collection or config writes", {"help_bytes": len(res.stdout)}


def check_plain_modes(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        before = {name: ac.snapshot_tree(root) for name, root in (("xdg", fx.xdg), ("home", fx.home), ("work", fx.work))}
        once = run_candidate(ctx, fx, ["--once"], timeout=6.0)
        ac.check(once.returncode == 0, f"--once exit {once.returncode} stderr={once.stderr!r}")
        ac.check(not once.timed_out, "--once timed out")
        ac.assert_machine_clean(once.stdout, "--once stdout")
        ac.check(len(once.stdout.splitlines()) >= 2, "--once produced no snapshot lines")
        ac.check(b"CPU" in once.stdout or b"cpu" in once.stdout, "--once output lacks CPU section")

        bare = run_candidate(ctx, fx, [], timeout=6.0)
        ac.check(bare.returncode == 0, f"non-TTY bare invocation exit {bare.returncode} stderr={bare.stderr!r}")
        ac.check(not bare.timed_out, "non-TTY bare invocation timed out (must not wait for input)")
        ac.assert_machine_clean(bare.stdout, "bare non-TTY stdout")
        ac.check(len(bare.stdout.splitlines()) >= 2, "non-TTY bare invocation produced no snapshot")

        if ctx.native_docker:
            ac.check(fx.socket_requests(), "native --once did not contact the recording Docker socket")
            ac.check(not fx.docker_calls(), "native --once invoked the docker CLI trap")
        after = {name: ac.snapshot_tree(root) for name, root in (("xdg", fx.xdg), ("home", fx.home), ("work", fx.work))}
        ac.check(before == after, f"monitoring created files in isolated dirs: {before} != {after}")
        return "non-TTY bare and --once emit one plain ANSI-free snapshot", {"once_bytes": len(once.stdout)}


def check_watch_plain_and_broken_pipe(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        proc = start_candidate(ctx, fx, ["--watch", "--refresh", "200ms", "--docker", "off"])
        try:
            data = read_bytes_until(proc, watch_ready, timeout=4.0)
            ac.assert_machine_clean(data, "--watch stdout")
            blocks = [block for block in data.split(b"\n\n") if block.strip()]
            ac.check(len(blocks) >= 2, f"--watch did not emit separated reports: {data[:300]!r}")
            code, stderr = stop_group(proc, signal.SIGINT, timeout=2.5)
            ac.check(code is not None, "--watch did not stop promptly on SIGINT")
            ac.assert_machine_clean(stderr, "--watch stderr")
        finally:
            if proc.poll() is None:
                stop_group(proc, signal.SIGKILL, timeout=1.0)

        pipe_proc = start_candidate(ctx, fx, ["--watch", "--refresh", "100ms", "--docker", "off"])
        try:
            initial = read_bytes_until(pipe_proc, lambda b: len(b) > 0, timeout=2.0)
            ac.check(len(initial) > 0, "watch produced no output before broken-pipe test")
            assert pipe_proc.stdout is not None
            pipe_proc.stdout.close()
            try:
                pipe_proc.wait(timeout=2.5)
                broken_code: Optional[int] = pipe_proc.returncode
            except subprocess.TimeoutExpired:
                broken_code = None
            ac.check(broken_code is not None, "candidate kept sampling after stdout pipe closed")
            stderr = pipe_proc.stderr.read() if pipe_proc.stderr is not None else b""
            ac.check(b"Traceback" not in stderr, f"broken pipe produced a crash traceback: {stderr!r}")
        finally:
            if pipe_proc.poll() is None:
                stop_group(pipe_proc, signal.SIGKILL, timeout=1.0)
        return "plain watch emits separated reports and stops on SIGINT/broken pipe", {
            "plain_blocks": len(blocks),
            "sigint_code": code,
            "broken_pipe_code": broken_code,
        }


def check_hung_docker_broken_pipe(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        fx.set_docker_mode("hang-ps")
        env_extra = None if ctx.native_docker else {"DOCKER_HOST": "unix:///var/run/docker.sock"}
        proc = start_candidate(
            ctx, fx,
            ["--watch", "--refresh", "100ms"],
            env_extra=env_extra,
        )
        try:
            initial = read_bytes_until(proc, lambda b: len(b) > 0, timeout=2.0)
            ac.check(len(initial) > 0, "watch produced no output before hung-Docker pipe test")
            deadline = time.monotonic() + 3.0
            if ctx.native_docker:
                request_started = False
                while time.monotonic() < deadline:
                    if any(item.get("kind") == "inventory" and item.get("stalled") for item in fx.socket_requests()):
                        request_started = True
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.02)
                ac.check(request_started, f"hung Docker socket inventory request never started: {fx.socket_requests()!r}")
            else:
                ps_started = False
                while time.monotonic() < deadline:
                    if any((call.get("argv") or [""])[0] == "ps" for call in fx.docker_calls()):
                        ps_started = True
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.02)
                ac.check(ps_started, f"hung Docker ps helper never started: {fx.docker_calls()!r}")
            assert proc.stdout is not None
            started = time.monotonic()
            proc.stdout.close()
            try:
                proc.wait(timeout=0.9)
                broken_code: Optional[int] = proc.returncode
            except subprocess.TimeoutExpired:
                broken_code = None
            elapsed = time.monotonic() - started
            ac.check(broken_code is not None, "watch kept sampling/waiting for hung Docker after stdout pipe closed")
            if ctx.native_docker:
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline and fx.native_server.active_connections() > 0:
                    time.sleep(0.02)
                ac.check(fx.native_server.active_connections() == 0,
                         "stalled Docker socket request was not cancelled promptly")
                ac.check(not fx.docker_calls(), "native watch invoked the docker CLI trap")
            stub_pids = fx.stub_pids()
            deadline = time.monotonic() + 0.5
            alive = sorted(pid for pid in stub_pids if Path(f"/proc/{pid}").exists())
            while alive and time.monotonic() < deadline:
                time.sleep(0.02)
                alive = sorted(pid for pid in stub_pids if Path(f"/proc/{pid}").exists())
            ac.check(not alive, f"hung Docker helper survived broken-pipe shutdown: {alive}")
            stderr = proc.stderr.read() if proc.stderr is not None else b""
            ac.check(b"Traceback" not in stderr, f"broken pipe during hung Docker produced a crash: {stderr!r}")
            return "broken pipe during hung Docker stops watch and cancels the helper promptly", {
                "broken_pipe_code": broken_code,
                "elapsed": round(elapsed, 3),
                "stub_pids": stub_pids,
            }
        finally:
            if proc.poll() is None:
                stop_group(proc, signal.SIGKILL, timeout=1.0)


def check_errors(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    cases = [
        ["--once", "--watch"],
        ["processes", "--json", "--limit", "0"],
        ["processes", "--json", "--limit", "abc"],
        ["--refresh", "0s"],
        ["--refresh", "soon"],
        ["--history", "2m"],
        ["--docker", "sometimes"],
        ["--bogus"],
        ["processes", "docker"],
        ["--limit", "2"],
        ["--watch", "processes"],
    ]
    observed: list[dict[str, Any]] = []
    with ctx.fixture() as fx:
        for args in cases:
            fx.clear_logs()
            res = run_candidate(ctx, fx, args, timeout=3.0)
            ac.check(not res.timed_out, f"{args}: timed out instead of failing")
            ac.check(res.returncode not in (0, None), f"{args}: expected nonzero status, got {res.returncode}")
            ac.check(res.stdout == b"", f"{args}: invalid invocation wrote stdout {res.stdout!r}")
            ac.check(res.stderr.strip() != b"", f"{args}: missing stderr message")
            ac.assert_no_ansi(res.stderr, f"{args} stderr")
            ac.check(b"Traceback" not in res.stderr, f"{args}: stderr leaked crash traceback")
            ac.check(fx.docker_activity_count() == 0, f"{args}: invalid invocation contacted Docker: {fx.socket_requests()!r} {fx.docker_calls()!r}")
            ac.check(not fx.df_calls(), f"{args}: invalid invocation invoked df")
            observed.append({"args": args, "code": res.returncode, "stderr_bytes": len(res.stderr)})
        # Each message should name the offending option/limit/conflict where applicable.
        by_args = {tuple(item["args"]): item for item in observed}
        ac.check(by_args[("--once", "--watch")]["stderr_bytes"] > 0, "conflicting modes nil message")
    return f"{len(cases)} invalid invocations fail with empty stdout and useful stderr", {"cases": observed}


def check_missing_docker(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture(include_docker=False) as fx:
        res = run_candidate(ctx, fx, ["--json"], timeout=6.0)
        ac.check(res.returncode == 0, f"missing Docker made --json fail: exit {res.returncode} stderr={res.stderr!r}")
        record = parse_single_record(res, "missing-docker --json")
        ac.check("docker" in record["sources"], "docker source missing from report")
        docker = record["sources"]["docker"]
        if ctx.native_docker:
            ac.check(not (fx.bin_dir / "docker").exists(), "native fixture unexpectedly provided a docker CLI stub")
            ac.check(docker["status"] == "ok", f"missing CLI alone made native Docker source {docker['status']!r}: {docker}")
            ac.check(docker["fresh"] is True, "missing CLI native Docker source is not fresh")
            names = [c["name"] for c in record.get("docker", {}).get("containers", [])]
            ac.check("prod-alpha-0001" in names, f"missing CLI native Docker inventory missing: {names}")
            ac.check(fx.socket_requests(), "missing CLI native Docker did not use the recording socket")
            ac.check(not fx.docker_calls(), "missing CLI native Docker invoked a helper")
            return "missing Docker CLI alone is not an error for the native socket collector", {"docker": docker, "names": names}
        ac.check(docker["status"] in ("unavailable", "collecting"), f"missing Docker status {docker['status']!r}")
        ac.check(docker["last_success"] is None and docker["age_seconds"] is None, "missing Docker fabricated success/age")
        ac.check(docker["fresh"] is False, "missing Docker reported fresh")
        ac.check(isinstance(docker["reason"], str) and docker["reason"], "missing Docker lacks a safe reason")
        ac.check(record.get("docker", {}).get("containers", []) == [], "missing Docker returned non-empty containers")
        return "missing Docker is an optional source failure, not a report failure", {"docker": docker}


# ---------------------------------------------------------------------------
# C3: configuration precedence and safety
# ---------------------------------------------------------------------------


def check_config_absent(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        before = ac.snapshot_tree(fx.root)
        res = run_candidate(ctx, fx, ["--json", "--docker", "off"])
        ac.check(res.returncode == 0, f"--json failed without config: {res.stderr!r}")
        record = parse_single_record(res, "config-absent --json")
        ac.check(record["scope"]["command"] == "monitor", "unexpected scope")
        after = ac.snapshot_tree(fx.root)
        # Stub logs are expected; configuration/work trees must not gain files.
        for sub in ("xdg", "home", "work"):
            b = {k: v for k, v in before.items() if k.startswith(sub + "/")}
            a = {k: v for k, v in after.items() if k.startswith(sub + "/")}
            ac.check(b == a, f"absent config launch created files under {sub}: {a.keys() - b.keys()}")
        ac.check(not (fx.xdg / "bloodstat" / "config.toml").exists(), "candidate generated a config file")
        ac.check(fx.docker_activity_count() == 0, "--docker off contacted Docker despite disabled config")
        return "missing config is normal and no config file is generated", {}


def check_config_valid_and_precedence(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture(df_used_kb=75000, df_avail_kb=25000) as fx:
        valid = (
            '[general]\n'
            'refresh = "500ms"\n'
            'history = "1m"\n'
            '\n'
            '[collectors]\n'
            'docker = "off"\n'
            '\n'
            '[thresholds]\n'
            'disk_warning = 70\n'
            'disk_critical = 90\n'
            'memory_available_warning = 20\n'
            'memory_available_critical = 10\n'
            'cpu_warning = 80\n'
            'cpu_critical = 95\n'
        )
        xdg_cfg = fx.write_config(valid, "xdg")
        # HOME config is malformed: XDG precedence must avoid reading it.
        fx.write_config("[general]\nrefresh = \"broken\"\n", "home")

        res = run_candidate(ctx, fx, ["--json"], timeout=6.0)
        ac.check(res.returncode == 0, f"valid XDG config failed: exit {res.returncode} stderr={res.stderr!r}")
        record = parse_single_record(res, "config-valid --json")
        docker = record["sources"]["docker"]
        ac.check(docker["status"] == "disabled", f"config docker=off not honored: {docker}")
        ac.check(docker["last_success"] is None and docker["age_seconds"] is None, "disabled docker has timestamps")
        ac.check(fx.docker_activity_count() == 0,
                 f"docker=off contacted Docker: socket={fx.socket_requests()!r} cli={fx.docker_calls()!r}")

        diag_res = run_candidate(ctx, fx, ["diagnose", "--json"], timeout=6.0)
        ac.check(diag_res.returncode == 0, f"diagnose with valid config failed: {diag_res.stderr!r}")
        diag = parse_single_record(diag_res, "config-valid diagnose")
        disk_findings = [d for d in diag.get("diagnostics", []) if d.get("code") == "DISK_USAGE_HIGH"]
        ac.check(bool(disk_findings), f"75% disk pressure did not trigger configured DISK_USAGE_HIGH: {diag.get('diagnostics')}")
        finding = disk_findings[0]
        ac.check(finding["severity"] == "warning", f"disk finding severity {finding['severity']!r}, expected warning")
        ac.check(abs(float(finding["threshold"]) - 70.0) <= 0.01, f"config threshold not applied: {finding['threshold']}")
        ac.check(abs(float(finding["observed_value"]) - 75.0) <= 0.1, f"disk observed value {finding['observed_value']}")

        # CLI override wins over valid TOML: --docker auto re-enables Docker.
        fx.clear_logs()
        override = run_candidate(ctx, fx, ["--json", "--docker", "auto"], timeout=6.0)
        ac.check(override.returncode == 0, f"CLI --docker auto override failed: {override.stderr!r}")
        override_record = parse_single_record(override, "config-precedence --json")
        ac.check(override_record["sources"]["docker"]["status"] == "ok",
                 f"CLI --docker auto did not override config docker=off: {override_record['sources']['docker']}")
        if ctx.native_docker:
            ac.check(bool(fx.socket_requests()), "CLI --docker auto did not contact the recording Docker socket")
            ac.check(not fx.docker_calls(), "CLI --docker auto invoked the docker CLI trap")
        else:
            ac.check(bool(fx.docker_calls()), "CLI --docker auto did not invoke the docker stub")
        names = [c["name"] for c in override_record.get("docker", {}).get("containers", [])]
        ac.check("prod-alpha-0001" in names, f"docker container fixture missing: {names}")

        # Opposite direction: config auto, CLI off.
        fx.write_config('[collectors]\ndocker = "auto"\n', "xdg")
        fx.clear_logs()
        off = run_candidate(ctx, fx, ["--json", "--docker", "off"], timeout=6.0)
        ac.check(off.returncode == 0, f"CLI --docker off override failed: {off.stderr!r}")
        off_record = parse_single_record(off, "config-precedence-off --json")
        ac.check(off_record["sources"]["docker"]["status"] == "disabled", "CLI --docker off did not override config")
        ac.check(fx.docker_activity_count() == 0,
                 f"CLI --docker off contacted Docker: socket={fx.socket_requests()!r} cli={fx.docker_calls()!r}")
        return "valid TOML applies thresholds/collectors; CLI overrides file; XDG wins over HOME", {
            "xdg_config": str(xdg_cfg),
            "disk_diagnostic": finding,
        }


def check_config_errors(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    secret = ac.make_secret_marker("CFG")
    with ctx.fixture() as fx:
        cases: list[tuple[str, str, list[str], list[str], list[str]]] = [
            ("malformed-line", '[general]\nrefresh = "3s"\nthis is not toml\n', ["--json"], [str(fx.xdg / "bloodstat" / "config.toml"), "3"], []),
            ("secret-value", f'[general]\nrefresh = "{secret}"\n', ["--json"], ["refresh"], [secret]),
            ("inverted-order", "[thresholds]\ndisk_warning = 95\ndisk_critical = 80\n", ["--json"], [], []),
            ("percent-range", "[thresholds]\nmemory_available_warning = 150\n", ["--json"], ["memory_available_warning"], []),
            ("duplicate-key", "[general]\nrefresh = \"3s\"\nrefresh = \"4s\"\n", ["--json"], ["refresh"], []),
            ("unknown-key", "[general]\nmystery = \"1s\"\n", ["--json"], ["mystery"], []),
        ]
        observed: list[dict[str, Any]] = []
        for name, text, args, must_contain, must_not_contain in cases:
            cfg_path = fx.write_config(text, "xdg")
            fx.clear_logs()
            res = run_candidate(ctx, fx, args, timeout=4.0)
            ac.check(res.returncode not in (0, None), f"{name}: expected nonzero exit, got {res.returncode}")
            ac.check(res.stdout == b"", f"{name}: invalid config wrote stdout {res.stdout!r}")
            ac.assert_no_ansi(res.stderr, f"{name} stderr")
            err_text = res.stderr.decode("utf-8", "replace")
            ac.check(err_text.strip() != "", f"{name}: missing stderr detail")
            ac.check(str(cfg_path) in err_text or str(cfg_path.resolve()) in err_text,
                     f"{name}: stderr did not identify config path {cfg_path}: {err_text!r}")
            for token in must_contain:
                ac.check(token in err_text, f"{name}: stderr missing {token!r}: {err_text!r}")
            if name == "inverted-order":
                ac.check(("threshold" in err_text.lower()) or ("disk_warning" in err_text) or ("order" in err_text.lower()),
                         f"{name}: stderr does not explain threshold ordering: {err_text!r}")
            for token in must_not_contain:
                ac.check(token not in err_text, f"{name}: stderr echoed raw secret {token!r}: {err_text!r}")
            ac.check(fx.docker_activity_count() == 0 and not fx.df_calls(), f"{name}: invalid config collected data")
            observed.append({"case": name, "code": res.returncode, "stderr_bytes": len(res.stderr)})

        # Invalid CLI override with a secret value: fail safely and name the override.
        fx.write_config("[general]\nrefresh = \"3s\"\n", "xdg")
        cli_secret = ac.make_secret_marker("CLI")
        fx.clear_logs()
        bad_cli = run_candidate(ctx, fx, ["--json", "--refresh", cli_secret], timeout=4.0)
        ac.check(bad_cli.returncode not in (0, None), "invalid --refresh unexpectedly succeeded")
        ac.check(bad_cli.stdout == b"", "invalid --refresh wrote stdout")
        err_text = bad_cli.stderr.decode("utf-8", "replace")
        ac.check("--refresh" in err_text, f"invalid override stderr did not name --refresh: {err_text!r}")
        ac.check(cli_secret not in err_text, f"invalid override echoed raw value {cli_secret!r}")
        ac.check(fx.docker_activity_count() == 0 and not fx.df_calls(), "invalid override collected data")
        return f"{len(cases) + 1} malformed/invalid configs fail safely without secret echo", {"cases": observed}


# ---------------------------------------------------------------------------
# J1: JSON schema, scoped reports and streams
# ---------------------------------------------------------------------------


def check_json_monitor(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture(df_used_kb=60000, df_avail_kb=40000) as fx:
        res = run_candidate(ctx, fx, ["--json"], timeout=6.0)
        ac.check(res.returncode == 0, f"--json exit {res.returncode} stderr={res.stderr!r}")
        ac.assert_machine_clean(res.stderr, "--json stderr")
        record = parse_single_record(res, "--json")
        ac.check(record["scope"]["command"] == "monitor" and record["scope"]["limit"] is None, f"bad scope: {record['scope']}")
        for key in ac.SOURCE_KEYS:
            ac.check(key in record["sources"], f"--json sources missing {key}")
        for section in ("host", "network", "storage", "processes", "docker"):
            ac.check(section in record, f"--json missing section {section}")
        procs = record["processes"]
        ac.check(procs["returned"] == len(procs["records"]), "monitor returned count mismatch")
        ac.assert_process_order(procs["records"])
        docker_names = [c["name"] for c in record["docker"]["containers"]]
        ac.check("prod-alpha-0001" in docker_names, f"fixture container missing: {docker_names}")
        mounts = record["storage"]["mounts"]
        root = [m for m in mounts if m.get("mount_point") == "/"]
        ac.check(bool(root), f"root mount missing: {[m.get('mount_point') for m in mounts]}")
        ac.check(abs(float(root[0]["used_percent"]) - 60.0) <= 0.1, f"root used_percent {root[0]['used_percent']}")
        if ctx.native_docker:
            targets = fx.native_server.targets()
            ac.check("/version" in targets, f"native monitor JSON skipped discovery: {targets}")
            ac.check("/v1.56/containers/json?all=1" in targets, f"native monitor JSON skipped versioned inventory: {targets}")
            ac.check(not fx.docker_calls(), "native monitor JSON invoked the docker CLI trap")
        return "monitor --json is one schema-v1 line with all sources and sections", {
            "sources": sorted(record["sources"].keys()),
            "process_total": procs["total"],
        }


def check_watch_json(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        proc = start_candidate(ctx, fx, ["--watch", "--json", "--refresh", "200ms", "--docker", "off"])
        try:
            data = read_bytes_until(proc, lambda b: b.count(b"\n") >= 3, timeout=5.0)
            ac.check(data.count(b"\n") >= 3, f"watch --json emitted fewer than 3 complete lines: {data!r}")
            ac.assert_machine_clean(data, "watch --json stdout")
            lines = [line for line in data.split(b"\n") if line.strip()]
            ac.check(len(lines) >= 3, "watch --json produced empty lines")
            timestamps: list[str] = []
            for index, line in enumerate(lines[:3]):
                ac.check(not line.lstrip().startswith(b"["), "NDJSON must not be enclosed in an array")
                rec = ac.parse_json_strict(line)
                ac.validate_schema_or_raise(rec)
                ac.assert_source_invariants(rec)
                ac.assert_diagnostic_order(rec)
                ac.check(rec["scope"]["command"] == "monitor" and rec["scope"]["limit"] is None, "watch --json wrong scope")
                timestamps.append(rec["sampled_at"])
            parsed_times = [datetime.fromisoformat(ts.replace("Z", "+00:00")) for ts in timestamps]
            ac.check(parsed_times == sorted(parsed_times), f"watch --json sampled_at went backwards: {timestamps}")
            code, stderr = stop_group(proc, signal.SIGINT, timeout=2.5)
            ac.check(code is not None, "watch --json did not stop on SIGINT")
            ac.check(b"Traceback" not in stderr, f"watch --json crashed on SIGINT: {stderr!r}")
        finally:
            if proc.poll() is None:
                stop_group(proc, signal.SIGKILL, timeout=1.0)
        ac.check(fx.docker_activity_count() == 0, "watch --json --docker off contacted Docker")
        return "watch --json emits independently valid NDJSON lines and stops on SIGINT", {
            "lines": len(lines),
            "sampled_at": timestamps,
            "sigint_code": code,
        }


def check_processes_json(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        limited = run_candidate(ctx, fx, ["processes", "--json", "--limit", "5"], timeout=6.0)
        ac.check(limited.returncode == 0, f"processes --limit failed: {limited.stderr!r}")
        rec = parse_single_record(limited, "processes --json --limit 5")
        ac.check(rec["scope"]["command"] == "processes" and rec["scope"]["limit"] == 5, f"wrong scope: {rec['scope']}")
        ac.check(set(rec["sources"]) == {"processes"}, f"scoped processes sources: {list(rec['sources'])}")
        for section in ("host", "network", "storage", "docker", "diagnostics", "coverage"):
            if section in ("diagnostics", "coverage"):
                ac.check(section in rec, f"processes report missing {section}")
            else:
                ac.check(section not in rec, f"processes report unexpectedly includes {section}")
        procs = rec["processes"]
        ac.check(procs["returned"] == len(procs["records"]), "returned != len(records)")
        ac.check(procs["returned"] <= 5, f"limit not applied: returned {procs['returned']}")
        ac.check(procs["total"] >= procs["returned"], "total < returned")
        ac.assert_process_order(procs["records"])
        for row in procs["records"]:
            ac.check(row["id"] == f"process:{row['pid']}:{row['start_time_ticks']}", f"bad process id {row['id']!r}")

        unlimited = run_candidate(ctx, fx, ["processes", "--json"], timeout=6.0)
        ac.check(unlimited.returncode == 0, f"processes --json failed: {unlimited.stderr!r}")
        full = parse_single_record(unlimited, "processes --json")
        ac.check(full["scope"]["command"] == "processes" and full["scope"]["limit"] is None, f"wrong unlimited scope: {full['scope']}")
        ac.assert_process_order(full["processes"]["records"])
        ac.check(full["processes"]["returned"] == len(full["processes"]["records"]), "unlimited returned mismatch")
        return "processes reports sort before limiting and keep stable process identities", {
            "limited_total": procs["total"],
            "limited_returned": procs["returned"],
            "unlimited_total": full["processes"]["total"],
        }


def check_docker_json(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        ok = run_candidate(ctx, fx, ["docker", "--json"], timeout=6.0)
        ac.check(ok.returncode == 0, f"docker --json failed: {ok.stderr!r}")
        rec = parse_single_record(ok, "docker --json")
        ac.check(rec["scope"]["command"] == "docker" and rec["scope"]["limit"] is None, f"wrong scope: {rec['scope']}")
        ac.check(set(rec["sources"]) == {"docker"}, f"scoped docker sources: {list(rec['sources'])}")
        ac.check(rec["sources"]["docker"]["status"] == "ok", f"docker status {rec['sources']['docker']}")
        names = [c["name"] for c in rec["docker"]["containers"]]
        ac.check("prod-alpha-0001" in names and "prod-alpha-0002" in names, f"containers: {names}")
        for c in rec["docker"]["containers"]:
            ac.check(c["resource_id"] == f"container:{c['name']}", f"bad container id {c['resource_id']}")

        fx.set_docker_mode("empty")
        empty = run_candidate(ctx, fx, ["docker", "--json"], timeout=6.0)
        ac.check(empty.returncode == 0, f"docker empty failed: {empty.stderr!r}")
        empty_rec = parse_single_record(empty, "docker empty --json")
        ac.check(empty_rec["sources"]["docker"]["status"] == "ok", "successful empty docker collection reported not-ok")
        ac.check(empty_rec["docker"]["containers"] == [], "empty docker collection returned containers")

        fx.set_docker_mode("denied")
        denied = run_candidate(ctx, fx, ["docker", "--json"], timeout=6.0)
        ac.check(denied.returncode == 0, f"docker denied should not fail report: exit {denied.returncode} {denied.stderr!r}")
        denied_rec = parse_single_record(denied, "docker denied --json")
        ds = denied_rec["sources"]["docker"]
        ac.check(ds["status"] in ("unavailable", "collecting"), f"denied docker status {ds}")
        ac.check(ds["fresh"] is False, "denied docker reported fresh")
        ac.check(denied_rec["docker"]["containers"] == [], "denied docker returned containers")

        fx.set_docker_mode("ok")
        fx.clear_logs()
        disabled = run_candidate(ctx, fx, ["docker", "--json", "--docker", "off"], timeout=6.0)
        ac.check(disabled.returncode == 0, f"docker disabled failed: {disabled.stderr!r}")
        dis_rec = parse_single_record(disabled, "docker disabled --json")
        ac.check(dis_rec["sources"]["docker"]["status"] == "disabled", f"disabled status {dis_rec['sources']['docker']}")
        ac.check(dis_rec["sources"]["docker"]["last_success"] is None, "disabled docker has last_success")
        ac.check(dis_rec["sources"]["docker"]["age_seconds"] is None, "disabled docker has age_seconds")
        ac.check(fx.docker_activity_count() == 0,
                 f"disabled docker contacted Docker: socket={fx.socket_requests()!r} cli={fx.docker_calls()!r}")

        fx.set_docker_mode("hostile")
        hostile = run_candidate(ctx, fx, ["docker", "--json"], timeout=6.0)
        ac.check(hostile.returncode == 0, f"hostile docker names failed: {hostile.stderr!r}")
        ac.assert_machine_clean(hostile.stdout, "hostile docker stdout")
        hostile_rec = parse_single_record(hostile, "docker hostile --json")
        for c in hostile_rec["docker"]["containers"]:
            ac.check("\x1b" not in c["name"] and "\x1b" not in c["status"], f"hostile text not sanitized: {c!r}")
        ac.assert_no_markers(hostile.stdout, [ndf.SOCKET_LABEL_MARKER, ndf.SOCKET_PAYLOAD_MARKER,
                                              ndf.SOCKET_ENV_MARKER, ndf.SOCKET_ARG_MARKER], "hostile docker stdout")
        if ctx.native_docker:
            ac.check(not fx.docker_calls(), "native docker JSON invoked the docker CLI trap")
            for item in fx.socket_requests():
                ac.check(item["method"] == "GET", f"non-GET Docker socket request: {item!r}")
                ac.check(item["kind"] in ("version", "inventory", "inspect", "stats"),
                         f"unexpected Docker socket target: {item!r}")
        return "docker reports distinguish ok/empty/denied/disabled and strip hostile text", {
            "ok_names": names,
            "denied_status": ds["status"],
        }


def check_storage_parity(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture(df_used_kb=90000, df_avail_kb=10000) as fx:
        storage = run_candidate(ctx, fx, ["storage", "--json"], timeout=6.0)
        ac.check(storage.returncode == 0, f"storage --json failed: {storage.stderr!r}")
        rec = parse_single_record(storage, "storage --json")
        ac.check(rec["scope"]["command"] == "storage" and rec["scope"]["limit"] is None, f"wrong scope: {rec['scope']}")
        ac.check(set(rec["sources"]) == {"storage_mounts", "storage_devices"},
                 f"storage report source keys: {list(rec['sources'])}")
        mounts = rec["storage"]["mounts"]
        root = [m for m in mounts if m.get("mount_point") == "/"]
        ac.check(bool(root), f"storage report missing root mount: {mounts}")
        m = root[0]
        ac.check(abs(int(m["used_bytes"]) - 90000 * 1024) <= 1024, f"used bytes {m['used_bytes']}")
        ac.check(abs(int(m["available_bytes"]) - 10000 * 1024) <= 1024, f"available bytes {m['available_bytes']}")
        ac.check(abs(float(m["used_percent"]) - 90.0) <= 0.1, f"used_percent {m['used_percent']}")

        diag_res = run_candidate(ctx, fx, ["diagnose", "--json"], timeout=6.0)
        ac.check(diag_res.returncode == 0, f"diagnose --json failed: {diag_res.stderr!r}")
        diag = parse_single_record(diag_res, "diagnose --json")
        ac.check(diag["scope"]["command"] == "diagnose" and diag["scope"]["limit"] is None, f"wrong scope: {diag['scope']}")
        for key in ac.SOURCE_KEYS:
            ac.check(key in diag["sources"], f"diagnose sources missing {key}")
        findings = [d for d in diag["diagnostics"] if d["code"] == "DISK_USAGE_HIGH"]
        ac.check(bool(findings), f"90% root disk did not produce DISK_USAGE_HIGH: {diag['diagnostics']}")
        finding = findings[0]
        ac.check(finding["severity"] == "warning", f"90% with defaults should be warning, got {finding['severity']}")
        ac.check(abs(float(finding["observed_value"]) - 90.0) <= 0.1, f"observed {finding['observed_value']}")
        ac.check(abs(float(finding["threshold"]) - 80.0) <= 0.01, f"threshold {finding['threshold']}")
        ac.check("diagnostics" in diag and "storage" not in diag, "diagnose should expose diagnostics, not metric sections")

        plain = run_candidate(ctx, fx, ["--once"], timeout=6.0)
        ac.check(plain.returncode == 0, f"--once parity run failed: {plain.stderr!r}")
        ac.assert_machine_clean(plain.stdout, "parity --once")
        text = plain.stdout.decode("utf-8", "replace")
        ac.check("90" in text, f"plain output did not show same 90% disk fixture: {text[:400]!r}")
        ac.check(("DISK_USAGE_HIGH" in text) or ("WARN" in text) or ("warning" in text.lower()),
                 f"plain output did not show the disk pressure finding: {text[:400]!r}")
        return "storage/diagnose JSON and plain output agree on the deterministic disk pressure fixture", {
            "disk_used_percent": m["used_percent"],
            "finding": finding,
        }


def check_diagnose_cold(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture(df_used_kb=50000, df_avail_kb=50000) as fx:
        res = run_candidate(ctx, fx, ["diagnose", "--json", "--docker", "off"], timeout=6.0)
        ac.check(res.returncode == 0, f"diagnose --json failed: {res.stderr!r}")
        rec = parse_single_record(res, "diagnose cold --json")
        ac.check(rec["scope"]["command"] == "diagnose" and rec["scope"]["limit"] is None, f"wrong scope: {rec['scope']}")
        ac.check(set(rec["sources"]) == set(ac.SOURCE_KEYS), f"diagnose source set: {sorted(rec['sources'])}")
        ac.check(rec["sources"]["docker"]["status"] == "disabled", "diagnose did not report disabled Docker")
        ac.check(fx.docker_activity_count() == 0, "cold diagnose --docker off contacted Docker")
        coverage = rec["coverage"]
        ac.check(isinstance(coverage, list) and len(coverage) > 0, "cold diagnose returned no coverage")
        sustained_codes = {"CPU_USAGE_HIGH", "LOAD_PER_CORE_HIGH"}
        covered_codes = {c["code"] for c in coverage}
        for code in sustained_codes:
            matching = [c for c in coverage if c["code"] == code]
            ac.check(bool(matching), f"coverage missing sustained rule {code}")
            for item in matching:
                ac.check(not (item["status"] == "evaluated" and item["fresh"] is True),
                         f"cold one-shot claimed {code} evaluated on insufficient history: {item}")
        for item in coverage:
            ac.check(item["reason"] and isinstance(item["reason"], str), "coverage entry missing safe reason")
            ac.check(item["status"] in ("evaluated", "waiting", "stale", "unavailable", "disabled", "optional_absent"),
                     f"bad coverage status {item['status']!r}")
        return "cold diagnose exposes waiting/insufficient-history coverage instead of claiming sustained health", {
            "coverage_count": len(coverage),
            "sustained_codes": sorted(c for c in covered_codes if c in sustained_codes),
        }


# ---------------------------------------------------------------------------
# P2: privacy, secret markers, remote context and writes
# ---------------------------------------------------------------------------


def check_privacy_markers(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    env_marker = ac.make_secret_marker("ENV")
    cfg_marker = ac.make_secret_marker("CFG")
    remote_marker = ac.make_secret_marker("REMOTE")
    with ctx.fixture() as fx:
        before = {sub: ac.snapshot_tree(root) for sub, root in (("xdg", fx.xdg), ("home", fx.home), ("work", fx.work))}
        env_extra = {
            "BLOODSTAT_ACCEPTANCE_ENV_SECRET": env_marker,
            "DOCKER_HOST": f"tcp://user:{remote_marker}@127.0.0.1:9",
            "DOCKER_CONTEXT": remote_marker,
        }
        markers = [env_marker, cfg_marker, remote_marker]
        outputs: dict[str, bytes] = {}
        for label, args in (
            ("monitor-json", ["--json"]),
            ("once", ["--once"]),
            ("diagnose-json", ["diagnose", "--json"]),
            ("docker-json", ["docker", "--json"]),
            ("storage-json", ["storage", "--json"]),
        ):
            res = run_candidate(ctx, fx, args, timeout=6.0, env_extra=env_extra)
            ac.check(res.returncode == 0, f"{label}: remote DOCKER_HOST made valid report fail: {res.returncode} {res.stderr!r}")
            ac.assert_machine_clean(res.stdout, f"{label} stdout")
            ac.assert_no_markers(res.stdout, markers, f"{label} stdout")
            ac.assert_no_markers(res.stderr, markers, f"{label} stderr")
            outputs[label] = res.stdout
            if label in ("monitor-json", "diagnose-json"):
                rec = ac.parse_json_strict(res.stdout)
                ac.validate_schema_or_raise(rec)
                ds = rec["sources"]["docker"]
                ac.check(ds["status"] in ("unavailable", "collecting", "ok", "disabled"),
                         f"{label}: unexpected docker status {ds}")
                if ds["status"] != "ok":
                    ac.check(ds["fresh"] is False, f"{label}: remote docker reported fresh")
                ac.assert_no_markers(json.dumps(rec, sort_keys=True), markers, f"{label} parsed record")
        if ctx.native_docker:
            ac.check(not fx.socket_connections(),
                     f"remote/mismatched Docker env contacted the recording socket: {fx.socket_requests()!r}")
            ac.check(not fx.docker_calls(), "native candidate invoked the docker CLI trap")
        for call in fx.docker_calls():
            args = call.get("argv") or []
            if args and args[0] == "context":
                continue
            host = call.get("host") or ""
            ac.check(not (host.startswith("tcp://") or host.startswith("ssh://")),
                     f"candidate invoked docker with remote endpoint host={host!r}")
            ac.assert_no_markers(json.dumps(call), markers, "docker stub call log")

        # Invalid config containing a secret value must not echo it.
        fx.write_config(f'[general]\nrefresh = "{cfg_marker}"\n', "xdg")
        bad = run_candidate(ctx, fx, ["--json"], timeout=4.0, env_extra=env_extra)
        ac.check(bad.returncode not in (0, None), "secret-bearing invalid config unexpectedly succeeded")
        ac.assert_no_markers(bad.stdout, markers, "invalid config stdout")
        ac.assert_no_markers(bad.stderr, markers, "invalid config stderr")
        # Remove config before checking no monitoring files were created.
        (fx.xdg / "bloodstat" / "config.toml").unlink()
        # Remote Docker context metadata resolving to a remote endpoint.
        fx.set_docker_mode("remote-context")
        fx.clear_logs()
        context_env = {
            "BLOODSTAT_ACCEPTANCE_ENV_SECRET": env_marker,
            "DOCKER_HOST": None,
            "DOCKER_CONTEXT": remote_marker,
        }
        context_markers = markers + ["REMOTE_SECRET"]
        remote = run_candidate(ctx, fx, ["docker", "--json"], timeout=6.0, env_extra=context_env)
        ac.check(remote.returncode == 0, f"remote context report failed: {remote.stderr!r}")
        ac.assert_machine_clean(remote.stdout, "remote-context stdout")
        ac.assert_no_markers(remote.stdout, context_markers, "remote-context stdout")
        ac.assert_no_markers(remote.stderr, context_markers, "remote-context stderr")
        rec = ac.parse_json_strict(remote.stdout)
        ac.validate_schema_or_raise(rec)
        if ctx.native_docker:
            ac.check(not fx.socket_connections(),
                     f"named remote context contacted the recording socket: {fx.socket_requests()!r}")
            ac.check(not fx.docker_calls(), "named remote context invoked the docker CLI trap")
            ac.check(rec["sources"]["docker"]["status"] == "unavailable",
                     f"named context should be unavailable: {rec['sources']['docker']}")
        for call in fx.docker_calls():
            args = call.get("argv") or []
            if args and args[0] == "context":
                continue
            host = call.get("host") or ""
            ac.check(not (host.startswith("tcp://") or host.startswith("ssh://")),
                     f"remote context led to docker invocation with host={host!r}")

        after = {sub: ac.snapshot_tree(root) for sub, root in (("xdg", fx.xdg), ("home", fx.home), ("work", fx.work))}
        ac.check(before == after, f"monitoring wrote files: {before} != {after}")
        return "synthetic argv/env/config markers and remote Docker context do not leak or write files", {
            "outputs_checked": sorted(outputs),
            "docker_calls": len(fx.docker_calls()),
        }


def check_docs_examples(_ctx: CliContext) -> tuple[str, dict[str, Any]]:
    schema = ac.load_schema()
    examples = ac.extract_json_examples()
    ac.check(len(examples) >= 5, f"docs/json.md examples missing: {len(examples)}")
    for idx, example in enumerate(examples):
        ac.validate_schema_or_raise(example, schema)
        ac.assert_source_invariants(example)
        ac.assert_diagnostic_order(example)
    return f"{len(examples)} published docs/json.md examples validate against schema-v1", {"examples": len(examples)}


# ---------------------------------------------------------------------------
# Self-check (temporary fixtures, no integrated candidate required)
# ---------------------------------------------------------------------------


def run_self_check() -> int:
    ac.self_check(verbose=True)
    with tempfile.TemporaryDirectory(prefix="bloodstat-accept-cli-self-") as tmp:
        root = Path(tmp)
        # A tiny synthetic candidate validates the CLI runner fixture plumbing for
        # help/error channels without pretending to be the integrated binary.
        stub = root / "stub_cli.py"
        stub.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "args = sys.argv[1:]\n"
            "if args == ['--help']:\n"
            "    print('Usage: bloodstat [options] [command]')\n"
            "    print('--once --watch --json --help -h processes docker storage diagnose')\n"
            "    print('Data sources: /proc, df, docker')\n"
            "    sys.exit(0)\n"
            "if '--once' in args and '--watch' in args:\n"
            "    print('bloodstat: --once cannot be combined with --watch', file=sys.stderr)\n"
            "    sys.exit(2)\n"
            "print('bloodstat: unsupported in synthetic self-check stub', file=sys.stderr)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        ctx = CliContext(candidate=stub, repo=ac.REPO, tmp_root=root)
        suite = ac.CheckSuite("acceptance_cli self-check", stub)
        suite.run("SELF.help", "synthetic --help path", lambda: check_help(ctx))
        # Only the conflict case smoke tests error capture; full matrix needs real candidate.
        def self_errors() -> tuple[str, dict[str, Any]]:
            with ctx.fixture() as fx:
                res = run_candidate(ctx, fx, ["--once", "--watch"])
                ac.check(res.returncode == 2 and res.stdout == b"" and b"--once" in res.stderr,
                         f"error capture wrong: {res}")
                return "error channel capture works", {"code": res.returncode}
        suite.run("SELF.errors", "synthetic error channel path", self_errors)
        report = suite.report(extra={"self_check": True, "evidence_eligible": False})
        report["overall"] = "pass" if suite.exit_code() == 0 else "fail"
        print("ok: acceptance_cli self-check passed" if suite.exit_code() == 0 else "failed: acceptance_cli self-check")
        return suite.exit_code()




# ---------------------------------------------------------------------------
# Native Docker socket acceptance: N1 endpoint/config matrix and N3 parity
# ---------------------------------------------------------------------------


def _native_env(fx: ac.Fixture, extra: Optional[dict[str, Optional[str]]] = None) -> dict[str, str]:
    return _merge_env(fx.env, extra)


def _run_native_wrapped(
    ctx: CliContext,
    fx: ac.Fixture,
    args: list[str],
    *,
    env_extra: Optional[dict[str, Optional[str]]] = None,
    default_socket: Path,
    timeout: float = 3.0,
) -> ac.ProcResult:
    env = _native_env(fx, env_extra)
    argv = ndf.bwrap_argv(default_socket, [str(ctx.candidate), *args])
    return ac.run_proc(argv, env=env, cwd=fx.work, timeout=timeout)


def _assert_native_unavailable(result: ac.ProcResult, label: str, markers: list[str]) -> dict[str, Any]:
    ac.check(not result.timed_out, f"{label}: blocked/timed out ({result.elapsed_ms:.0f} ms)")
    ac.check(result.returncode == 0, f"{label}: exit {result.returncode} stderr={result.stderr!r}")
    ac.assert_machine_clean(result.stdout, f"{label} stdout")
    ac.assert_no_markers(result.stdout, markers, f"{label} stdout")
    ac.assert_no_markers(result.stderr, markers, f"{label} stderr")
    record = parse_single_record(result, label)
    docker = record["sources"]["docker"]
    ac.check(docker["status"] == "unavailable", f"{label}: expected unavailable, got {docker}")
    ac.check(docker["fresh"] is False and docker["last_success"] is None and docker["age_seconds"] is None,
             f"{label}: unavailable source fabricated timestamps: {docker}")
    ac.check(record.get("docker", {}).get("containers", []) == [], f"{label}: unavailable returned containers")
    return record


def check_native_n1_endpoint_matrix(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    remote_marker = ac.make_secret_marker("N1HOST")
    context_marker = ac.make_secret_marker("N1CTX")
    markers = [remote_marker, context_marker]
    with ctx.fixture() as fx:
        ac.check(fx.native_server is not None and fx.socket_path is not None, "native fixture not enabled")
        decoy = ndf.NativeDockerServer(fx.state_dir / "decoy.sock", fixed_mode="empty").start()
        try:
            outputs: list[bytes] = []
            cases: list[dict[str, Any]] = []

            # Explicit DOCKER_HOST wins over named context; exact versioned targets.
            fx.clear_logs(); decoy.clear_events()
            res = _run_native_wrapped(
                ctx, fx, ["docker", "--json"],
                env_extra={"DOCKER_HOST": f"unix://{fx.socket_path}", "DOCKER_CONTEXT": context_marker},
                default_socket=decoy.socket_path,
            )
            ac.check(not res.timed_out and res.returncode == 0, f"valid DOCKER_HOST failed: {res.stderr!r}")
            ac.assert_no_markers(res.stdout, markers, "valid host stdout")
            ac.assert_no_markers(res.stderr, markers, "valid host stderr")
            outputs.extend([res.stdout, res.stderr])
            rec = parse_single_record(res, "N1 valid-host")
            ac.check(rec["sources"]["docker"]["status"] == "ok", f"valid DOCKER_HOST status {rec['sources']['docker']}")
            names = [c["name"] for c in rec["docker"]["containers"]]
            ac.check(names == ["prod-alpha-0001", "prod-alpha-0002"], f"valid host inventory {names}")
            reqs = fx.socket_requests()
            ac.check(reqs, "valid DOCKER_HOST did not contact the recording socket")
            ac.check([item["target"] for item in reqs] == [
                "/version", "/v1.56/containers/json?all=1",
            ], f"unexpected request targets: {[item['target'] for item in reqs]}")
            for item in reqs:
                ac.check(item["method"] == "GET", f"non-GET request: {item}")
            ac.check(decoy.connection_count() == 0, f"valid host fell back to default socket: {decoy.requests()!r}")
            ac.check(not fx.docker_calls(), "native valid host invoked docker CLI trap")
            cases.append({"case": "explicit-host-precedence", "requests": len(reqs)})

            # Off bypasses discovery even with valid/remote overrides.
            for label, args, extra in (
                ("cli-off", ["docker", "--json", "--docker", "off"],
                 {"DOCKER_HOST": f"unix://{fx.socket_path}", "DOCKER_CONTEXT": context_marker}),
                ("cli-off-remote", ["docker", "--json", "--docker", "off"],
                 {"DOCKER_HOST": f"tcp://user:{remote_marker}@127.0.0.1:9"}),
            ):
                fx.clear_logs(); decoy.clear_events()
                off = _run_native_wrapped(ctx, fx, args, env_extra=extra, default_socket=decoy.socket_path)
                ac.check(not off.timed_out and off.returncode == 0, f"{label} failed: {off.stderr!r}")
                outputs.extend([off.stdout, off.stderr])
                ac.assert_no_markers(off.stdout, markers, f"{label} stdout")
                ac.assert_no_markers(off.stderr, markers, f"{label} stderr")
                off_rec = parse_single_record(off, f"N1 {label}")
                ds = off_rec["sources"]["docker"]
                ac.check(ds["status"] == "disabled" and ds["last_success"] is None and ds["age_seconds"] is None,
                         f"{label}: bad disabled source {ds}")
                ac.check(fx.docker_activity_count() == 0 and decoy.connection_count() == 0,
                         f"{label}: off mode contacted Docker fixture/decoy {fx.socket_requests()} {decoy.requests()}")
                cases.append({"case": label, "status": ds["status"]})

            # Successful empty inventory is distinct from unavailable.
            fx.set_docker_mode("empty")
            fx.clear_logs(); decoy.clear_events()
            empty = _run_native_wrapped(
                ctx, fx, ["docker", "--json"],
                env_extra={"DOCKER_HOST": f"unix://{fx.socket_path}"},
                default_socket=decoy.socket_path,
            )
            ac.check(not empty.timed_out and empty.returncode == 0, f"empty inventory failed: {empty.stderr!r}")
            outputs.extend([empty.stdout, empty.stderr])
            empty_rec = parse_single_record(empty, "N1 empty")
            ac.check(empty_rec["sources"]["docker"]["status"] == "ok",
                     f"empty inventory not ok: {empty_rec['sources']['docker']}")
            ac.check(empty_rec["docker"]["containers"] == [], "empty inventory returned rows")
            ac.check(fx.socket_requests() and decoy.connection_count() == 0 and not fx.docker_calls(),
                     "empty inventory contacted wrong endpoint or CLI")
            cases.append({"case": "empty-inventory", "status": "ok"})
            fx.set_docker_mode("ok")

            # Reject remote, unsupported and malformed endpoints without fallback or secret echo.
            long_path = "unix:///" + ("a" * 110)
            rejected = [
                ("tcp-remote", f"tcp://user:{remote_marker}@203.0.113.10:2375"),
                ("ssh-remote", f"ssh://user:{remote_marker}@203.0.113.10:22"),
                ("http-remote", f"http://user:{remote_marker}@203.0.113.10:2375"),
                ("https-remote", f"https://user:{remote_marker}@example.invalid"),
                ("unsupported-npipe", "npipe:////./pipe/docker_engine"),
                ("unsupported-fd", "fd://3"),
                ("relative-unix", "unix://relative.sock"),
                ("space-path", f"unix:///tmp/bad path {remote_marker}"),
                ("long-path", long_path),
                ("empty-host", ""),
                ("whitespace-host", "   "),
            ]
            for label, value in rejected:
                fx.clear_logs(); decoy.clear_events()
                env_extra = {"DOCKER_HOST": value, "DOCKER_CONTEXT": "default"}
                res = _run_native_wrapped(
                    ctx, fx, ["docker", "--json"], env_extra=env_extra,
                    default_socket=decoy.socket_path, timeout=2.5,
                )
                outputs.extend([res.stdout, res.stderr])
                _assert_native_unavailable(res, f"N1 reject {label}", markers)
                ac.check(fx.socket_requests() == [] and decoy.connection_count() == 0,
                         f"{label}: rejected endpoint contacted a socket: fixture={fx.socket_requests()} default={decoy.requests()}")
                ac.check(not fx.docker_calls(), f"{label}: rejected endpoint invoked docker CLI")
                cases.append({"case": label, "elapsed_ms": round(res.elapsed_ms, 1)})

            # Named context without explicit host rejects without using default or config.
            fx.clear_logs(); decoy.clear_events()
            ctx_res = _run_native_wrapped(
                ctx, fx, ["docker", "--json"],
                env_extra={"DOCKER_HOST": None, "DOCKER_CONTEXT": context_marker},
                default_socket=decoy.socket_path,
            )
            outputs.extend([ctx_res.stdout, ctx_res.stderr])
            _assert_native_unavailable(ctx_res, "N1 named-context", markers)
            ac.check(decoy.connection_count() == 0 and not fx.docker_calls(),
                     "named context contacted default socket or docker CLI")
            cases.append({"case": "named-context"})

            # Missing path and regular-file endpoint do not substitute the default socket.
            missing_path = fx.state_dir / "missing.sock"
            regular_path = fx.state_dir / "regular.sock"
            regular_path.write_bytes(b"synthetic-regular-file")
            for label, path in (("missing-socket", missing_path), ("regular-file-socket", regular_path)):
                fx.clear_logs(); decoy.clear_events()
                res = _run_native_wrapped(
                    ctx, fx, ["docker", "--json"],
                    env_extra={"DOCKER_HOST": f"unix://{path}"},
                    default_socket=decoy.socket_path,
                )
                outputs.extend([res.stdout, res.stderr])
                _assert_native_unavailable(res, f"N1 {label}", markers)
                ac.check(decoy.connection_count() == 0 and not fx.docker_calls(),
                         f"{label}: fell back to default socket or CLI")
                cases.append({"case": label})

            # Inaccessible socket returns unavailable without contacting default or leaking.
            denied = ndf.NativeDockerServer(fx.state_dir / "denied.sock", fixed_mode="ok").start()
            try:
                os.chmod(denied.socket_path, 0)
                fx.clear_logs(); decoy.clear_events()
                res = _run_native_wrapped(
                    ctx, fx, ["docker", "--json"],
                    env_extra={"DOCKER_HOST": f"unix://{denied.socket_path}"},
                    default_socket=decoy.socket_path,
                )
                outputs.extend([res.stdout, res.stderr])
                _assert_native_unavailable(res, "N1 denied-socket", markers)
                ac.check(decoy.connection_count() == 0 and denied.connection_count() == 0,
                         f"denied socket contacted unexpected endpoint: default={decoy.connections()} denied={denied.connections()}")
                ac.check(not fx.docker_calls(), "denied socket invoked docker CLI")
                cases.append({"case": "denied-socket"})
            finally:
                try:
                    os.chmod(denied.socket_path, 0o600)
                except OSError:
                    pass
                denied.close()

            # Missing CLI / empty PATH still succeeds through the socket, valid host output.
            empty_bin = fx.root / "empty-bin"
            empty_bin.mkdir()
            fx.clear_logs(); decoy.clear_events()
            no_cli = run_candidate(
                ctx, fx, ["docker", "--json"],
                env_extra={"PATH": str(empty_bin), "DOCKER_HOST": f"unix://{fx.socket_path}"},
                timeout=4.0,
            )
            ac.check(not no_cli.timed_out and no_cli.returncode == 0, f"empty PATH docker report failed: {no_cli.stderr!r}")
            outputs.extend([no_cli.stdout, no_cli.stderr])
            no_cli_rec = parse_single_record(no_cli, "N1 empty-PATH docker")
            ac.check(no_cli_rec["sources"]["docker"]["status"] == "ok",
                     f"empty PATH Docker source not ok: {no_cli_rec['sources']['docker']}")
            ac.check([c["name"] for c in no_cli_rec["docker"]["containers"]] == ["prod-alpha-0001", "prod-alpha-0002"],
                     "empty PATH socket inventory missing")
            ac.check(fx.socket_requests() and not fx.docker_calls(), "empty PATH did not use socket only")

            mask = run_candidate(
                ctx, fx, ["--json"],
                env_extra={"PATH": str(empty_bin), "DOCKER_HOST": f"unix://{fx.socket_path}"},
                timeout=4.0,
            )
            ac.check(not mask.timed_out and mask.returncode == 0, f"empty PATH monitor failed: {mask.stderr!r}")
            outputs.extend([mask.stdout, mask.stderr])
            ac.assert_machine_clean(mask.stdout, "empty PATH monitor stdout")
            monitor_rec = parse_single_record(mask, "N1 empty-PATH monitor")
            ac.check(bool(monitor_rec.get("host", {}).get("hostname")), "valid host output missing hostname")
            ac.check(monitor_rec["sources"]["host"]["status"] == "ok", f"host source not ok: {monitor_rec['sources']['host']}")
            ac.check(monitor_rec["sources"]["docker"]["status"] == "ok", "monitor via socket not ok")

            once = run_candidate(
                ctx, fx, ["--once"],
                env_extra={"PATH": str(empty_bin), "DOCKER_HOST": f"unix://{fx.socket_path}"},
                timeout=4.0,
            )
            ac.check(not once.timed_out and once.returncode == 0, f"empty PATH --once failed: {once.stderr!r}")
            outputs.extend([once.stdout, once.stderr])
            ac.assert_machine_clean(once.stdout, "empty PATH --once stdout")
            once_text = once.stdout.decode("utf-8", "replace")
            ac.check("CPU" in once_text and "prod-alpha-0001" in once_text, "empty PATH plain output missing host/Docker")
            ac.check(not (empty_bin / "docker").exists(), "synthetic empty PATH unexpectedly has docker")
            ac.check(not fx.docker_calls(), "empty PATH invoked docker CLI trap")
            cases.append({"case": "empty-path-host-output"})

            for blob in outputs:
                ac.assert_no_markers(blob, markers, "N1 endpoint matrix output")
                ac.assert_no_markers(blob, [ndf.SOCKET_LABEL_MARKER, ndf.SOCKET_PAYLOAD_MARKER,
                                            ndf.SOCKET_ENV_MARKER, ndf.SOCKET_ARG_MARKER,
                                            ndf.SOCKET_DENIED_BODY_MARKER], "N1 endpoint matrix payload")
            ac.check(decoy.connection_count() == 0, f"decoy default socket was contacted: {decoy.requests()!r}")
            return (
                "N1 explicit endpoint precedence, off bypass, empty inventory, rejected/missing/denied "
                "sockets, empty CLI PATH and host output use only the intended recording socket",
                {"cases": cases},
            )
        finally:
            decoy.close()


def check_native_n1_config_matrix(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    cfg_secret = ac.make_secret_marker("N1CFG")
    ctx_secret = ac.make_secret_marker("N1CTX")
    markers = [cfg_secret, ctx_secret]
    payload_markers = [ndf.SOCKET_LABEL_MARKER, ndf.SOCKET_PAYLOAD_MARKER,
                       ndf.SOCKET_ENV_MARKER, ndf.SOCKET_ARG_MARKER, ndf.SOCKET_DENIED_BODY_MARKER]
    with ctx.fixture() as fx:
        ac.check(fx.native_server is not None and fx.socket_path is not None, "native fixture not enabled")
        decoy = ndf.NativeDockerServer(fx.state_dir / "config-decoy.sock", fixed_mode="empty").start()
        try:
            cases_dir = fx.root / "n1-config-cases"
            cases_dir.mkdir()
            outputs: list[bytes] = []
            cases: list[dict[str, Any]] = []

            def run_case(
                label: str,
                env_extra: dict[str, Optional[str]],
                *,
                mount_fixture: bool,
                expect_ok: bool,
            ) -> tuple[ac.ProcResult, list[dict[str, Any]], list[dict[str, Any]]]:
                fx.clear_logs()
                decoy.clear_events()
                default_socket = fx.socket_path if mount_fixture else decoy.socket_path
                res = _run_native_wrapped(
                    ctx, fx, ["docker", "--json"], env_extra=env_extra,
                    default_socket=default_socket, timeout=2.5,
                )
                outputs.extend([res.stdout, res.stderr])
                ac.assert_no_markers(res.stdout, markers + payload_markers, f"{label} stdout")
                ac.assert_no_markers(res.stderr, markers + payload_markers, f"{label} stderr")
                fx_reqs = fx.socket_requests()
                decoy_reqs = decoy.requests()
                if expect_ok:
                    ac.check(not res.timed_out and res.returncode == 0, f"{label} failed: {res.stderr!r}")
                    rec = parse_single_record(res, f"N1 {label}")
                    ac.check(rec["sources"]["docker"]["status"] == "ok", f"{label}: not ok: {rec['sources']['docker']}")
                    ac.check([c["name"] for c in rec["docker"]["containers"]] == ["prod-alpha-0001", "prod-alpha-0002"],
                             f"{label}: wrong inventory {rec['docker']['containers']}")
                    if mount_fixture:
                        ac.check(fx_reqs, f"{label}: fixture socket not contacted")
                        ac.check(not decoy_reqs, f"{label}: decoy contacted unexpectedly")
                    else:
                        ac.check(fx_reqs, f"{label}: intended explicit socket not contacted")
                        ac.check(not decoy_reqs, f"{label}: default decoy contacted instead of explicit host")
                    for item in fx_reqs:
                        ac.check(item["method"] == "GET", f"{label}: non-GET request")
                        ac.check(item["kind"] in ("version", "inventory", "inspect", "stats"),
                                 f"{label}: unexpected target {item['target']!r}")
                else:
                    ac.check(not res.timed_out, f"{label}: config read blocked ({res.elapsed_ms:.0f} ms)")
                    ac.check(res.elapsed_ms < 2000.0, f"{label}: fail-closed resolution took {res.elapsed_ms:.0f} ms")
                    _assert_native_unavailable(res, label, markers + payload_markers)
                    ac.check(fx_reqs == [], f"{label}: fail-closed config contacted fixture socket: {fx_reqs}")
                    ac.check(not decoy_reqs, f"{label}: fail-closed config contacted default decoy: {decoy_reqs}")
                ac.check(not fx.docker_calls(), f"{label}: invoked docker CLI trap")
                cases.append({
                    "case": label,
                    "ok": expect_ok,
                    "elapsed_ms": round(res.elapsed_ms, 1),
                    "fixture_requests": len(fx_reqs),
                    "default_requests": len(decoy_reqs),
                })
                return res, fx_reqs, decoy_reqs

            # Regular client config at DOCKER_CONFIG and HOME fails closed without reading secrets.
            cfg_regular = cases_dir / "regular-config"
            cfg_regular.mkdir()
            (cfg_regular / "config.json").write_text(
                json.dumps({"auths": {"example.invalid": {"auth": cfg_secret}}, "currentContext": "prod"}),
                encoding="utf-8",
            )
            run_case(
                "docker-config-regular",
                {"DOCKER_HOST": None, "DOCKER_CONTEXT": None,
                 "DOCKER_CONFIG": str(cfg_regular), "HOME": str(fx.home)},
                mount_fixture=True, expect_ok=False,
            )
            home_cfg = cases_dir / "home-config"
            (home_cfg / ".docker").mkdir(parents=True)
            (home_cfg / ".docker" / "config.json").write_text(
                json.dumps({"credsStore": cfg_secret}), encoding="utf-8"
            )
            run_case(
                "home-docker-config-regular",
                {"DOCKER_HOST": None, "DOCKER_CONTEXT": None,
                 "DOCKER_CONFIG": None, "HOME": str(home_cfg)},
                mount_fixture=True, expect_ok=False,
            )

            # FIFO client config must never be opened/read or block resolution.
            cfg_fifo = cases_dir / "fifo-config"
            cfg_fifo.mkdir()
            fifo_path = ndf.write_fifo(cfg_fifo / "config.json")
            res_fifo, _, _ = run_case(
                "docker-config-fifo",
                {"DOCKER_HOST": None, "DOCKER_CONTEXT": None,
                 "DOCKER_CONFIG": str(cfg_fifo), "HOME": str(fx.home)},
                mount_fixture=True, expect_ok=False,
            )
            ac.check(fifo_path.exists(), "FIFO config was removed")
            res_fifo_elapsed = res_fifo.elapsed_ms

            # Symlink to an existing secret config and dangling symlink both fail closed.
            symlink_target = cases_dir / "secret-target.json"
            symlink_target.write_text(json.dumps({"auth": cfg_secret}), encoding="utf-8")
            cfg_symlink = cases_dir / "symlink-config"
            cfg_symlink.mkdir()
            (cfg_symlink / "config.json").symlink_to(symlink_target)
            run_case(
                "docker-config-symlink",
                {"DOCKER_HOST": None, "DOCKER_CONTEXT": None,
                 "DOCKER_CONFIG": str(cfg_symlink), "HOME": str(fx.home)},
                mount_fixture=True, expect_ok=False,
            )
            cfg_dangling = cases_dir / "dangling-symlink-config"
            cfg_dangling.mkdir()
            dangling_target = cases_dir / "does-not-exist.json"
            (cfg_dangling / "config.json").symlink_to(dangling_target)
            run_case(
                "docker-config-dangling-symlink",
                {"DOCKER_HOST": None, "DOCKER_CONTEXT": None,
                 "DOCKER_CONFIG": str(cfg_dangling), "HOME": str(fx.home)},
                mount_fixture=True, expect_ok=False,
            )
            cfg_dir_entry = cases_dir / "dir-config"
            (cfg_dir_entry / "config.json").mkdir(parents=True)
            run_case(
                "docker-config-directory",
                {"DOCKER_HOST": None, "DOCKER_CONTEXT": None,
                 "DOCKER_CONFIG": str(cfg_dir_entry), "HOME": str(fx.home)},
                mount_fixture=True, expect_ok=False,
            )

            # Explicit default bypasses even a FIFO config and uses /var/run/docker.sock.
            run_case(
                "context-default-bypasses-fifo",
                {"DOCKER_HOST": None, "DOCKER_CONTEXT": "default",
                 "DOCKER_CONFIG": str(cfg_fifo), "HOME": str(fx.home)},
                mount_fixture=True, expect_ok=True,
            )

            # Provably absent client config accepts the implicit default local socket.
            cfg_absent = cases_dir / "absent-config-dir"
            run_case(
                "implicit-default-config-absent",
                {"DOCKER_HOST": None, "DOCKER_CONTEXT": None,
                 "DOCKER_CONFIG": str(cfg_absent), "HOME": str(fx.home)},
                mount_fixture=True, expect_ok=True,
            )
            # No locatable config path is ambiguous and must fail closed.
            run_case(
                "implicit-default-no-config-path",
                {"DOCKER_HOST": None, "DOCKER_CONTEXT": None,
                 "DOCKER_CONFIG": "", "HOME": ""},
                mount_fixture=True, expect_ok=False,
            )

            # Explicit DOCKER_HOST wins over config FIFO and named context and never touches default.
            run_case(
                "explicit-host-overrides-fifo-and-context",
                {"DOCKER_HOST": f"unix://{fx.socket_path}", "DOCKER_CONTEXT": ctx_secret,
                 "DOCKER_CONFIG": str(cfg_fifo), "HOME": str(fx.home)},
                mount_fixture=False, expect_ok=True,
            )

            # Effective bloodstat config docker=off skips Docker discovery despite overrides.
            fx.write_config('[collectors]\ndocker = "off"\n', "xdg")
            fx.clear_logs(); decoy.clear_events()
            res_off = _run_native_wrapped(
                ctx, fx, ["docker", "--json"],
                env_extra={"DOCKER_HOST": f"unix://{fx.socket_path}", "DOCKER_CONTEXT": ctx_secret,
                           "DOCKER_CONFIG": str(cfg_fifo)},
                default_socket=decoy.socket_path,
            )
            outputs.extend([res_off.stdout, res_off.stderr])
            ac.check(not res_off.timed_out and res_off.returncode == 0, f"config off failed: {res_off.stderr!r}")
            off_rec = parse_single_record(res_off, "N1 config-off")
            ac.check(off_rec["sources"]["docker"]["status"] == "disabled",
                     f"config docker=off not honored: {off_rec['sources']['docker']}")
            ac.check(fx.socket_requests() == [] and decoy.connection_count() == 0 and not fx.docker_calls(),
                     "config docker=off contacted Docker or blocked on FIFO config")
            cases.append({"case": "config-docker-off", "elapsed_ms": round(res_off.elapsed_ms, 1)})

            for blob in outputs:
                ac.assert_no_markers(blob, markers + payload_markers, "N1 config matrix output")
            return (
                "N1 client config file/FIFO/symlink/dangling/dir fail closed without contact or blocking; "
                "explicit default, absent-config implicit default, host precedence and config off use exact endpoints",
                {"cases": cases, "fifo_elapsed_ms": round(res_fifo_elapsed, 1)},
            )
        finally:
            try:
                decoy.close()
            except Exception:
                pass


def _read_json_lines_until(
    proc: subprocess.Popen,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    buffer = b""
    records: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.1)
        if not ready:
            if proc.poll() is not None:
                break
            continue
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            continue
        except OSError:
            break
        if not chunk:
            break
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if not line.strip():
                continue
            rec = ac.parse_json_strict(line)
            records.append(rec)
            if predicate(rec):
                return records, rec
    raise AssertionError(
        f"timed out waiting for matching watch JSON record after {timeout:.1f}s; "
        f"lines={len(records)} last={records[-1] if records else None!r}"
    )


def check_native_n3_parity(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        fx.set_docker_data(ps=ndf.N3_PS, stats=ndf.N3_STATS, inspect=ndf.N3_INSPECT)
        proc = start_candidate(ctx, fx, ["--watch", "--json", "--refresh", "500ms"])
        try:
            def ready(rec: dict[str, Any]) -> bool:
                docker = rec.get("docker", {})
                containers = {item["name"]: item for item in docker.get("containers", [])}
                if set(containers) != set(ndf.N3_EXPECTED):
                    return False
                alpha = containers["prod-alpha-0001"]
                stopped = containers["prod-alpha-0003"]
                return bool(
                    alpha.get("inspect_observed_at")
                    and alpha.get("stats_observed_at")
                    and alpha.get("cpu_percent") is not None
                    and stopped.get("inspect_observed_at")
                    and stopped.get("stats_observed_at") is None
                )

            records, record = _read_json_lines_until(proc, ready, timeout=24.0)
        finally:
            code, stderr = stop_group(proc, signal.SIGINT, timeout=2.5)
        ac.check(code is not None, "native N3 watch did not stop on SIGINT")
        ac.check(b"Traceback" not in stderr, f"native N3 watch crashed: {stderr!r}")
        for index, item in enumerate(records):
            ac.validate_schema_or_raise(item)
            ac.assert_source_invariants(item)
            ac.assert_diagnostic_order(item)
        containers = {item["name"]: item for item in record["docker"]["containers"]}
        ac.check(set(containers) == set(ndf.N3_EXPECTED), f"N3 container identities: {sorted(containers)}")
        sampled_at = datetime.fromisoformat(record["sampled_at"].replace("Z", "+00:00"))

        def age(ts: Optional[str], label: str) -> Optional[float]:
            if ts is None:
                return None
            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            value = (sampled_at - parsed).total_seconds()
            ac.check(value >= -0.01, f"{label}: observed timestamp is in the future by {value}s")
            ac.check(value <= 30.0, f"{label}: observed age {value}s exceeds bounded test window")
            return value

        ages: dict[str, dict[str, Optional[float]]] = {}
        for name, expected in ndf.N3_EXPECTED.items():
            row = containers[name]
            ac.check(row["resource_id"] == f"container:{name}", f"{name}: resource_id {row['resource_id']!r}")
            ac.check(row["id"] == ndf.full_id(expected["raw_id"]), f"{name}: id {row['id']!r}")
            ac.check(row["status"] == expected["status"], f"{name}: status {row['status']!r}")
            ac.check(row["state"] == expected["state"], f"{name}: state {row['state']!r}")
            ac.check(row["health"] == expected["health"], f"{name}: health {row['health']!r}")
            ac.check(row["restart_count"] == expected["restart_count"], f"{name}: restarts {row['restart_count']!r}")
            if expected["cpu_percent"] is None:
                ac.check(row["cpu_percent"] is None and row["memory_usage_bytes"] is None
                         and row["memory_limit_bytes"] is None,
                         f"{name}: stopped container fabricated stats {row!r}")
                ac.check(row["stats_observed_at"] is None, f"{name}: stopped container has stats timestamp")
            else:
                ac.check(row["cpu_percent"] is not None
                         and abs(float(row["cpu_percent"]) - expected["cpu_percent"]) <= 0.02,
                         f"{name}: cpu {row['cpu_percent']!r} != {expected['cpu_percent']}")
                ac.check(row["memory_usage_bytes"] == expected["memory_usage_bytes"],
                         f"{name}: memory usage {row['memory_usage_bytes']!r}")
                ac.check(row["memory_limit_bytes"] == expected["memory_limit_bytes"],
                         f"{name}: memory limit {row['memory_limit_bytes']!r}")
                ac.check(row["stats_observed_at"] is not None, f"{name}: missing stats timestamp")
            ac.check(row["inspect_observed_at"] is not None, f"{name}: missing inspect timestamp")
            ac.check(row["captured_at"] is not None, f"{name}: missing inventory timestamp")
            ages[name] = {
                "captured": age(row["captured_at"], f"{name} captured_at"),
                "stats": age(row["stats_observed_at"], f"{name} stats_observed_at"),
                "inspect": age(row["inspect_observed_at"], f"{name} inspect_observed_at"),
            }
            if expected["cpu_percent"] is not None:
                ac.check(ages[name]["stats"] is not None and ages[name]["inspect"] is not None,
                         f"{name}: running row missing stats/inspect age")
                stats_dt = datetime.fromisoformat(row["stats_observed_at"].replace("Z", "+00:00"))
                captured_dt = datetime.fromisoformat(row["captured_at"].replace("Z", "+00:00"))
                inspect_dt = datetime.fromisoformat(row["inspect_observed_at"].replace("Z", "+00:00"))
                ac.check(stats_dt <= captured_dt <= inspect_dt <= sampled_at,
                         f"{name}: observed timestamps not ordered stats<=inventory<=inspect: "
                         f"{row['stats_observed_at']} {row['captured_at']} {row['inspect_observed_at']}")

        reqs = fx.socket_requests()
        targets = [item["target"] for item in reqs]
        ac.check(sum(1 for item in reqs if item["kind"] == "version") == 1,
                 f"N3 watch negotiated more than once: {targets}")
        ac.check(all(item["method"] == "GET" for item in reqs), f"non-GET request in N3: {reqs!r}")
        ac.check(all(item["kind"] != "unknown" for item in reqs), f"unexpected target in N3: {targets}")
        ac.check("/v1.56/containers/json?all=1" in targets, f"versioned inventory missing: {targets}")
        for name in ("prod-alpha-0001", "prod-alpha-0002"):
            cid = ndf.full_id(ndf.N3_EXPECTED[name]["raw_id"])
            ac.check(
                f"/v1.56/containers/{cid}/stats?stream=false&one-shot=true" in targets,
                f"{name}: exact stats target missing: {targets}",
            )
            ac.check(f"/v1.56/containers/{cid}/json" in targets, f"{name}: inspect target missing")
        stopped_cid = ndf.full_id(ndf.N3_EXPECTED["prod-alpha-0003"]["raw_id"])
        ac.check(f"/v1.56/containers/{stopped_cid}/json" in targets, "stopped inspect target missing")
        ac.check(not any(f"/containers/{stopped_cid}/stats" in target for target in targets),
                 f"stopped container received a stats request: {targets}")
        ac.check(not fx.docker_calls(), "native N3 watch invoked docker CLI trap")
        ac.check(fx.native_server.max_active_connections() <= 1,
                 f"N3 watch overlapped {fx.native_server.max_active_connections()} socket requests")
        payload_markers = [ndf.SOCKET_LABEL_MARKER, ndf.SOCKET_PAYLOAD_MARKER,
                           ndf.SOCKET_ENV_MARKER, ndf.SOCKET_ARG_MARKER]
        ac.assert_no_markers(json.dumps(record, sort_keys=True), payload_markers, "N3 JSON payload")
        ac.assert_no_markers(stderr, payload_markers, "N3 watch stderr")

        # Plain output from the same deterministic fixture agrees on identity/status.
        plain = run_candidate(ctx, fx, ["--once"], timeout=6.0)
        ac.check(not plain.timed_out and plain.returncode == 0, f"N3 plain --once failed: {plain.stderr!r}")
        ac.assert_machine_clean(plain.stdout, "N3 plain --once")
        ac.assert_no_markers(plain.stdout, payload_markers, "N3 plain payload")
        plain_text = plain.stdout.decode("utf-8", "replace")
        ac.check("Docker: 3 container(s)" in plain_text, f"N3 plain Docker count missing: {plain_text!r}")
        for name, expected in ndf.N3_EXPECTED.items():
            ac.check(f"  {name}  {expected['status']}" in plain_text,
                     f"N3 plain row mismatch for {name}: {plain_text!r}")
            ac.check(containers[name]["status"] == expected["status"],
                     f"N3 JSON/plain status mismatch for {name}")
        return (
            "N3 watch JSON, plain snapshot and versioned socket requests agree on identity, "
            "fields, health/restarts, second-sample values and observed ages without stopped stats",
            {
                "lines": len(records),
                "containers": sorted(containers),
                "ages": ages,
                "requests": len(reqs),
            },
        )


NATIVE_CHECKS = [
    ("N1.endpoint-matrix", "native N1 endpoint precedence/rejection/off/empty/host-output matrix", check_native_n1_endpoint_matrix),
    ("N1.config-matrix", "native N1 config file/FIFO/symlink/dangling/default matrix", check_native_n1_config_matrix),
    ("N3.parity", "native N3 deterministic JSON/plain parity, timestamps and stopped-row stats", check_native_n3_parity),
]


CHECKS = [
    ("C1.help", "help lists modes, commands and sources without collection", check_help),
    ("C1.plain", "non-TTY bare and --once produce one plain snapshot", check_plain_modes),
    ("C1.watch", "plain watch repeats and stops on SIGINT/broken pipe", check_watch_plain_and_broken_pipe),
    ("M3.watch-hung-docker", "broken pipe during hung Docker stops watch and cancels the helper", check_hung_docker_broken_pipe),
    ("C2.errors", "invalid invocations fail nonzero with empty stdout and useful stderr", check_errors),
    ("C2.missing-docker", "missing Docker does not fail a valid report", check_missing_docker),
    ("C3.config-absent", "absent config is normal and generates no file", check_config_absent),
    ("C3.config-valid", "valid TOML applies and CLI overrides win", check_config_valid_and_precedence),
    ("C3.config-errors", "malformed/invalid config and overrides fail without secret echo", check_config_errors),
    ("J1.monitor-json", "--json emits one schema-v1 record with all sources", check_json_monitor),
    ("J1.watch-json", "--watch --json emits independent NDJSON records", check_watch_json),
    ("J1.processes", "processes JSON sorts before limiting and preserves identity", check_processes_json),
    ("J1.docker", "docker JSON distinguishes ok/empty/denied/disabled and sanitizes text", check_docker_json),
    ("M1.storage-parity", "storage/diagnose JSON and plain output agree on the disk fixture", check_storage_parity),
    ("J1.diagnose-cold", "cold diagnose exposes insufficient-history coverage", check_diagnose_cold),
    ("P2.markers", "synthetic env/config/remote markers do not leak or write files", check_privacy_markers),
    ("J1.docs-examples", "published docs/json.md examples validate against schema-v1", check_docs_examples),
]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="stdlib CLI/JSON acceptance checks for bloodstat v0.1.0-22")
    parser.add_argument("--candidate", help="candidate executable (default: ./bloodstat or $BLOODSTAT_CANDIDATE)")
    parser.add_argument("--report-json", help="write machine-readable evidence JSON")
    parser.add_argument("--self-check", action="store_true", help="verify harness helpers with temporary fixtures only")
    parser.add_argument(
        "--native-docker", "--native-socket", dest="native_docker", action="store_true",
        help="drive the native socket collector against a recording synthetic Unix socket fixture",
    )
    args = parser.parse_args(argv)

    if args.self_check:
        return run_self_check()

    candidate = ac.resolve_candidate(args.candidate)
    suite = ac.CheckSuite("acceptance_cli v0.1.0-22", candidate)
    print(f"candidate: {candidate} ({candidate.stat().st_size} bytes, transport={'native-socket' if args.native_docker else 'legacy-cli'})")
    with tempfile.TemporaryDirectory(prefix="bloodstat-accept-cli-") as tmp:
        ctx = CliContext(candidate=candidate, repo=ac.REPO, tmp_root=Path(tmp), native_docker=args.native_docker)
        selected = CHECKS + (NATIVE_CHECKS if ctx.native_docker else [])
        for check_id, name, func in selected:
            suite.run(check_id, name, lambda f=func: f(ctx))
    report = suite.report(extra={
        "scope": "CLI/JSON/config/privacy acceptance; PTY/performance evidence lives in other harness scripts",
        "evidence_required": [
            "final integrated candidate executable",
            "native Linux arm64 and x86-64 CI runs",
            "real host Docker availability and remote-context audit outside PATH stubs",
        ] if suite.exit_code() != 0 else [],
    })
    ac.write_report(args.report_json, report)
    counts = report["counts"]
    print(f"summary: {counts['PASS']} pass, {counts['FAIL']} fail, {counts['SKIP']} skip")
    return suite.exit_code()


if __name__ == "__main__":
    sys.exit(main())
