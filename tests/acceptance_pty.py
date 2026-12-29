#!/usr/bin/env python3
"""Independent stdlib PTY/terminal integration acceptance checks for bloodstat v0.1.0-22.

Drives the candidate executable in a real Linux pseudo-terminal using temporary
df/docker PATH stubs and isolated XDG/HOME/work directories. No Blood toolchain
or implementation module is imported. Simulated CPU load is bounded and short;
the script never tries to exhaust the host.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import acceptance_common as ac  # noqa: E402


@dataclasses.dataclass
class PtyContext:
    candidate: Path
    repo: Path
    tmp_root: Path | None = None

    @contextlib.contextmanager
    def fixture(self, **kwargs: Any) -> Iterator[ac.Fixture]:
        with tempfile.TemporaryDirectory(prefix="bloodstat-accept-pty-", dir=self.tmp_root) as tmp:
            fixture = ac.make_fixture(Path(tmp), **kwargs)
            try:
                yield fixture
            finally:
                fixture.kill_stub_pids()


def start_session(
    ctx: PtyContext,
    fixture: ac.Fixture,
    *,
    cols: int = 80,
    rows: int = 24,
    args: Optional[list[str]] = None,
    term: str = "xterm-256color",
    env_extra: Optional[dict[str, str]] = None,
    stdin_redirected: bool = False,
) -> ac.PtySession:
    env = fixture.env.copy()
    if env_extra:
        env.update(env_extra)
    argv = [str(ctx.candidate), "--refresh", "250ms", *(args or [])]
    return ac.PtySession(
        argv,
        cols=cols,
        rows=rows,
        term=term,
        env=env,
        cwd=fixture.work,
        stdin_redirected=stdin_redirected,
    )


def is_useful_overview(screen: ac.VirtualScreen) -> bool:
    text = screen.text()
    host = socket.gethostname()
    host_ok = (host in text) or (host.split(".")[0] in text)
    has_label = any(token in text for token in ("CPU", "Mem", "Memory", "RAM", "Disk"))
    has_value = re.search(r"\d+(?:\.\d+)?%", text) is not None
    return host_ok and has_label and has_value


def wait_useful(session: ac.PtySession, timeout: float = 6.0) -> None:
    session.wait_until(is_useful_overview, timeout=timeout, desc="useful overview with host values")


def first_line_has(screen: ac.VirtualScreen, token: str) -> bool:
    lines = screen.lines()
    return any(token in line for line in lines[:4])


def wait_view(session: ac.PtySession, title: str, timeout: float = 3.0) -> None:
    session.wait_until(lambda s: first_line_has(s, title), timeout=timeout, desc=f"view header {title}")


def send_and_wait(
    session: ac.PtySession,
    key: bytes | str,
    predicate: Callable[[ac.VirtualScreen], bool],
    *,
    timeout: float = 3.0,
    desc: str = "",
) -> float:
    session.write(key)
    return session.wait_until(predicate, timeout=timeout, desc=desc or "key response")


def extract_frame(text: str) -> Optional[int]:
    match = re.search(r"\bframe\s+(\d+)\b", text, re.I)
    return int(match.group(1)) if match else None


def host_lines_fingerprint(screen: ac.VirtualScreen) -> str:
    lines = screen.lines()
    picked = [line for line in lines if any(token in line for token in ("Host", "CPU", "Mem", "Memory", "RAM", "Disk", "Load"))]
    return "\n".join(picked)



def sgr_color_sequences(data: bytes) -> list[bytes]:
    found: list[bytes] = []
    for match in re.finditer(rb"\x1b\[([0-9;]*)m", data):
        params = [part for part in match.group(1).split(b";") if part]
        color = False
        for part in params:
            try:
                value = int(part)
            except ValueError:
                continue
            if 30 <= value <= 37 or 90 <= value <= 97 or value in (38, 48):
                color = True
                break
        if color:
            found.append(match.group(0))
    return found

def assert_restored_and_reaped(session: ac.PtySession, *, screen: bool = True) -> None:
    if screen:
        session.assert_screen_restored()
    session.assert_restored()
    session.assert_no_survivors()


def cleanup_extra_process(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# C1: TTY mode selection and fallback
# ---------------------------------------------------------------------------


def check_tty_fallback(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        with start_session(ctx, fx, args=["--once"]) as session:
            code = session.wait_exit(timeout=4.0)
            raw = session.raw_output()
            ac.check(code == 0, f"--once on TTY exit {code}")
            ac.assert_no_ansi(raw, "--once on TTY")
            ac.check(b"CPU" in raw or b"cpu" in raw, "--once on TTY produced no snapshot")
            ac.check(ac.ALT_SCREEN_ENTER not in raw, "--once entered the alternate screen")
            session.assert_restored()
            session.assert_no_survivors()

        with start_session(ctx, fx, args=[], stdin_redirected=True) as redirected:
            code = redirected.wait_exit(timeout=4.0)
            raw = redirected.raw_output()
            ac.check(code == 0, f"redirected stdin on TTY output exit {code}")
            ac.assert_no_ansi(raw, "redirected stdin")
            ac.check(b"CPU" in raw or b"cpu" in raw, "redirected stdin produced no snapshot")
            ac.check(ac.ALT_SCREEN_ENTER not in raw, "redirected stdin entered interactive screen")
            ac.check(ac.stty_g(redirected.slave) == redirected.before_stty, "redirected stdin changed termios")
            redirected.assert_no_survivors()

        with start_session(ctx, fx, args=[], term="dumb") as dumb:
            code = dumb.wait_exit(timeout=4.0)
            raw = dumb.raw_output()
            ac.check(code == 0, f"TERM=dumb exit {code}")
            ac.assert_no_ansi(raw, "TERM=dumb")
            ac.check(b"CPU" in raw or b"cpu" in raw, "TERM=dumb produced no snapshot")
            ac.check(ac.ALT_SCREEN_ENTER not in raw, "TERM=dumb entered interactive screen")
            ac.check(ac.stty_g(dumb.slave) == dumb.before_stty, "TERM=dumb changed termios")
            dumb.assert_no_survivors()

        with start_session(ctx, fx) as interactive:
            wait_useful(interactive)
            interactive.pump(0.6)
            ac.check(interactive.returncode is None and interactive.proc.poll() is None,
                     "bare TTY invocation exited instead of staying interactive")
            ac.check(ac.ALT_SCREEN_ENTER in interactive.raw_output(), "bare TTY did not enter interactive screen")
            send_and_wait(interactive, b"q",
                          lambda s: interactive.returncode is not None, timeout=3.0, desc="quit")
            code = interactive.wait_exit(timeout=2.0)
            ac.check(code == 0, f"interactive quit exit {code}")
            assert_restored_and_reaped(interactive)
        return "TTY selects interactive; --once, redirected stdin and TERM=dumb stay plain", {
            "modes": ["once", "redirected-stdin", "term-dumb", "bare-tty"],
        }


# ---------------------------------------------------------------------------
# P1: pressure warning at 80x24, contributor inspection, return and JSON parity
# ---------------------------------------------------------------------------


def check_pressure_parity(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture(df_used_kb=90000, df_avail_kb=10000) as fx:
        with start_session(ctx, fx, cols=80, rows=24) as session:
            wait_useful(session)
            session.wait_until(
                lambda s: ("DISK_USAGE_HIGH" in s.text()) or ("disk:/" in s.text() and ("WARN" in s.text() or "CRIT" in s.text())),
                timeout=5.0,
                desc="disk pressure finding",
            )
            overview = session.screen.text()
            host = socket.gethostname()
            ac.check(host in overview or host.split(".")[0] in overview, "80x24 overview missing host identity")
            for token in ("CPU", "Disk", "Docker"):
                ac.check(token in overview, f"80x24 overview missing {token}")
            ac.check(any(token in overview for token in ("Mem", "Memory", "RAM")), "80x24 overview missing memory")
            ac.check(any(token in overview for token in ("Attention", "WARN", "CRIT", "DISK_USAGE_HIGH")),
                     "80x24 overview missing pressure/attention marker")

            send_and_wait(session, b"5", lambda s: first_line_has(s, "Storage"), desc="Storage view")
            session.wait_until(lambda s: "/" in s.text() and ("90" in s.text()), timeout=3.0, desc="storage root 90%")
            storage_text = session.screen.text()
            ac.check(any(token in storage_text for token in ("WARN", "CRIT", "DISK_USAGE_HIGH", "90.0%", "90%")),
                     f"Storage view did not show the root pressure contributor: {storage_text!r}")

            send_and_wait(session, b"1", lambda s: first_line_has(s, "Overview"), desc="return Overview")
            returned = session.screen.text()
            ac.check(host in returned or host.split(".")[0] in returned, "returning to Overview lost host context")
            ac.check("DISK_USAGE_HIGH" in returned or "disk:/" in returned, "returning to Overview lost the pressure finding")

            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"pressure session quit exit {code}")
            assert_restored_and_reaped(session)
            screen_text = returned

        # Same fixture through JSON and diagnose reports.
        json_res = ac.run_proc([str(ctx.candidate), "--json"], env=fx.env, cwd=fx.work, timeout=8.0)
        ac.check(json_res.returncode == 0, f"--json parity run failed: {json_res.stderr!r}")
        ac.assert_machine_clean(json_res.stdout, "P1 --json")
        record = ac.parse_json_strict(json_res.stdout)
        ac.validate_schema_or_raise(record)
        ac.assert_source_invariants(record)
        diag_res = ac.run_proc([str(ctx.candidate), "diagnose", "--json"], env=fx.env, cwd=fx.work, timeout=8.0)
        ac.check(diag_res.returncode == 0, f"diagnose parity run failed: {diag_res.stderr!r}")
        diag = ac.parse_json_strict(diag_res.stdout)
        ac.validate_schema_or_raise(diag)
        findings = [d for d in diag.get("diagnostics", []) if d.get("code") == "DISK_USAGE_HIGH"]
        ac.check(bool(findings), f"JSON diagnose missing DISK_USAGE_HIGH: {diag.get('diagnostics')}")
        finding = findings[0]
        ac.check(finding["severity"] == "warning", f"90% disk severity {finding['severity']!r}")
        ac.check(abs(float(finding["observed_value"]) - 90.0) <= 0.1,
                 f"JSON observed disk pressure {finding['observed_value']} != 90")
        ac.check(abs(float(finding["threshold"]) - 80.0) <= 0.01,
                 f"JSON disk threshold {finding['threshold']} != 80")
        mounts = record.get("storage", {}).get("mounts", [])
        root_mounts = [m for m in mounts if m.get("mount_point") == "/"]
        ac.check(bool(root_mounts), "JSON report missing root mount for parity")
        ac.check(abs(float(root_mounts[0]["used_percent"]) - 90.0) <= 0.1,
                 f"JSON root used_percent {root_mounts[0]['used_percent']} != 90")
        ac.check("90" in screen_text, "PTY screen did not show the same 90% fixture value")
        return "80x24 pressure warning, Storage contributor, return and JSON agree on the same fixture", {
            "finding": finding,
            "screen_excerpt": screen_text[:500],
        }


# ---------------------------------------------------------------------------
# U1: hostile strings, duplicate prefixes and NO_COLOR
# ---------------------------------------------------------------------------


def check_hostile_no_color(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        fx.set_docker_mode("hostile")
        with start_session(ctx, fx, cols=120, rows=30, env_extra={"NO_COLOR": "1"}) as session:
            wait_useful(session)
            send_and_wait(session, b"3", lambda s: first_line_has(s, "Docker"), desc="Docker view")
            session.wait_until(lambda s: "abcdefghijk" in s.text(), timeout=8.0, desc="container rows")
            docker_text = session.screen.text()
            raw = session.raw_output()
            ac.check(b"\x1b[31mINJECT" not in raw, "hostile container escape survived into raw terminal output")
            ac.check(b"\x1b[2Jname" not in raw, "hostile control sequence from container name survived")
            # NO_COLOR / plain palette must not emit color SGR sequences (resets allowed).
            color = sgr_color_sequences(raw)
            ac.check(not color, f"NO_COLOR session emitted color SGR sequences: {color[:4]!r}")
            label_lines = [line for line in docker_text.splitlines() if "abcdefghijk" in line]
            ac.check(len(label_lines) >= 2, f"duplicate-prefix container rows missing: {docker_text!r}")
            ac.check(label_lines[0] != label_lines[1], "duplicate-prefix containers are not distinguishable")
            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"hostile session quit exit {code}")
            assert_restored_and_reaped(session)
        return "hostile control sequences are stripped, duplicate prefixes stay distinct and NO_COLOR emits no color", {
            "label_examples": label_lines[:2],
        }


# ---------------------------------------------------------------------------
# U2: resize sequence and restored layout
# ---------------------------------------------------------------------------


def check_resize(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture(df_used_kb=90000, df_avail_kb=10000) as fx:
        with start_session(ctx, fx, cols=120, rows=40) as session:
            wait_useful(session)
            sizes = [(120, 40), (80, 24), (40, 16), (32, 12), (80, 24)]
            seen: dict[str, str] = {}
            for index, (cols, rows) in enumerate(sizes):
                if index > 0:
                    session.resize(cols, rows)
                session.wait_until(
                    lambda s, c=cols: first_line_has(s, "Overview") and "CPU" in s.text() and len(s.text()) > 20,
                    timeout=4.0,
                    desc=f"redraw at {cols}x{rows}",
                )
                text = session.screen.text()
                seen[f"{cols}x{rows}"] = text
                if cols >= 80:
                    host = socket.gethostname()
                    ac.check(host in text or host.split(".")[0] in text, f"{cols}x{rows}: host identity missing")
                    for token in ("CPU", "Disk", "Docker"):
                        ac.check(token in text, f"{cols}x{rows}: missing {token}")
                    ac.check(any(token in text for token in ("Mem", "Memory", "RAM")), f"{cols}x{rows}: missing memory")
                    if rows == 24:
                        ac.check(any(token in text for token in ("DISK_USAGE_HIGH", "disk:/", "WARN", "CRIT")),
                                 f"{cols}x{rows}: pressure warning missing")
                elif cols >= 40:
                    for token in ("CPU", "Disk"):
                        ac.check(token in text, f"{cols}x{rows}: missing compact {token}")
                    ac.check(any(token in text for token in ("Mem", "Memory", "RAM")), f"{cols}x{rows}: missing compact memory")
                    ac.check(any(token in text for token in ("Attention", "WARN", "CRIT", "warning")),
                             f"{cols}x{rows}: missing warning count/attention")
                    ac.check(any(token in text for token in ("q quit", "q", "1-6", "views")), f"{cols}x{rows}: missing access keys")
                else:
                    ac.check(len(text.strip()) > 0, f"{cols}x{rows}: blank fallback")
                    ac.check(any(token in text for token in ("CPU", "Mem", "Disk", "Host")), f"{cols}x{rows}: unusable fallback")
                    ac.check("q" in text or "1-6" in text or "views" in text, f"{cols}x{rows}: no quit/navigation hint")

            # Height-only change and return should also redraw in place.
            session.resize(80, 24)
            session.wait_until(lambda s: first_line_has(s, "Overview") and "CPU" in s.text(), timeout=3.0, desc="80x24 return")
            session.resize(80, 12)
            session.wait_until(lambda s: first_line_has(s, "Overview") and "CPU" in s.text(), timeout=3.0, desc="80x12 height-only")
            session.resize(80, 24)
            session.wait_until(lambda s: first_line_has(s, "Overview") and "CPU" in s.text(), timeout=3.0, desc="80x24 restored")

            send_and_wait(session, b"p", lambda s: "PAUSED" in s.text(), desc="pause after resize")
            send_and_wait(session, b"p", lambda s: "LIVE" in s.text(), desc="resume after resize")
            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"resize session quit exit {code}")
            assert_restored_and_reaped(session)
        return "PTY resize sequence 120x40→80x24→40x16→32x12→80x24 preserves priorities and input", {
            "sizes_checked": [f"{c}x{r}" for c, r in sizes],
            "snapshots": {k: v[:200] for k, v in seen.items()},
        }


# ---------------------------------------------------------------------------
# U3: all six views and full-screen inspection
# ---------------------------------------------------------------------------


def check_six_views(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        with start_session(ctx, fx, cols=80, rows=24) as session:
            wait_useful(session)
            host = socket.gethostname()
            view_checks = [
                ("1", "Overview", lambda t: (host in t or host.split(".")[0] in t) and "CPU" in t and "Docker" in t),
                ("2", "Processes", lambda t: "Processes" in t and "PID" in t and "CPU" in t),
                ("3", "Docker", lambda t: "Docker" in t and "prod-alpha-0001" in t and "running" in t),
                ("4", "Network", lambda t: "Network" in t and "aggregate" in t.lower() and ("rx" in t.lower() or "tx" in t.lower())),
                ("5", "Storage", lambda t: "Storage" in t and "/" in t and ("Mounts" in t or "root pressure" in t or "mount" in t.lower())),
                ("6", "System", lambda t: "System" in t and (host in t or host.split(".")[0] in t) and "Load" in t and "Swap" in t),
            ]
            checked: list[str] = []
            for key, title, content_pred in view_checks:
                send_and_wait(session, key.encode(), lambda s: first_line_has(s, title), desc=f"{title} header")
                wait_seconds = 8.0 if title == "Docker" else 4.0
                session.wait_until(lambda s, p=content_pred: p(s.text()), timeout=wait_seconds, desc=f"{title} content")
                ac.check(first_line_has(session.screen, title), f"{title}: header missing after key {key}")
                checked.append(title)

            send_and_wait(session, b"1", lambda s: first_line_has(s, "Overview"), desc="Overview return")
            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"six-view session quit exit {code}")
            assert_restored_and_reaped(session)

        with start_session(ctx, fx, cols=120, rows=30) as wide:
            wait_useful(wide)
            send_and_wait(wide, b"2", lambda s: first_line_has(s, "Processes"), desc="Processes header")
            wide.write(b"j")
            wide.pump(0.15)
            send_and_wait(wide, b"\r", lambda s: "Process" in s.text() and "PID" in s.text() and "Name" in s.text(),
                          timeout=3.0, desc="full-screen process inspection")
            detail = wide.screen.text()
            for token in ("PID", "Name", "RSS", "CPU"):
                ac.check(token in detail, f"process inspection at 120 cols missing {token}: {detail!r}")
            ac.check("Top processes" not in detail, "process inspection is not full-screen (Overview side panel remains)")
            send_and_wait(wide, b"\x1b", lambda s: first_line_has(s, "Processes") and "PID" in s.text(), timeout=3.0,
                          desc="Esc leaves inspection")
            wide.write(b"q")
            code = wide.wait_exit(timeout=3.0)
            ac.check(code == 0, f"wide inspection session quit exit {code}")
            assert_restored_and_reaped(wide)
        return "keys 1-6 show required view content and inspection is full-screen at 120 columns", {
            "views": checked,
        }


# ---------------------------------------------------------------------------
# U4: search, sort, pause, identity disappearance and context preservation
# ---------------------------------------------------------------------------


def spawn_probe_process(root: Path) -> tuple[subprocess.Popen, str]:
    name = "bsacprobe"
    source = Path("/bin/sleep")
    target = root / name
    if source.exists():
        try:
            target.write_bytes(source.read_bytes())
            target.chmod(0o755)
            proc = subprocess.Popen([str(target), "30"], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            proc = None  # type: ignore[assignment]
    else:
        proc = None  # type: ignore[assignment]
    if proc is None:
        script = root / name
        script.write_text(
            f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8"
        )
        script.chmod(0o755)
        proc = subprocess.Popen([str(script), "30"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 1.0
    comm = name
    while time.monotonic() < deadline:
        try:
            comm = Path(f"/proc/{proc.pid}/comm").read_text(encoding="utf-8").strip()
            if comm:
                break
        except OSError:
            pass
        time.sleep(0.01)
    return proc, comm


def check_pause_search_inspect(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        probe_proc, probe_comm = spawn_probe_process(fx.root)
        try:
            with start_session(ctx, fx, cols=100, rows=28) as session:
                wait_useful(session)
                send_and_wait(session, b"2", lambda s: first_line_has(s, "Processes"), desc="Processes view")
                filter_term = probe_comm[:9]
                send_and_wait(session, b"/", lambda s: "/" in s.text() and ("Enter accept" in s.text() or "search" in s.text().lower()),
                              desc="search input")
                session.write(filter_term.encode())
                session.wait_until(lambda s: filter_term in s.text(), timeout=2.0, desc="typed filter")
                send_and_wait(session, b"\r",
                              lambda s: f'filter="{filter_term}"' in s.text() or (filter_term in s.text() and "Enter accept" not in s.text()),
                              timeout=3.0, desc="accepted filter")
                filtered = session.screen.text()
                ac.check(probe_comm in filtered, f"filtered process list lost the probe: {filtered!r}")
                ac.check("python" not in filtered.lower() or probe_comm in filtered, "filter did not narrow the list")

                send_and_wait(session, b"r", lambda s: "rev" in s.text().lower(), desc="reverse sort")
                send_and_wait(session, b"p", lambda s: "PAUSED" in s.text(), desc="pause")
                paused_text = session.screen.text()
                paused_frame = extract_frame(paused_text)
                time.sleep(1.3)
                session.pump(0.2)
                after_pause = session.screen.text()
                if paused_frame is not None:
                    ac.check(extract_frame(after_pause) == paused_frame,
                             f"frame advanced while paused: {paused_frame} -> {extract_frame(after_pause)}")
                else:
                    ac.check("PAUSED" in after_pause, "pause state lost")
                send_and_wait(session, b"p", lambda s: "LIVE" in s.text(), timeout=3.0, desc="resume")
                resumed = False
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    session.pump(0.05)
                    text = session.screen.text()
                    frame_now = extract_frame(text)
                    if paused_frame is None or (frame_now is not None and frame_now > paused_frame):
                        resumed = True
                        break
                ac.check(resumed, "resume did not advance to a newest frame")

                send_and_wait(session, b"g", lambda s: True, timeout=1.0, desc="select first row")
                session.write(b"\r")
                session.wait_until(lambda s: "Process" in s.text() and "PID" in s.text() and "Name" in s.text(),
                                   timeout=3.0, desc="process inspection")
                inspect_text = session.screen.text()
                ac.check(probe_comm in inspect_text, f"inspection did not show filtered probe: {inspect_text!r}")
                ac.check("RSS" in inspect_text and "CPU" in inspect_text, "inspection missing CPU/RSS")

                # Remove the inspected identity; detail must report disappearance, not retarget.
                cleanup_extra_process(probe_proc)
                session.wait_until(
                    lambda s: ("no longer present" in s.text().lower()) or ("disappeared" in s.text().lower()),
                    timeout=4.0,
                    desc="inspected identity disappearance",
                )
                gone_text = session.screen.text()
                ac.check(probe_comm not in gone_text or "no longer present" in gone_text.lower() or "disappeared" in gone_text.lower(),
                         "inspection retargeted after identity disappeared")
                send_and_wait(session, b"\x1b",
                              lambda s: first_line_has(s, "Processes")
                              and "Inspected identity disappeared" not in s.text()
                              and ("rows " in s.text() or "filter=" in s.text()),
                              timeout=3.0, desc="leave inspection to process list")
                returned = session.screen.text()
                ac.check(f'filter="{filter_term}"' in returned or filter_term in returned,
                         f"filter context lost after inspection return: {returned!r}")
                session.write(b"q")
                code = session.wait_exit(timeout=3.0)
                ac.check(code == 0, f"search/pause session quit exit {code}")
                assert_restored_and_reaped(session)
        finally:
            cleanup_extra_process(probe_proc)
        return "search/filter/reverse/pause/inspect preserves context and reports disappeared identity", {
            "probe_comm": probe_comm,
            "paused_frame": paused_frame,
        }


# ---------------------------------------------------------------------------
# U5: terminal lifecycle on quit, Ctrl+C, catchable signals and PTY disconnect
# ---------------------------------------------------------------------------


def check_lifecycle(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        paths: list[str] = []

        with start_session(ctx, fx) as session:
            wait_useful(session)
            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"quit exit {code}")
            assert_restored_and_reaped(session)
            paths.append(f"quit:code={code}")

        with start_session(ctx, fx) as session:
            wait_useful(session)
            session.write(b"\x03")
            code = session.wait_exit(timeout=3.0)
            ac.check(code in (0, 130), f"Ctrl+C key exit {code}")
            assert_restored_and_reaped(session)
            paths.append(f"ctrl-c-key:code={code}")

        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with start_session(ctx, fx) as session:
                wait_useful(session)
                os.kill(session.proc.pid, sig)
                code = session.wait_exit(timeout=3.0)
                ac.check(code is not None, f"{sig.name} did not exit promptly")
                assert_restored_and_reaped(session)
                paths.append(f"{sig.name}:code={code}")

        session = start_session(ctx, fx)
        try:
            wait_useful(session)
            pid = session.proc.pid
            os.close(session.master)
            session.master_open = False
            code = session.wait_exit(timeout=3.0)
            ac.check(code is not None, "session survived PTY disconnect")
            session.assert_no_survivors()
            # After master close Linux returns EIO for slave termios queries; prompt
            # exit and no surviving process/group are the observable disconnect checks.
            paths.append(f"disconnect:code={code}")
        finally:
            session.close()
        return "quit, Ctrl+C, SIGINT/SIGTERM/SIGHUP and PTY disconnect restore terminal and reap children", {
            "paths": paths,
        }


# ---------------------------------------------------------------------------
# M3/P2: Docker stall + bounded CPU + resize failure drill
# ---------------------------------------------------------------------------


def start_bounded_cpu_load(root: Path, marker: str, workers: int, seconds: float) -> list[subprocess.Popen]:
    script = root / "accept_burner.py"
    script.write_text(
        "import os, sys, time\n"
        "duration = float(sys.argv[1])\n"
        "end = time.monotonic() + duration\n"
        "x = 1\n"
        "while time.monotonic() < end:\n"
        "    for _ in range(20000):\n"
        "        x = (x * 1103515245 + 12345) & 0x7fffffff\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    proc_list: list[subprocess.Popen] = []
    env = os.environ.copy()
    env["BLOODSTAT_ACCEPTANCE_BURN_SECRET"] = marker
    for _ in range(max(0, workers)):
        proc_list.append(subprocess.Popen(
            [sys.executable, str(script), str(seconds), marker],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        ))
    return proc_list


def check_failure_drill(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    env_marker = ac.make_secret_marker("DRILL")
    burn_marker = ac.make_secret_marker("BURN")
    burners: list[subprocess.Popen] = []
    with ctx.fixture(df_used_kb=50000, df_avail_kb=50000) as fx:
        session = start_session(ctx, fx, cols=160, rows=40, env_extra={"BLOODSTAT_ACCEPTANCE_DRILL_SECRET": env_marker})
        try:
            wait_useful(session)
            session.wait_until(
                lambda s: (
                    "prod-alpha-0001" in s.text()
                    or re.search(r"Docker[^\n]*\b2c\b", s.text()) is not None
                    or re.search(r"Docker[^\n]*2 containers", s.text(), re.I) is not None
                ),
                timeout=8.0,
                desc="healthy Docker sample with 2 containers",
            )
            healthy_text = session.screen.text()
            healthy_frame = extract_frame(healthy_text)
            ac.check(env_marker not in healthy_text, "environment secret marker appeared on screen")

            # Stall Docker, then apply bounded synthetic CPU load.
            fx.set_docker_mode("stall")
            workers = max(1, min(2, os.cpu_count() or 1))
            burners = start_bounded_cpu_load(fx.root, burn_marker, workers, seconds=4.0)

            # Host metrics must continue updating while Docker becomes stale.
            stalled_ok = False
            host_advanced = False
            seen_frame = healthy_frame
            deadline = time.monotonic() + 10.0
            baseline_host = host_lines_fingerprint(session.screen)
            while time.monotonic() < deadline:
                session.pump(0.1)
                text = session.screen.text()
                docker_text = "\n".join(
                    line for line in text.splitlines()
                    if "docker" in line.lower() or "container" in line.lower() or "prod-alpha" in line
                )
                if re.search(r"\bstale\b", docker_text, re.I):
                    stalled_ok = True
                frame_now = extract_frame(text)
                if healthy_frame is not None:
                    if frame_now is not None and frame_now > healthy_frame:
                        host_advanced = True
                else:
                    current_host = host_lines_fingerprint(session.screen)
                    if current_host and current_host != baseline_host:
                        host_advanced = True
                if stalled_ok and host_advanced:
                    break
            ac.check(stalled_ok, f"Docker did not become visibly stale/unavailable during stall: {session.screen.text()!r}")
            ac.check(host_advanced, "host metrics did not continue updating while Docker stalled")
            stall_text = session.screen.text()
            ac.check(socket.gethostname() in stall_text or socket.gethostname().split(".")[0] in stall_text,
                     "host identity lost during Docker stall")
            ac.check(env_marker not in stall_text, "environment secret marker leaked during stall")

            # Resize 160 -> 40 columns while Docker is still stalled; input must remain responsive.
            session.resize(40, 24)
            session.wait_until(
                lambda s: first_line_has(s, "Overview") and "CPU" in s.text() and len(s.text().strip()) > 0,
                timeout=4.0,
                desc="40-column redraw during stall",
            )
            compact = session.screen.text()
            ac.check(any(token in compact for token in ("CPU", "Mem", "Disk", "Host")), "40-column fallback unusable during stall")
            ac.check(any(token in compact for token in ("q", "1-6", "views")), "40-column fallback lacks navigation hint")
            send_and_wait(session, b"2", lambda s: first_line_has(s, "Processes"), timeout=3.0,
                          desc="responsive key during stall")
            send_and_wait(session, b"1", lambda s: first_line_has(s, "Overview"), timeout=3.0,
                          desc="return Overview during stall")
            ac.check(env_marker not in session.screen.text(), "secret marker in resized screen")

            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"failure drill quit exit {code}")
            ac.check(env_marker not in session.raw_output().decode("utf-8", "replace"), "secret marker in raw PTY output")
            assert_restored_and_reaped(session)
            raw_text = session.raw_output().decode("utf-8", "replace")
            ac.check(burn_marker not in raw_text, "burner argv/env marker leaked into output")
        finally:
            for burner in burners:
                cleanup_extra_process(burner)
            # Ensure stalled stub helpers are gone and reaped after quit.
            stub_pids = fx.stub_pids()
            deadline = time.monotonic() + 2.0
            alive = sorted(pid for pid in stub_pids if Path(f"/proc/{pid}").exists())
            while alive and time.monotonic() < deadline:
                time.sleep(0.1)
                alive = sorted(pid for pid in stub_pids if Path(f"/proc/{pid}").exists())
            session.close()
            if session.returncode is None:
                # Session close may have killed; only assert helpers after a completed quit.
                pass
            else:
                ac.check(not alive, f"docker helper processes survived after shutdown: {alive}")
        return "Docker stall + bounded CPU + 160→40 resize keeps host fresh, input responsive, quit clean and no stray helpers", {
            "healthy_frame": healthy_frame,
            "workers": workers,
            "stub_pids": stub_pids,
        }


def wait_for_docker_command(fx: ac.Fixture, command: str, session: ac.PtySession, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session.pump(0.05)
        for call in fx.docker_calls():
            argv = call.get("argv") or []
            if argv and argv[0] == command:
                return
        if session.returncode is not None:
            break
    raise AssertionError(
        f"timed out waiting for Docker {command!r} helper to start; calls={fx.docker_calls()!r}"
    )


def wait_stub_pids_dead(fx: ac.Fixture, timeout: float = 1.0) -> list[int]:
    pids = fx.stub_pids()
    if not pids:
        return []
    deadline = time.monotonic() + timeout
    alive = sorted(pid for pid in pids if Path(f"/proc/{pid}").exists())
    while alive and time.monotonic() < deadline:
        time.sleep(0.02)
        alive = sorted(pid for pid in pids if Path(f"/proc/{pid}").exists())
    return alive


def check_hung_docker_shutdown(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    timings: dict[str, Any] = {}

    # Quit while `docker stats` is hung (4s deployment deadline). Before the fix,
    # run_interactive_session joined the worker before Terminal.close and waited
    # out the deadline.
    with ctx.fixture() as fx:
        fx.set_docker_mode("hang-stats")
        session = start_session(ctx, fx, cols=80, rows=24)
        try:
            wait_useful(session)
            wait_for_docker_command(fx, "stats", session, timeout=10.0)
            started = time.monotonic()
            session.write(b"q")
            code = session.wait_exit(timeout=1.5)
            elapsed = time.monotonic() - started
            ac.check(code == 0, f"hung-stats quit exit {code}")
            assert_restored_and_reaped(session)
            alive = wait_stub_pids_dead(fx, timeout=0.5)
            ac.check(not alive, f"hung stats helper survived quit: {alive}")
            timings["quit"] = round(elapsed, 3)
        finally:
            session.close()

    # External termination while `docker ps` is hung (1.5s deadline).
    with ctx.fixture() as fx:
        fx.set_docker_mode("hang-ps")
        session = start_session(
            ctx, fx, cols=80, rows=24,
            env_extra={"DOCKER_HOST": "unix:///var/run/docker.sock"},
        )
        try:
            wait_useful(session)
            wait_for_docker_command(fx, "ps", session, timeout=5.0)
            started = time.monotonic()
            os.kill(session.proc.pid, signal.SIGTERM)
            code = session.wait_exit(timeout=0.9)
            elapsed = time.monotonic() - started
            ac.check(code is not None, "SIGTERM during hung Docker did not exit")
            assert_restored_and_reaped(session)
            alive = wait_stub_pids_dead(fx, timeout=0.5)
            ac.check(not alive, f"hung ps helper survived SIGTERM: {alive}")
            timings["sigterm"] = round(elapsed, 3)
        finally:
            session.close()

    # PTY disconnect (SSH hangup/broken output) while `docker ps` is hung.
    with ctx.fixture() as fx:
        fx.set_docker_mode("hang-ps")
        session = start_session(
            ctx, fx, cols=80, rows=24,
            env_extra={"DOCKER_HOST": "unix:///var/run/docker.sock"},
        )
        try:
            wait_useful(session)
            wait_for_docker_command(fx, "ps", session, timeout=5.0)
            started = time.monotonic()
            os.close(session.master)
            session.master_open = False
            code = session.wait_exit(timeout=0.9)
            elapsed = time.monotonic() - started
            ac.check(code is not None, "PTY disconnect during hung Docker did not exit")
            session.assert_no_survivors()
            alive = wait_stub_pids_dead(fx, timeout=0.5)
            ac.check(not alive, f"hung ps helper survived PTY disconnect: {alive}")
            timings["disconnect"] = round(elapsed, 3)
        finally:
            session.close()

    return "hung Docker helpers are cancelled promptly on quit, SIGTERM and PTY disconnect", timings


# ---------------------------------------------------------------------------
# Self-check
# ---------------------------------------------------------------------------


def run_self_check() -> int:
    ac.self_check(verbose=True)
    with tempfile.TemporaryDirectory(prefix="bloodstat-accept-pty-self-") as tmp:
        root = Path(tmp)
        stub = root / "stub_pty.py"
        # Corrected tiny stateful driver generated inline; validates PTY harness
        # integration with fixture environment and terminal restoration.
        stub.write_text(
            f'''#!{sys.executable}
import fcntl, os, select, socket, struct, sys, termios, tty
old = termios.tcgetattr(0)
tty.setraw(0)
COLS, ROWS = 80, 24
state = "LIVE"
def draw():
    host = socket.gethostname()
    lines = [
        f"bloodstat [1 Overview] {{state}} frame 1 {{host}}",
        "CPU 12.3%  Mem 50.0%  Disk / 40.0%  Docker ok",
        f"{{COLS}}x{{ROWS}} 1-6 views p pause q quit",
    ]
    sys.stdout.write("\\x1b[2J\\x1b[H" + "\\r\\n".join(lines))
    sys.stdout.flush()
sys.stdout.write("\\x1b[?1049h\\x1b[?25l")
try:
    r = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\\0" * 8)
    ROWS, COLS = struct.unpack("HHHH", r)[:2]
    draw()
    while True:
        r, _, _ = select.select([0], [], [], 0.1)
        if r:
            ch = sys.stdin.buffer.read(1)
            if not ch or ch == b"q":
                break
            if ch == b"p":
                state = "PAUSED" if state == "LIVE" else "LIVE"
        r = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\\0" * 8)
        rows_now, cols_now = struct.unpack("HHHH", r)[:2]
        if (cols_now, rows_now) != (COLS, ROWS):
            COLS, ROWS = cols_now, rows_now
        draw()
finally:
    sys.stdout.write("\\x1b[0m\\x1b[?25h\\x1b[?1049l")
    sys.stdout.flush()
    termios.tcsetattr(0, termios.TCSADRAIN, old)
''',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        ctx = PtyContext(candidate=stub, repo=ac.REPO, tmp_root=root)
        with ctx.fixture() as fx:
            with start_session(ctx, fx) as session:
                wait_useful(session, timeout=3.0)
                session.resize(60, 18)
                session.wait_until(lambda s: "60x18" in s.text(), timeout=2.0, desc="self-check resize")
                send_and_wait(session, b"p", lambda s: "PAUSED" in s.text(), desc="self-check pause")
                session.write(b"q")
                code = session.wait_exit(timeout=2.0)
                ac.check(code == 0, f"self-check PTY stub exit {code}")
                session.assert_screen_restored()
                session.assert_restored()
                session.assert_no_survivors()
        print("PASS [self-check] PTY fixture, resize, key handling and teardown work against synthetic driver")
        print("ok: acceptance_pty self-check passed")
    return 0


CHECKS = [
    ("C1.tty", "TTY mode selection and plain fallbacks", check_tty_fallback),
    ("P1.pressure-parity", "80x24 pressure warning, contributor inspection, return and JSON parity", check_pressure_parity),
    ("U1.hostile", "hostile strings, duplicate container prefixes and NO_COLOR", check_hostile_no_color),
    ("U2.resize", "resize sequence 120x40→80x24→40x16→32x12→80x24 and restore", check_resize),
    ("U3.six-views", "six views and full-screen inspection", check_six_views),
    ("U4.input-identity", "search/sort/pause/inspect preserve identity and report disappearance", check_pause_search_inspect),
    ("U5.lifecycle", "quit/Ctrl+C/signals/disconnect restore terminal and reap children", check_lifecycle),
    ("M3.failure-drill", "Docker stall + bounded CPU + resize keeps host fresh and exits cleanly", check_failure_drill),
    ("M3.hung-docker-shutdown", "hung Docker helper cancelled promptly on quit/signal/disconnect", check_hung_docker_shutdown),
]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="stdlib PTY acceptance checks for bloodstat v0.1.0-22")
    parser.add_argument("--candidate", help="candidate executable (default: ./bloodstat or $BLOODSTAT_CANDIDATE)")
    parser.add_argument("--report-json", help="write machine-readable evidence JSON")
    parser.add_argument("--self-check", action="store_true", help="verify harness helpers/PTY against synthetic fixtures only")
    args = parser.parse_args(argv)

    if args.self_check:
        return run_self_check()

    candidate = ac.resolve_candidate(args.candidate)
    suite = ac.CheckSuite("acceptance_pty v0.1.0-22", candidate)
    print(f"candidate: {candidate} ({candidate.stat().st_size} bytes)")
    with tempfile.TemporaryDirectory(prefix="bloodstat-accept-pty-") as tmp:
        ctx = PtyContext(candidate=candidate, repo=ac.REPO, tmp_root=Path(tmp))
        for check_id, name, func in CHECKS:
            suite.run(check_id, name, lambda f=func: f(ctx))
    report = suite.report(extra={
        "scope": "PTY integration/failure drill acceptance; requires final integrated executable",
        "evidence_required": [
            "final integrated executable with live dashboard wiring",
            "both native architectures (arm64 and x86-64)",
            "real SSH/ordinary-user session outside test PTY",
            "24h soak and full performance protocol (scripts/measure_performance.py)",
        ] if suite.exit_code() != 0 else [],
    })
    ac.write_report(args.report_json, report)
    counts = report["counts"]
    print(f"summary: {counts['PASS']} pass, {counts['FAIL']} fail, {counts['SKIP']} skip")
    return suite.exit_code()


if __name__ == "__main__":
    sys.exit(main())
