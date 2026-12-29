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


@dataclasses.dataclass
class CliContext:
    candidate: Path
    repo: Path
    tmp_root: Path | None = None

    @contextlib.contextmanager
    def fixture(self, **kwargs: Any) -> Iterator[ac.Fixture]:
        prefix = "bloodstat-accept-cli-"
        with tempfile.TemporaryDirectory(prefix=prefix, dir=self.tmp_root) as tmp:
            fixture = ac.make_fixture(Path(tmp), **kwargs)
            try:
                yield fixture
            finally:
                fixture.kill_stub_pids()


def run_candidate(
    ctx: CliContext,
    fixture: ac.Fixture,
    args: list[str],
    *,
    timeout: float = 5.0,
    env_extra: Optional[dict[str, str]] = None,
    stdin_bytes: Optional[bytes] = None,
) -> ac.ProcResult:
    env = fixture.env.copy()
    if env_extra:
        env.update(env_extra)
    return ac.run_proc([str(ctx.candidate), *args], env=env, cwd=fixture.work, timeout=timeout, stdin_bytes=stdin_bytes)


def start_candidate(
    ctx: CliContext,
    fixture: ac.Fixture,
    args: list[str],
    *,
    env_extra: Optional[dict[str, str]] = None,
) -> subprocess.Popen:
    env = fixture.env.copy()
    if env_extra:
        env.update(env_extra)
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

        after = {name: ac.snapshot_tree(root) for name, root in (("xdg", fx.xdg), ("home", fx.home), ("work", fx.work))}
        ac.check(before == after, f"monitoring created files in isolated dirs: {before} != {after}")
        return "non-TTY bare and --once emit one plain ANSI-free snapshot", {"once_bytes": len(once.stdout)}


def check_watch_plain_and_broken_pipe(ctx: CliContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        proc = start_candidate(ctx, fx, ["--watch", "--refresh", "200ms", "--docker", "off"])
        try:
            def watch_ready(raw: bytes) -> bool:
                nonempty = [line for line in raw.splitlines() if line.strip()]
                if not nonempty:
                    return False
                first = nonempty[0]
                if sum(1 for line in nonempty if line == first) >= 2:
                    return True
                if raw.lower().count(b"bloodstat") >= 2:
                    return True
                return False

            data = read_bytes_until(proc, watch_ready, timeout=4.0)
            ac.assert_machine_clean(data, "--watch stdout")
            blocks = [block for block in data.split(b"\n\n") if block.strip()]
            ac.check(len(blocks) >= 2, f"--watch did not emit separated reports: {data[:300]!r}")
            if b"bloodstat" in data.lower():
                ac.check(data.lower().count(b"bloodstat") >= 2, f"--watch did not repeat report header: {data[:300]!r}")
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
        proc = start_candidate(
            ctx, fx,
            ["--watch", "--refresh", "100ms"],
            env_extra={"DOCKER_HOST": "unix:///var/run/docker.sock"},
        )
        try:
            initial = read_bytes_until(proc, lambda b: len(b) > 0, timeout=2.0)
            ac.check(len(initial) > 0, "watch produced no output before hung-Docker pipe test")
            deadline = time.monotonic() + 3.0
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
            ac.check(not fx.docker_calls(), f"{args}: invalid invocation invoked docker")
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
        ac.check(not fx.docker_calls(), "docker=off invoked the recording docker stub")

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
        ac.check(not fx.docker_calls(), "CLI --docker off invoked the recording docker stub")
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
            ac.check(not fx.docker_calls() and not fx.df_calls(), f"{name}: invalid config collected data")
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
        ac.check(not fx.docker_calls() and not fx.df_calls(), "invalid override collected data")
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
        ac.check(not fx.docker_calls(), "disabled docker invoked docker stub")

        fx.set_docker_mode("hostile")
        hostile = run_candidate(ctx, fx, ["docker", "--json"], timeout=6.0)
        ac.check(hostile.returncode == 0, f"hostile docker names failed: {hostile.stderr!r}")
        ac.assert_machine_clean(hostile.stdout, "hostile docker stdout")
        hostile_rec = parse_single_record(hostile, "docker hostile --json")
        for c in hostile_rec["docker"]["containers"]:
            ac.check("\x1b" not in c["name"] and "\x1b" not in c["status"], f"hostile text not sanitized: {c!r}")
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
    args = parser.parse_args(argv)

    if args.self_check:
        return run_self_check()

    candidate = ac.resolve_candidate(args.candidate)
    suite = ac.CheckSuite("acceptance_cli v0.1.0-22", candidate)
    print(f"candidate: {candidate} ({candidate.stat().st_size} bytes)")
    with tempfile.TemporaryDirectory(prefix="bloodstat-accept-cli-") as tmp:
        ctx = CliContext(candidate=candidate, repo=ac.REPO, tmp_root=Path(tmp))
        for check_id, name, func in CHECKS:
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
