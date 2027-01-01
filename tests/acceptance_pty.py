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
import native_docker_fixture as ndf  # noqa: E402


@dataclasses.dataclass
class PtyContext:
    candidate: Path
    repo: Path
    tmp_root: Path | None = None
    native_docker: bool = False

    @contextlib.contextmanager
    def fixture(self, **kwargs: Any) -> Iterator[ac.Fixture]:
        kwargs.setdefault("native_docker", self.native_docker)
        with tempfile.TemporaryDirectory(prefix="bloodstat-accept-pty-", dir=self.tmp_root) as tmp:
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


def start_session(
    ctx: PtyContext,
    fixture: ac.Fixture,
    *,
    cols: int = 80,
    rows: int = 24,
    args: Optional[list[str]] = None,
    term: str = "xterm-256color",
    env_extra: Optional[dict[str, Optional[str]]] = None,
    stdin_redirected: bool = False,
) -> ac.PtySession:
    env = _merge_env(fixture.env, env_extra)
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


def header_line(screen: ac.VirtualScreen) -> str:
    lines = screen.lines()
    return lines[0] if lines else ""


def header_has(screen: ac.VirtualScreen, token: str) -> bool:
    return token in header_line(screen)


def footer_line(screen: ac.VirtualScreen) -> str:
    for line in reversed(screen.lines()):
        if line.strip():
            return line
    return ""


def provider_ok(footer: str) -> bool:
    return any(token in footer for token in ("1-6", "Tab", "views"))


MINIMAL_FOOTER = "1-6 views  ? help  q quit"
VIEW_NUMBERS = {
    "Overview": 1,
    "Processes": 2,
    "Docker": 3,
    "Network": 4,
    "Storage": 5,
    "System": 6,
}


def header_state(screen: ac.VirtualScreen) -> Optional[str]:
    match = re.search(r"\b(PAUSED)\b", header_line(screen))
    return match.group(1) if match else None


def overview_header(screen: ac.VirtualScreen, host: Optional[str] = None) -> bool:
    host = host or socket.gethostname()
    head = header_line(screen)
    return (host in head or host.split(".")[0] in head) and "[1 Overview]" not in head


def view_in_header(screen: ac.VirtualScreen, title: str) -> bool:
    if title == "Overview":
        return overview_header(screen)
    return header_has(screen, title)


def assert_header(screen: ac.VirtualScreen, title: str, *, host: Optional[str] = None, paused: bool = False) -> None:
    head = header_line(screen)
    ac.check("LIVE" not in head, f"header still carries removed normal LIVE state: {head!r}")
    ac.check("frame" not in head.lower(), f"header still carries frame counter: {head!r}")
    if paused:
        ac.check("PAUSED" in head, f"paused header missing explicit PAUSED: {head!r}")
    else:
        ac.check("PAUSED" not in head, f"unexpected PAUSED in active header: {head!r}")
    if title == "Overview":
        ac.check("[1 Overview]" not in head, f"default Overview should have implicit view identity: {head!r}")
        if host is not None:
            ac.check(host in head or host.split(".")[0] in head,
                     f"Overview header missing host identity {host!r}: {head!r}")
    else:
        marker = f"[{VIEW_NUMBERS.get(title, '?')} {title}]"
        ac.check(marker in head, f"header missing view identity {marker!r}: {head!r}")
        if host is not None:
            ac.check(host not in head and host.split(".")[0] not in head,
                     f"non-Overview header duplicates hostname {host!r}: {head!r}")


def wait_view(session: ac.PtySession, title: str, timeout: float = 3.0) -> None:
    session.wait_until(lambda s: view_in_header(s, title), timeout=timeout, desc=f"view header {title}")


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


def host_lines_fingerprint(screen: ac.VirtualScreen) -> str:
    lines = screen.lines()
    picked = [line for line in lines if any(token in line for token in ("Host", "CPU", "Mem", "Memory", "RAM", "Disk", "Load"))]
    return "\n".join(picked)


def docker_source_text(screen: ac.VirtualScreen) -> str:
    """Return only Docker source rows, excluding warnings that mention Docker."""
    picked: list[str] = []
    for line in screen.lines():
        stripped = line.strip()
        if re.match(r"^(?:>\s*)?Docker\b", stripped):
            picked.append(stripped)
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
        # Keep Docker empty (valid zero) so the single Overview warning slot
        # carries the fresh disk pressure finding instead of a competing finding.
        fx.set_docker_mode("empty")
        with start_session(ctx, fx, cols=80, rows=24) as session:
            wait_useful(session)
            session.wait_until(
                lambda s: "Disk" in s.text() and "90%" in s.text()
                and ("Warning:" in s.text() or "Critical:" in s.text())
                and "collecting" not in s.text() and "Network  unavailable" not in s.text()
                and "0 running" in s.text(),
                timeout=7.0,
                desc="disk pressure warning with settled fresh-zero sources",
            )
            overview = session.screen.text()
            host = socket.gethostname()
            assert_header(session.screen, "Overview", host=host)
            ac.check(host in overview or host.split(".")[0] in overview, "80x24 overview missing host identity")
            ac.check(overview.count(host) == 1, f"80x24 overview should show host once: {overview!r}")
            for token in ("CPU", "Disk", "Docker"):
                ac.check(token in overview, f"80x24 overview missing {token}")
            ac.check("Memory" in overview, "80x24 overview missing memory")
            warning_lines = [line for line in overview.splitlines()
                             if "Warning:" in line or "Critical:" in line]
            ac.check(len(warning_lines) == 1,
                     f"80x24 overview must show exactly one plain-language warning: {warning_lines!r}")
            warning = warning_lines[0]
            ac.check("Disk" in warning and "90%" in warning and "Storage" in warning,
                     f"80x24 pressure warning missing resource/value/evidence path: {warning!r}")
            ac.check("Docker" in overview and "0 running" in overview and "0 stopped" in overview,
                     f"80x24 valid-zero Docker state missing: {overview!r}")
            footer = footer_line(session.screen)
            ac.check(footer == MINIMAL_FOOTER,
                     f"80x24 Overview footer should be minimal: {footer!r}")
            ac.check("Enter open" not in footer and "Enter inspect" not in footer and "s sort" not in footer,
                     f"80x24 Overview footer advertises inapplicable keys: {footer!r}")

            send_and_wait(session, b"5", lambda s: header_has(s, "Storage"), desc="Storage view")
            session.wait_until(lambda s: "/" in s.text() and ("90" in s.text()), timeout=3.0, desc="storage root 90%")
            storage_text = session.screen.text()
            ac.check(any(token in storage_text for token in ("WARN", "CRIT", "DISK_USAGE_HIGH", "90.0%", "90%")),
                     f"Storage view did not show the root pressure contributor: {storage_text!r}")

            send_and_wait(session, b"1", lambda s: overview_header(s), desc="return Overview")
            returned = session.screen.text()
            assert_header(session.screen, "Overview", host=host)
            ac.check(host in returned or host.split(".")[0] in returned, "returning to Overview lost host context")
            ac.check(("Warning:" in returned or "Critical:" in returned)
                     and "Disk" in returned and "Storage" in returned,
                     "returning to Overview lost the pressure finding")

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
            assert_header(session.screen, "Overview", host=socket.gethostname())
            send_and_wait(session, b"3", lambda s: header_has(s, "Docker"), desc="Docker view")
            assert_header(session.screen, "Docker", host=socket.gethostname())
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
        fx.set_docker_mode("empty")
        with start_session(ctx, fx, cols=120, rows=40) as session:
            wait_useful(session)
            host = socket.gethostname()
            sizes = [(120, 40), (80, 24), (40, 16), (32, 12), (80, 24)]
            seen: dict[str, str] = {}
            for index, (cols, rows) in enumerate(sizes):
                if index > 0:
                    session.resize(cols, rows)
                session.wait_until(
                    lambda s, c=cols: overview_header(s, host) and "CPU" in s.text() and "Disk" in s.text(),
                    timeout=4.0,
                    desc=f"redraw at {cols}x{rows}",
                )
                text = session.screen.text()
                seen[f"{cols}x{rows}"] = text
                assert_header(session.screen, "Overview", host=host)
                ac.check(text.count(host) == 1, f"{cols}x{rows}: host identity must appear once in screen: {text!r}")
                ac.check(" rst " not in text and " hl " not in text and " unhl " not in text,
                         f"{cols}x{rows}: Overview uses cryptic Docker abbreviations: {text!r}")
                header = header_line(session.screen)
                if cols >= 80:
                    ac.check(host in header and "uptime" in header,
                             f"{cols}x{rows}: header missing host/uptime identity: {header!r}")
                    ac.check("[1 Overview]" not in header, f"{cols}x{rows}: Overview header should be implicit: {header!r}")
                    for token in ("CPU", "Memory", "Disk", "Network", "Docker", "Top processes"):
                        ac.check(token in text, f"{cols}x{rows}: missing {token}")
                    warning_lines = [line for line in text.splitlines()
                                     if "Warning:" in line or "Critical:" in line]
                    ac.check(len(warning_lines) == 1 and "Disk" in warning_lines[0] and "90%" in warning_lines[0]
                             and "Storage" in warning_lines[0],
                             f"{cols}x{rows}: pressure warning missing or duplicated: {warning_lines!r}")
                    if cols >= 120:
                        # Wide layouts keep the same 80-column content measure;
                        # no wide-only panels, charts, columns or rows.
                        for line in session.screen.lines():
                            ac.check(len(line) <= 80, f"{cols}x{rows}: Overview line exceeds 80-column measure: {line!r}")
                        ac.check("|" not in text, f"{cols}x{rows}: Overview grew a wide two-column panel: {text!r}")
                        ac.check("Disk I/O" not in text and "Containers" not in text,
                                 f"{cols}x{rows}: Overview contains wide-only content: {text!r}")
                elif cols >= 40:
                    for token in ("CPU", "Memory", "Disk", "Network", "Docker"):
                        ac.check(token in text, f"{cols}x{rows}: missing compact {token}")
                    ac.check(("Warning:" in text or "Critical:" in text) and "Disk" in text and "90%" in text,
                             f"{cols}x{rows}: missing compact pressure warning: {text!r}")
                    ac.check(any(bar in text for bar in ("█", "░")),
                             f"{cols}x{rows}: compact layout should keep shortened bars: {text!r}")
                else:
                    ac.check(len(text.strip()) > 0, f"{cols}x{rows}: blank fallback")
                    for token in ("CPU", "Memory", "Disk", "Network", "Docker"):
                        ac.check(token in text, f"{cols}x{rows}: compact fallback missing {token}: {text!r}")
                    ac.check(("Warning:" in text or "Critical:" in text) and "Disk" in text and "90%" in text,
                             f"{cols}x{rows}: compact fallback missing warning: {text!r}")
                    ac.check("█" not in text and "░" not in text,
                             f"{cols}x{rows}: below 40 columns still renders bars: {text!r}")
                    ac.check("q" in text and "?" in text and "1-6" in text,
                             f"{cols}x{rows}: fallback missing recovery/navigation controls")
                footer = footer_line(session.screen)
                ac.check(footer == MINIMAL_FOOTER,
                         f"{cols}x{rows}: Overview footer should be minimal: {footer!r}")
                ac.check("Enter open" not in footer and "Enter inspect" not in footer
                         and "s sort" not in footer and "p:" not in footer and "w " not in footer,
                         f"{cols}x{rows}: Overview footer advertises removed/inapplicable hints: {footer!r}")

            # Height-only change and return should redraw in place.
            session.resize(80, 12)
            session.wait_until(lambda s: overview_header(s, host) and "CPU" in s.text() and "Docker" in s.text(),
                               timeout=3.0, desc="80x12 height-only")
            assert_header(session.screen, "Overview", host=host)
            short_text = session.screen.text()
            for token in ("CPU", "Memory", "Disk", "Network", "Docker"):
                ac.check(token in short_text, f"80x12: missing {token}: {short_text!r}")
            ac.check(("Warning:" in short_text or "Critical:" in short_text) and "Disk" in short_text,
                     f"80x12: missing pressure warning: {short_text!r}")
            session.resize(80, 24)
            session.wait_until(lambda s: overview_header(s, host) and "CPU" in s.text() and "Docker" in s.text(),
                               timeout=3.0, desc="80x24 restored")
            assert_header(session.screen, "Overview", host=host)
            restored_text = session.screen.text()
            ac.check("Top processes" in restored_text and "Network" in restored_text,
                     f"80x24: layout did not restore: {restored_text!r}")

            # Help toggles with only relevant hints and closing restores the view.
            send_and_wait(session, b"?", lambda s: "Help - Overview" in s.text(), desc="help open")
            assert_header(session.screen, "Overview", host=host)
            help_footer = footer_line(session.screen)
            ac.check(help_footer == "Esc close  ? help  q quit",
                     f"help footer missing minimal recovery keys: {help_footer!r}")
            help_text = session.screen.text()
            ac.check("current 5m" in help_text, "help does not surface selected history window")
            for token in ("1-6", "Tab/Shift+Tab", "Enter", "  w  1m/5m/15m", "  p          Pause", "q / Ctrl-C"):
                ac.check(token in help_text, f"help missing documented key {token!r}: {help_text!r}")
            send_and_wait(session, b"\x1b", lambda s: overview_header(s, host) and "CPU" in s.text()
                          and "Help - Overview" not in s.text(), desc="help close")
            send_and_wait(session, b"p", lambda s: header_state(s) == "PAUSED", desc="pause after resize")
            assert_header(session.screen, "Overview", host=host, paused=True)
            ac.check(footer_line(session.screen) == MINIMAL_FOOTER,
                     f"paused footer is not minimal: {footer_line(session.screen)!r}")
            send_and_wait(session, b"p", lambda s: header_state(s) is None and "PAUSED" not in header_line(s),
                          desc="resume after resize")
            assert_header(session.screen, "Overview", host=host)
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
                ("4", "Network", lambda t: "Network" in t and "aggregate" in t.lower()
                 and "excludes loopback" in t.lower()
                 and ("↓" in t or "↑" in t or "rx" in t.lower() or "tx" in t.lower())),
                ("5", "Storage", lambda t: "Storage" in t and "/" in t and ("Mounts" in t or "root pressure" in t or "mount" in t.lower())),
                ("6", "System", lambda t: "System" in t and (host in t or host.split(".")[0] in t)
                 and "Kernel" in t and "Load" in t and "RAM" in t and "Swap" in t
                 and "Per-core usage" in t),
            ]
            checked: list[str] = []
            for key, title, content_pred in view_checks:
                send_and_wait(session, key.encode(), lambda s, t=title: view_in_header(s, t), desc=f"{title} header")
                wait_seconds = 8.0 if title == "Docker" else 4.0
                session.wait_until(lambda s, p=content_pred: p(s.text()), timeout=wait_seconds, desc=f"{title} content")
                ac.check(view_in_header(session.screen, title), f"{title}: header missing after key {key}")
                assert_header(session.screen, title, host=host)
                ac.check("ok age" not in session.screen.text(),
                         f"{title}: routine freshness/status metadata leaked into desktop view")
                footer = footer_line(session.screen)
                ac.check("q" in footer and "?" in footer, f"{title}: footer missing q/help: {footer!r}")
                if title == "Overview":
                    ac.check(footer == MINIMAL_FOOTER, f"Overview footer should be minimal: {footer!r}")
                else:
                    ac.check("1-6" in footer and "q quit" in footer and "? help" in footer,
                             f"{title}: minimal footer missing navigation/help/quit: {footer!r}")
                    ac.check("Enter open" not in footer and "Enter inspect" not in footer
                             and "s sort" not in footer and "p:" not in footer and " w " not in footer
                             and "/" not in footer and "search" not in footer and "filter" not in footer,
                             f"{title} footer advertises non-minimal or inapplicable keys: {footer!r}")
                    ac.check(provider_ok(footer), f"{title} footer missing navigation: {footer!r}")
                if title in ("Overview", "System"):
                    ac.check(session.screen.text().count(host) == 1,
                             f"{title}: host identity should appear once in content")
                checked.append(title)

            # Full-screen process inspection at 80 columns as well as 120.
            send_and_wait(session, b"2", lambda s: header_has(s, "Processes"), desc="Processes 80 header")
            session.write(b"j")
            session.pump(0.2)
            session.write(b"\r")
            session.wait_until(lambda s: "Process" in s.text() and "PID" in s.text() and "Name" in s.text(),
                               timeout=3.0, desc="80-column process inspection")
            detail80 = session.screen.text()
            ac.check("Top processes" not in detail80, "80-column process inspection is not full-screen")
            assert_header(session.screen, "Processes", host=host)
            footer80 = footer_line(session.screen)
            ac.check(footer80 == "Esc back  ? help  q quit",
                     f"inspection footer should be minimal back/help/quit: {footer80!r}")
            send_and_wait(session, b"\x1b", lambda s: header_has(s, "Processes") and "PID" in s.text(),
                          timeout=3.0, desc="Esc leaves 80-column inspection")

            send_and_wait(session, b"1", lambda s: overview_header(s), desc="Overview return")
            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"six-view session quit exit {code}")
            assert_restored_and_reaped(session)

        with start_session(ctx, fx, cols=120, rows=30) as wide:
            wait_useful(wide)
            send_and_wait(wide, b"2", lambda s: header_has(s, "Processes"), desc="Processes header")
            wide.write(b"j")
            wide.pump(0.15)
            send_and_wait(wide, b"\r", lambda s: "Process" in s.text() and "PID" in s.text() and "Name" in s.text(),
                          timeout=3.0, desc="full-screen process inspection")
            detail = wide.screen.text()
            for token in ("PID", "Name", "RSS", "CPU"):
                ac.check(token in detail, f"process inspection at 120 cols missing {token}: {detail!r}")
            ac.check("Top processes" not in detail, "process inspection is not full-screen (Overview side panel remains)")
            assert_header(wide.screen, "Processes", host=socket.gethostname())
            wide_footer = footer_line(wide.screen)
            ac.check(wide_footer == "Esc back  ? help  q quit",
                     f"120-column inspection footer should be minimal back/help/quit: {wide_footer!r}")
            send_and_wait(wide, b"\x1b", lambda s: header_has(s, "Processes") and "PID" in s.text(), timeout=3.0,
                          desc="Esc leaves inspection")
            wide.write(b"q")
            code = wide.wait_exit(timeout=3.0)
            ac.check(code == 0, f"wide inspection session quit exit {code}")
            assert_restored_and_reaped(wide)
        return "keys 1-6 show required view content and inspection is full-screen at 120 columns", {
            "views": checked,
        }


# ---------------------------------------------------------------------------
# U3: 48x26 all-six phone views
# ---------------------------------------------------------------------------


PHONE_ASCII_FORBIDDEN = "─•·↓↑█░—▁▂▃▄▅▆▇"
PHONE_NORMAL_FOOTER = "1-6 views  ? help  q quit"
PHONE_VIEWS = [
    ("1", "Overview"),
    ("2", "Processes"),
    ("3", "Docker"),
    ("4", "Network"),
    ("5", "Storage"),
    ("6", "System"),
]
PHONE_BREAKPOINTS = [(49, 26, False), (48, 26, True), (48, 23, False), (48, 26, True)]


def selected_process_pid(screen: ac.VirtualScreen) -> Optional[str]:
    lines = screen.lines()
    for i, line in enumerate(lines):
        m = re.match(r"^>\s*(\d+)\b", line)
        if m:
            return m.group(1)
        if line.startswith("> ") and "Processes" not in line:
            for j in range(i, min(i + 3, len(lines))):
                m2 = re.search(r"\bPID (\d+)\b", lines[j])
                if m2:
                    return m2.group(1)
    return None


def selected_container_name(screen: ac.VirtualScreen) -> Optional[str]:
    for line in screen.lines():
        # Container rows are marked "> name"; status lines are ">Docker: ...".
        m = re.match(r"^>\s+(\S+)\s+", line)
        if m and m.group(1) not in ("Docker", "Containers", "Overview"):
            return m.group(1)
    return None


PHONE_PROCESS_ROW_RE = re.compile(r"PID (\d+) · user")


def phone_process_pids(screen: ac.VirtualScreen) -> list[str]:
    return PHONE_PROCESS_ROW_RE.findall(screen.text())


def phone_process_page_complete(
    screen: ac.VirtualScreen, range_text: str, rows: int = 6
) -> bool:
    text = screen.text()
    return (
        range_text in text
        and len(PHONE_PROCESS_ROW_RE.findall(text)) == rows
        and "q quit" in footer_line(screen)
    )


def phone_docker_page_names(screen: ac.VirtualScreen) -> list[str]:
    return sorted(set(re.findall(r"page-ctr-\d{2}", screen.text())))


def assert_phone_bounds(screen: ac.VirtualScreen, label: str) -> int:
    lines = screen.lines()
    ac.check(len(lines) == 26, f"{label}: expected 26 visible rows at 48x26, got {len(lines)}")
    ac.check(lines[0].strip() != "", f"{label}: header missing or scrolled off row 0: {lines!r}")
    visible = [line for line in lines if line.strip()]
    ac.check(2 < len(visible) <= 26, f"{label}: visible rows out of 48x26 bounds ({len(visible)}): {lines!r}")
    footer = footer_line(screen)
    ac.check("q" in footer and "?" in footer, f"{label}: footer missing quit/help controls: {footer!r}")
    text = "\n".join(lines)
    ac.check("\ufffd" not in text, f"{label}: replacement glyph in phone frame: {text!r}")
    for line in lines:
        ac.check(all(ord(ch) >= 0x20 and ord(ch) != 0x7F for ch in line),
                 f"{label}: control character in phone frame: {line!r}")
    return len(visible)


def check_phone_views(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        with start_session(ctx, fx, cols=48, rows=26) as session:
            wait_useful(session)
            host = socket.gethostname()
            short_host = host.split(".")[0]

            def identity(screen: ac.VirtualScreen, title: str) -> bool:
                if title == "Overview":
                    head = header_line(screen)
                    return host in head or short_host in head
                return title in header_line(screen)

            content_tokens = {
                "Overview": ["CPU", "Memory", "Disk /", "Network", "Docker"],
                "Processes": ["Processes", "NAME", "CPU", "RSS"],
                "Network": ["Network", "Interfaces ("],
                "Storage": ["Root", "Mounts (", "Devices ("],
                "System": ["System", "Kernel", "Load", "RAM", "Swap", "Per-core usage ("],
            }
            seen: dict[str, dict[str, Any]] = {}
            for key, title in PHONE_VIEWS:
                if key != "1":
                    send_and_wait(session, key.encode(), lambda s, t=title: identity(s, t),
                                  desc=f"{title} 48x26 header")
                ac.check(identity(session.screen, title),
                         f"{title}: 48x26 header identity missing: {header_line(session.screen)!r}")
                visible = assert_phone_bounds(session.screen, title)
                body_text = session.screen.text()
                if title == "Docker":
                    ac.check(any(tok in body_text for tok in ("Containers (", "collecting", "unavailable", "disabled", "0 containers")),
                             f"Docker: 48x26 phone body missing distinct Docker state/inventory: {body_text!r}")
                else:
                    for token in content_tokens[title]:
                        ac.check(token in body_text,
                                 f"{title}: 48x26 phone body missing {token!r}: {body_text!r}")
                if title in ("Overview", "System"):
                    ac.check(body_text.count(host) == 1,
                             f"{title} 48x26 should keep host identity once: {body_text!r}")
                normal_footer = footer_line(session.screen)
                ac.check(normal_footer == PHONE_NORMAL_FOOTER,
                         f"{title}: 48x26 phone footer should be minimal and unwrapped: {normal_footer!r}")
                ac.check("LIVE" not in header_line(session.screen),
                         f"{title}: 48x26 phone header should not show LIVE: {header_line(session.screen)!r}")

                send_and_wait(session, b"?", lambda s, t=title: identity(s, t) and "Help" in s.text()
                              and "Esc" in footer_line(s), desc=f"{title} 48x26 help")
                assert_phone_bounds(session.screen, f"{title} help")
                help_footer = footer_line(session.screen)
                ac.check("Esc" in help_footer and "q" in help_footer,
                         f"{title}: help footer missing recovery keys: {help_footer!r}")
                send_and_wait(session, b"\x1b", lambda s, t=title, f=help_footer: identity(s, t)
                              and footer_line(s) != f, desc=f"{title} 48x26 help close")
                ac.check(identity(session.screen, title), f"{title}: identity lost after closing help")

                send_and_wait(session, b"p", lambda s, t=title: identity(s, t) and "PAUSED" in header_line(s),
                              desc=f"{title} 48x26 pause")
                assert_phone_bounds(session.screen, f"{title} paused")
                send_and_wait(session, b"p", lambda s, t=title: identity(s, t) and "PAUSED" not in header_line(s),
                              desc=f"{title} 48x26 resume")
                ac.check(identity(session.screen, title), f"{title}: identity lost after resume")
                seen[title] = {"header": header_line(session.screen), "visible_rows": visible}

            send_and_wait(session, b"1", lambda s: (host in header_line(s) or short_host in header_line(s))
                          and "CPU" in s.text() and "Docker" in s.text(), desc="return to Overview at 48x26")
            assert_phone_bounds(session.screen, "Overview return")
            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"48x26 phone session quit exit {code}")
            assert_restored_and_reaped(session)

        # Explicit unavailable/disabled state at 48x26 must never look like zero.
        with start_session(ctx, fx, cols=48, rows=26, args=["--docker", "off"]) as session:
            wait_useful(session)
            send_and_wait(session, b"3", lambda s: header_has(s, "Docker") and "disabled" in s.text(),
                          timeout=4.0, desc="phone Docker disabled state")
            assert_phone_bounds(session.screen, "Docker disabled")
            disabled_text = session.screen.text()
            ac.check("0 containers" not in disabled_text and "running 0" not in disabled_text,
                     f"disabled Docker fabricated zero inventory: {disabled_text!r}")
            send_and_wait(session, b"1", lambda s: socket.gethostname() in header_line(s)
                          or socket.gethostname().split(".")[0] in header_line(s),
                          desc="return Overview from Docker disabled")
            overview_disabled = session.screen.text()
            ac.check("Docker" in overview_disabled and "disabled" in overview_disabled,
                     f"Overview 48x26 did not show explicit Docker disabled state: {overview_disabled!r}")
            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"48x26 disabled-state session quit exit {code}")
            assert_restored_and_reaped(session)
        return "48x26 all six phone views stay within 26 rows with identity, help, pause, return and explicit disabled state", {
            "views": seen,
            "disabled_excerpt": disabled_text[:300],
        }


# ---------------------------------------------------------------------------
# U3: 48x26 phone long-list paging
# ---------------------------------------------------------------------------


def check_phone_paging(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    probes: list[subprocess.Popen] = []
    with ctx.fixture() as fx:
        ps_lines: list[str] = []
        stats_lines: list[str] = []
        inspect_lines: list[str] = []
        for i in range(14):
            cid = f"{i + 1:012x}"
            name = f"page-ctr-{i:02d}"
            ps_lines.append(f"{cid}\t{name}\trunning\tUp 1 minute (healthy)")
            stats_lines.append(f"{cid}\t{name}\t1.00%\t10MiB / 100MiB")
            inspect_lines.append(f"{cid}\t/{name}\trunning\t0")
        fx.set_docker_data(
            ps="\n".join(ps_lines) + "\n",
            stats="\n".join(stats_lines) + "\n",
            inspect="\n".join(inspect_lines) + "\n",
        )
        try:
            first, probe_comm = spawn_probe_process(fx.root)
            probes.append(first)
            for _ in range(8):
                extra, _ = spawn_existing_probe(fx.root)
                probes.append(extra)
            with start_session(ctx, fx, cols=48, rows=26) as session:
                wait_useful(session)
                send_and_wait(session, b"2", lambda s: header_has(s, "Processes"),
                              desc="phone paging Processes view")
                send_and_wait(session, b"/", lambda s: "Enter accept" in footer_line(s),
                              desc="phone paging process search")
                session.write(probe_comm[:9].encode())
                session.wait_until(lambda s: probe_comm[:9] in s.text(), timeout=2.0,
                                   desc="phone paging typed probe filter")
                send_and_wait(session, b"\r",
                              lambda s: "Enter accept" not in footer_line(s)
                              and phone_process_page_complete(s, "rows 1-6 of 9"),
                              timeout=3.0, desc="phone paging filtered long process list")
                before_pids = phone_process_pids(session.screen)
                ac.check(len(before_pids) == 6,
                         f"phone Processes first page should show 6 rows, got {before_pids!r}")
                send_and_wait(session, b"g",
                              lambda s: phone_process_page_complete(s, "rows 1-6 of 9")
                              and selected_process_pid(s) is not None,
                              desc="phone paging select first process")
                first_selected = selected_process_pid(session.screen)
                session.write(b"\x1b[6~")
                session.wait_until(lambda s: phone_process_page_complete(s, "rows 2-7 of 9"),
                                   timeout=3.0,
                                   desc="phone process PageDown advances one compact page")
                after_pids = phone_process_pids(session.screen)
                ac.check(len(after_pids) == 6,
                         f"phone Processes PageDown should show 6 rows, got {after_pids!r}")
                new_pids = [pid for pid in after_pids if pid not in set(before_pids)]
                ac.check(len(new_pids) == 1,
                         f"phone process PageDown skipped entries: before={before_pids!r} after={after_pids!r}")
                paged_selected = selected_process_pid(session.screen)
                ac.check(paged_selected in after_pids and paged_selected != first_selected,
                         f"phone process PageDown lost selected identity: selected={paged_selected!r} rows={after_pids!r}")
                send_and_wait(session, b"\r",
                              lambda s: f"Process {paged_selected} " in s.text()
                              and f"Identity  PID {paged_selected}" in s.text()
                              and "Esc back" in footer_line(s),
                              desc="phone process inspect opens selected identity")
                assert_phone_bounds(session.screen, "process inspect")
                inspect_footer = footer_line(session.screen)
                ac.check("Esc back" in inspect_footer and "q" in inspect_footer,
                         f"process inspect footer missing recovery: {inspect_footer!r}")
                ac.check("rows 2-7 of 9" not in session.screen.text(),
                         "process inspect retained list rows instead of full-screen detail")
                send_and_wait(session, b"\x1b",
                              lambda s: phone_process_page_complete(s, "rows 2-7 of 9")
                              and selected_process_pid(s) == paged_selected,
                              desc="Esc returns from process inspect with selected identity")
                session.write(b"\x1b[5~")
                session.wait_until(lambda s: phone_process_page_complete(s, "rows 1-6 of 9"),
                                   timeout=3.0,
                                   desc="phone process PageUp returns one compact page")
                back_pids = phone_process_pids(session.screen)
                ac.check(back_pids == before_pids,
                         f"phone process PageUp did not restore first page: {back_pids!r}")
                ac.check(selected_process_pid(session.screen) == before_pids[0],
                         f"phone process PageUp did not keep first-row selection: {selected_process_pid(session.screen)!r}")

                expected_first = [f"page-ctr-{i:02d}" for i in range(6)]
                expected_second = [f"page-ctr-{i:02d}" for i in range(1, 7)]
                send_and_wait(session, b"3", lambda s: header_has(s, "Docker"),
                              desc="phone paging Docker view")
                session.wait_until(lambda s: "Containers (14/14)" in s.text(), timeout=10.0,
                                   desc="phone paging long Docker list")
                session.wait_until(
                    lambda s: phone_docker_page_names(s) == expected_first
                    and footer_line(s) == PHONE_NORMAL_FOOTER,
                    timeout=3.0, desc="phone paging Docker first page",
                )
                send_and_wait(session, b"j",
                              lambda s: selected_container_name(s) == "page-ctr-00"
                              and phone_docker_page_names(s) == expected_first
                              and footer_line(s) == PHONE_NORMAL_FOOTER,
                              desc="phone paging select first container")
                before_docker = phone_docker_page_names(session.screen)
                ac.check(before_docker == expected_first,
                         f"phone Docker first page should show {expected_first!r}, got {before_docker!r}")
                session.write(b"\x1b[6~")
                session.wait_until(
                    lambda s: selected_container_name(s) == "page-ctr-06"
                    and phone_docker_page_names(s) == expected_second
                    and footer_line(s) == PHONE_NORMAL_FOOTER,
                    timeout=3.0,
                    desc="phone Docker PageDown advances one compact page",
                )
                after_docker = phone_docker_page_names(session.screen)
                ac.check(after_docker == expected_second,
                         f"phone Docker PageDown skipped entries: got {after_docker!r}")
                send_and_wait(session, b"\r",
                              lambda s: "Container page-ctr-06" in s.text()
                              and "Esc back" in footer_line(s),
                              desc="phone Docker inspect opens selected container")
                assert_phone_bounds(session.screen, "docker inspect")
                docker_inspect_text = session.screen.text()
                ac.check("ID        000000000007" in docker_inspect_text,
                         f"container inspect missing full identity: {docker_inspect_text!r}")
                ac.check("Esc back" in footer_line(session.screen),
                         f"container inspect footer missing Esc back: {footer_line(session.screen)!r}")
                ac.check("Containers (" not in docker_inspect_text,
                         "container inspect retained list instead of full-screen detail")
                send_and_wait(session, b"\x1b",
                              lambda s: "Containers (14/14)" in s.text()
                              and selected_container_name(s) == "page-ctr-06"
                              and phone_docker_page_names(s) == expected_second
                              and footer_line(s) == PHONE_NORMAL_FOOTER,
                              desc="Esc returns from Docker inspect with selected identity")
                session.write(b"\x1b[5~")
                session.wait_until(
                    lambda s: selected_container_name(s) == "page-ctr-00"
                    and phone_docker_page_names(s) == expected_first
                    and footer_line(s) == PHONE_NORMAL_FOOTER,
                    timeout=3.0, desc="phone Docker PageUp returns one compact page",
                )
                back_docker = phone_docker_page_names(session.screen)
                ac.check(back_docker == expected_first,
                         f"phone Docker PageUp did not restore first page: {back_docker!r}")
                ac.check(selected_container_name(session.screen) == "page-ctr-00",
                         f"phone Docker PageUp did not keep first-row selection: {selected_container_name(session.screen)!r}")
                session.write(b"q")
                code = session.wait_exit(timeout=3.0)
                ac.check(code == 0, f"phone paging session quit exit {code}")
                assert_restored_and_reaped(session)
        finally:
            for proc in probes:
                cleanup_extra_process(proc)
    return "48x26 long process and Docker lists page by rendered compact capacity without skipped entries", {
        "page_process_rows": 6,
        "page_docker_rows": 6,
    }


# ---------------------------------------------------------------------------
# U3: 48x26 phone breakpoint sequence and color/ASCII/no-color comparison
# ---------------------------------------------------------------------------


def _set_phone_docker_data(fx: ac.Fixture) -> None:
    ps_lines: list[str] = []
    stats_lines: list[str] = []
    inspect_lines: list[str] = []
    for i in range(14):
        cid = f"{i + 1:012x}"
        name = f"page-ctr-{i:02d}"
        health = "unhealthy" if i == 2 else "healthy"
        ps_lines.append(f"{cid}\t{name}\trunning\tUp 1 minute ({health})")
        stats_lines.append(f"{cid}\t{name}\t1.00%\t10MiB / 100MiB")
        inspect_lines.append(f"{cid}\t/{name}\trunning\t0")
    fx.set_docker_data(
        ps="\n".join(ps_lines) + "\n",
        stats="\n".join(stats_lines) + "\n",
        inspect="\n".join(inspect_lines) + "\n",
    )


def _phone_fixture_data(fx: ac.Fixture) -> tuple[list[subprocess.Popen], str]:
    _set_phone_docker_data(fx)
    probes: list[subprocess.Popen] = []
    first, probe_comm = spawn_probe_process(fx.root)
    probes.append(first)
    for _ in range(8):
        extra, _ = spawn_existing_probe(fx.root)
        probes.append(extra)
    return probes, probe_comm


def _assert_breakpoint(
    session: ac.PtySession,
    label: str,
    title: str,
    getter: Callable[[ac.VirtualScreen], Optional[str]],
    selected: str,
    expect_phone: bool,
    forbidden: tuple[str, ...],
) -> dict[str, Any]:
    screen = session.screen
    head, foot, text = header_line(screen), footer_line(screen), screen.text()
    ac.check(getter(screen) == selected,
             f"{label}: selected identity {selected!r} lost: {getter(screen)!r}: {text!r}")
    ac.check("LIVE" not in head, f"{label}: header still says removed LIVE: {head!r}")
    if expect_phone:
        assert_phone_bounds(screen, label)
        ac.check(foot == PHONE_NORMAL_FOOTER, f"{label}: phone footer not minimal: {foot!r}")
        ac.check("j/k" not in foot, f"{label}: phone footer kept desktop hints: {foot!r}")
        for token in forbidden:
            ac.check(token not in text, f"{label}: stale desktop row {token!r}: {text!r}")
    else:
        marker = f"[{VIEW_NUMBERS[title]} {title}]"
        ac.check(marker in head, f"{label}: desktop header missing view identity {marker!r}: {head!r}")
        ac.check("PAUSED" not in head, f"{label}: unexpected PAUSED in desktop header: {head!r}")
        ac.check("1-6 views" in foot and "? help" in foot and "q quit" in foot,
                 f"{label}: desktop footer not minimal navigation/help/quit: {foot!r}")
        ac.check("j/k" not in foot and "p:" not in foot and " w " not in foot,
                 f"{label}: desktop footer kept old/removed hints: {foot!r}")
    return {
        "layout": "phone" if expect_phone else "desktop",
        "header": head,
        "footer": foot,
        "selected": getter(screen),
    }


def check_phone_breakpoints(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    probes: list[subprocess.Popen] = []
    evidence: dict[str, Any] = {}
    with ctx.fixture(df_used_kb=90000, df_avail_kb=10000) as fx:
        try:
            probes, probe_comm = _phone_fixture_data(fx)
            with start_session(ctx, fx, cols=48, rows=26) as session:
                wait_useful(session)
                # Docker: page to page-ctr-06, then walk the breakpoint sequence.
                send_and_wait(session, b"3", lambda s: header_has(s, "Docker"),
                              desc="breakpoint Docker view")
                session.wait_until(lambda s: "Containers (14/14)" in s.text(),
                                   timeout=10.0, desc="breakpoint Docker inventory")
                send_and_wait(session, b"j", lambda s: selected_container_name(s) == "page-ctr-00",
                              desc="select Docker row")
                session.write(b"\x1b[6~")
                session.wait_until(lambda s: selected_container_name(s) == "page-ctr-06",
                                   timeout=3.0, desc="Docker selection pages to 06")
                docker_selected = "page-ctr-06"
                for cols, rows, expect_phone in PHONE_BREAKPOINTS:
                    session.resize(cols, rows)
                    if expect_phone:
                        session.wait_until(lambda s: selected_container_name(s) == docker_selected
                                           and footer_line(s) == PHONE_NORMAL_FOOTER,
                                           timeout=4.0, desc=f"Docker phone restore {cols}x{rows}")
                    else:
                        session.wait_until(lambda s: view_in_header(s, "Docker")
                                           and selected_container_name(s) == docker_selected,
                                           timeout=4.0, desc=f"Docker desktop {cols}x{rows}")
                    evidence[f"docker_{cols}x{rows}"] = _assert_breakpoint(
                        session, f"Docker {cols}x{rows}", "Docker", selected_container_name, docker_selected,
                        expect_phone, ("HEALTH", "RST"))
                evidence["docker_selected"] = docker_selected

                # Processes: filter the 9 probes, page, then walk the same sequence.
                send_and_wait(session, b"2", lambda s: header_has(s, "Processes"),
                              desc="breakpoint Processes view")
                send_and_wait(session, b"/", lambda s: "Enter accept" in footer_line(s),
                              desc="breakpoint process search")
                session.write(probe_comm[:9].encode())
                session.wait_until(lambda s: probe_comm[:9] in s.text(), timeout=2.0,
                                   desc="breakpoint probe filter typed")
                send_and_wait(session, b"\r",
                              lambda s: phone_process_page_complete(s, "rows 1-6 of 9"),
                              timeout=3.0, desc="breakpoint filtered process list")
                session.write(b"g")
                session.pump(0.2)
                session.write(b"\x1b[6~")
                session.wait_until(lambda s: phone_process_page_complete(s, "rows 2-7 of 9")
                                   and selected_process_pid(s) is not None,
                                   timeout=3.0, desc="breakpoint process PageDown")
                selected_pid = selected_process_pid(session.screen)
                ac.check(selected_pid is not None, "breakpoint process selection missing after paging")
                for cols, rows, expect_phone in PHONE_BREAKPOINTS:
                    session.resize(cols, rows)
                    if expect_phone:
                        session.wait_until(lambda s: selected_process_pid(s) == selected_pid
                                           and footer_line(s) == PHONE_NORMAL_FOOTER,
                                           timeout=4.0, desc=f"Processes phone restore {cols}x{rows}")
                    else:
                        session.wait_until(lambda s: view_in_header(s, "Processes")
                                           and selected_process_pid(s) == selected_pid,
                                           timeout=4.0, desc=f"Processes desktop {cols}x{rows}")
                    evidence[f"processes_{cols}x{rows}"] = _assert_breakpoint(
                        session, f"Processes {cols}x{rows}", "Processes", selected_process_pid, selected_pid,
                        expect_phone, ("PID USER CPU RSS NAME",))
                evidence["process_selected_pid"] = selected_pid
                send_and_wait(session, b"1", lambda s: "CPU" in s.text() and "Docker" in s.text(),
                              desc="breakpoint return Overview")
                session.write(b"q")
                code = session.wait_exit(timeout=3.0)
                ac.check(code == 0, f"breakpoint session quit exit {code}")
                assert_restored_and_reaped(session)
        finally:
            for proc in probes:
                cleanup_extra_process(proc)
    return "48x26 -> 49x26 -> 48x26 -> 48x23 -> 48x26 keeps selected identity and restores phone layout", evidence


PHONE_PALETTE_MODES = [
    ("truecolor", {"COLORTERM": "truecolor"}, "color"),
    ("ansi256", {"COLORTERM": ""}, "color"),
    ("ascii", {"NO_COLOR": "1"}, "plain"),
    ("no-color", {"NO_COLOR": "1", "COLORTERM": "truecolor"}, "plain"),
]
PHONE_VIEW_ANCHORS = {
    "Overview": ["Warning:", "Memory", "Disk /", "Network", "Docker", "Top processes"],
    "Processes": ["Processes", "rows 1-", "NAME", "CPU", "RSS"],
    "Docker": ["Docker", "Containers (14/14)", "running 14", "exited 0", "healthy 13", "unhealthy 1", "page-ctr-00"],
    "Network": ["Network aggregate (excl loopback)", "Interfaces (", "rx trend"],
    "Storage": ["Storage", "Root", "Mounts (", "Devices (", "WARN", "90.0%"],
    "System": ["System", "Kernel", "Load", "RAM", "Swap", "Per-core usage ("],
}
PHONE_FOCUS = {
    "Overview": ">CPU", "Processes": ">Processes", "Docker": ">Docker",
    "Network": ">Network", "Storage": ">Storage", "System": ">System",
}
PHONE_TAB_FOCUS = {
    "Overview": ">Memory", "Docker": ">Containers", "Network": ">Interfaces",
    "Storage": ">Devices", "System": ">Per-core usage",
}
PHONE_PLAIN_SEVERITY = {"Overview": "Warning:", "Storage": "WARN", "Docker": "unhealthy"}


def check_phone_palettes(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    host = socket.gethostname()
    evidence: dict[str, Any] = {
        "expected_differences": {
            "all": "Color truecolor/ANSI256 frames emit SGR styling only; ASCII/NO_COLOR emit no color SGR; severity words and '>' focus/selection markers stay text-visible.",
            "Overview": "Unicode bullet, rule and bars become |, - and #-; Warning: and >CPU remain unchanged.",
            "Processes": "Unicode separators become |; rows/NAME/CPU/RSS and >Processes focus remain unchanged.",
            "Docker": "Unicode separators become |; counts/health words and >Docker focus remain unchanged.",
            "Network": "Unicode arrows, separators and sparkline glyphs become v/^, | and ASCII sparkline/pattern characters; aggregate anchors remain.",
            "Storage": "Unicode rule, bars and separators become -/#-/|; WARN, 90.0% and >Storage remain unchanged.",
            "System": "Unicode bullet/separators/rule/bar/sparkline become ASCII equivalents; Kernel/Load/RAM/Swap anchors remain.",
        },
        "modes": {},
        "frames": {},
    }
    with ctx.fixture(df_used_kb=90000, df_avail_kb=10000) as fx:
        _set_phone_docker_data(fx)
        for mode_name, env_extra, palette_kind in PHONE_PALETTE_MODES:
            frames: dict[str, str] = {}
            plain = palette_kind == "plain"
            with start_session(ctx, fx, cols=48, rows=26, env_extra=env_extra) as session:
                wait_useful(session)
                for key, title in PHONE_VIEWS:
                    if key != "1":
                        send_and_wait(session, key.encode(),
                                      lambda s, t=title: title in header_line(s),
                                      desc=f"{mode_name} {title} header")
                    session.wait_until(
                        lambda s, t=title: all(a in s.text() for a in PHONE_VIEW_ANCHORS[t]),
                        timeout=10.0 if title == "Docker" else 4.0,
                        desc=f"{mode_name} {title} anchors",
                    )
                    assert_phone_bounds(session.screen, f"{mode_name} {title}")
                    text = session.screen.text()
                    footer = footer_line(session.screen)
                    ac.check(footer == PHONE_NORMAL_FOOTER,
                             f"{mode_name} {title}: footer not minimal: {footer!r}")
                    if title in ("Overview", "System"):
                        ac.check(text.count(host) == 1,
                                 f"{mode_name} {title}: host identity must appear once: {text!r}")
                    ac.check(any(line.startswith(PHONE_FOCUS[title]) for line in session.screen.lines()),
                             f"{mode_name} {title}: focus marker {PHONE_FOCUS[title]!r} missing: {text!r}")
                    if plain:
                        leaked = [ch for ch in PHONE_ASCII_FORBIDDEN if ch in text]
                        ac.check(not leaked,
                                 f"{mode_name} {title}: Unicode glyphs leaked into plain frame: {leaked!r}")
                        ac.check("-" * 48 in session.screen.lines(),
                                 f"{mode_name} {title}: ASCII rule line missing: {text!r}")
                        if title in PHONE_PLAIN_SEVERITY:
                            word = PHONE_PLAIN_SEVERITY[title]
                            ac.check(word in text,
                                     f"{mode_name} {title}: severity word {word!r} missing: {text!r}")
                        if title in PHONE_TAB_FOCUS:
                            moved = PHONE_TAB_FOCUS[title]
                            send_and_wait(session, b"\t",
                                          lambda s, m=moved: any(line.startswith(m) for line in s.lines()),
                                          desc=f"{mode_name} {title} Tab focus {moved}")
                        else:
                            send_and_wait(session, b"j",
                                          lambda s: selected_process_pid(s) is not None,
                                          desc=f"{mode_name} Processes selection marker")
                    frames[title] = text
                raw = session.raw_output()
                if plain:
                    color = sgr_color_sequences(raw)
                    ac.check(not color, f"{mode_name}: plain palette emitted color SGR: {color[:4]!r}")
                else:
                    expected = b"38;2;" if mode_name == "truecolor" else b"38;5;"
                    other = b"38;5;" if mode_name == "truecolor" else b"38;2;"
                    ac.check(expected in raw, f"{mode_name}: expected palette SGR {expected!r} missing")
                    ac.check(other not in raw, f"{mode_name}: unexpected palette SGR {other!r} present")
                session.write(b"q")
                code = session.wait_exit(timeout=3.0)
                ac.check(code == 0, f"{mode_name} palette session quit exit {code}")
                assert_restored_and_reaped(session)
            evidence["frames"][mode_name] = frames
            evidence["modes"][mode_name] = {
                "palette": palette_kind,
                "views": {title: {"lines": len(text.splitlines()), "header": text.splitlines()[0],
                                  "footer": text.splitlines()[-1]} for title, text in frames.items()},
            }
    return "48x26 phone views keep anchors, focus and severity across color, ANSI256, ASCII and NO_COLOR", evidence


# ---------------------------------------------------------------------------
# U4: search, sort, pause, identity disappearance and context preservation
# ---------------------------------------------------------------------------


def _wait_probe_process_ready(
    proc: subprocess.Popen,
    expected_comm: Optional[str],
    timeout: float = 2.0,
) -> str:
    """Wait for a fixture child to be fully visible in /proc before sampling."""
    deadline = time.monotonic() + timeout
    last_comm = ""
    comm = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(
                f"probe process {proc.pid} exited before it was ready (code {proc.returncode})"
            )
        try:
            comm = Path(f"/proc/{proc.pid}/comm").read_text(encoding="utf-8").strip()
            stat_text = Path(f"/proc/{proc.pid}/stat").read_text(
                encoding="utf-8", errors="replace"
            )
            status_text = Path(f"/proc/{proc.pid}/status").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            comm = ""
            stat_text = ""
            status_text = ""
        if (
            comm
            and comm == last_comm
            and (expected_comm is None or comm == expected_comm)
            and stat_text
            and "Uid:" in status_text
        ):
            return comm
        last_comm = comm
        time.sleep(0.01)
    raise AssertionError(
        f"probe process {proc.pid} did not become ready as {expected_comm!r} within {timeout:.1f}s"
    )


def spawn_probe_process(root: Path) -> tuple[subprocess.Popen, str]:
    name = "bsacprobe"
    source = Path("/bin/sleep")
    target = root / name
    fallback = False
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
        fallback = True
        script = root / name
        script.write_text(
            f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8"
        )
        script.chmod(0o755)
        proc = subprocess.Popen([str(script), "30"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    comm = _wait_probe_process_ready(proc, None if fallback else name)
    return proc, comm


def spawn_existing_probe(root: Path) -> tuple[subprocess.Popen, str]:
    target = root / "bsacprobe"
    proc = subprocess.Popen([str(target), "30"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    comm = _wait_probe_process_ready(proc, "bsacprobe")
    return proc, comm


def check_pause_search_inspect(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        probe_proc, probe_comm = spawn_probe_process(fx.root)
        extra_proc: Optional[subprocess.Popen] = None
        try:
            with start_session(ctx, fx, cols=100, rows=28) as session:
                wait_useful(session)
                assert_header(session.screen, "Overview", host=socket.gethostname())
                send_and_wait(session, b"2", lambda s: header_has(s, "Processes"), desc="Processes view")
                assert_header(session.screen, "Processes", host=socket.gethostname())
                filter_term = probe_comm[:9]
                send_and_wait(session, b"/", lambda s: "Enter accept" in footer_line(s) and "Esc cancel" in footer_line(s),
                              desc="search input")
                search_footer = footer_line(session.screen)
                ac.check("Enter accept" in search_footer and "Esc cancel" in search_footer,
                         f"search footer missing accept/cancel hints: {search_footer!r}")
                ac.check("q quit" not in search_footer and "Enter inspect" not in search_footer,
                         f"search footer advertises inapplicable keys: {search_footer!r}")
                session.write(filter_term.encode())
                session.wait_until(lambda s: filter_term in s.text(), timeout=2.0, desc="typed filter")
                send_and_wait(session, b"\r",
                              lambda s: f'filter="{filter_term}"' in s.text() or (filter_term in s.text() and "Enter accept" not in s.text()),
                              timeout=3.0, desc="accepted filter")
                filtered = session.screen.text()
                ac.check(probe_comm in filtered, f"filtered process list lost the probe: {filtered!r}")
                ac.check("python" not in filtered.lower() or probe_comm in filtered, "filter did not narrow the list")

                # Search cancel restores the prior context without applying edits.
                send_and_wait(session, b"/", lambda s: "Enter accept" in footer_line(s), desc="search reopen")
                session.write(b"zzz")
                session.wait_until(lambda s: "zzz" in footer_line(s), timeout=2.0, desc="typed cancelled search")
                send_and_wait(session, b"\x1b", lambda s: "Enter accept" not in footer_line(s), desc="search cancel")
                cancelled = session.screen.text()
                ac.check(f'filter="{filter_term}"' in cancelled or filter_term in cancelled,
                         f"search cancel lost prior filter context: {cancelled!r}")

                # w cycles the history window, observable in help (not footer)
                # and still capped at configured retention.
                send_and_wait(session, b"?", lambda s: "Help - Processes" in s.text()
                              and "current 5m" in s.text(), timeout=2.5, desc="help shows current 5m")
                help_text = session.screen.text()
                for token in ("1-6", "Tab/Shift+Tab", "Enter", "  w  1m/5m/15m", "  p          Pause", "q / Ctrl-C"):
                    ac.check(token in help_text, f"help missing documented key {token!r}: {help_text!r}")
                ac.check("w 5m" not in footer_line(session.screen),
                         f"help footer advertises window metadata: {footer_line(session.screen)!r}")
                send_and_wait(session, b"w", lambda s: "current 1m" in s.text(), timeout=2.0, desc="window 1m in help")
                send_and_wait(session, b"w", lambda s: "current 5m" in s.text() and "current 1m" not in s.text(),
                              timeout=2.0, desc="window 5m in help")
                send_and_wait(session, b"w", lambda s: "current 5m" in s.text() and "current 15m" not in s.text(),
                              timeout=2.0, desc="window capped at retention in help")
                assert_header(session.screen, "Processes", host=socket.gethostname())
                send_and_wait(session, b"\x1b", lambda s: "Help - Processes" not in s.text()
                              and header_has(s, "Processes"), timeout=2.0, desc="help close")

                send_and_wait(session, b"r", lambda s: "rev" in s.text().lower(), desc="reverse sort")
                send_and_wait(session, b"p", lambda s: header_state(s) == "PAUSED", timeout=3.0, desc="pause")
                assert_header(session.screen, "Processes", host=socket.gethostname(), paused=True)
                session.pump(0.15)
                paused_text = session.screen.text()
                paused_footer = footer_line(session.screen)
                ac.check("p:on" not in paused_footer and "p:off" not in paused_footer,
                         f"paused footer should not advertise pause state: {paused_footer!r}")
                ac.check("1-6" in paused_footer and "? help" in paused_footer and "q quit" in paused_footer,
                         f"paused footer lost minimal controls: {paused_footer!r}")
                # Collection continues with a new matching process while the
                # displayed snapshot must stay frozen.
                extra_proc, _ = spawn_existing_probe(fx.root)
                time.sleep(1.3)
                session.pump(0.25)
                after_pause = session.screen.text()
                ac.check(header_state(session.screen) == "PAUSED", "pause state lost while collection continued")
                ac.check(after_pause == paused_text,
                         f"displayed snapshot changed while paused:\n--- before ---\n{paused_text}\n--- after ---\n{after_pause}")
                ac.check(str(extra_proc.pid) not in after_pause, "new process appeared on screen while paused")

                send_and_wait(session, b"p", lambda s: header_state(s) is None
                              and "PAUSED" not in header_line(s), timeout=3.0, desc="resume")
                resumed = False
                resumed_text = ""
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    session.pump(0.05)
                    text = session.screen.text()
                    if str(extra_proc.pid) in text and text != paused_text:
                        resumed = True
                        resumed_text = text
                        break
                ac.check(resumed, "resume did not advance to newest snapshot containing the new process")
                ac.check(str(extra_proc.pid) in resumed_text, "resumed snapshot did not show newest process identity")
                cleanup_extra_process(extra_proc)
                extra_proc = None

                send_and_wait(session, b"g", lambda s: True, timeout=1.0, desc="select first row")
                session.write(b"\r")
                session.wait_until(lambda s: "Process" in s.text() and "PID" in s.text() and "Name" in s.text(),
                                   timeout=3.0, desc="process inspection")
                inspect_text = session.screen.text()
                ac.check(probe_comm in inspect_text, f"inspection did not show filtered probe: {inspect_text!r}")
                ac.check("RSS" in inspect_text and "CPU" in inspect_text, "inspection missing CPU/RSS")
                assert_header(session.screen, "Processes", host=socket.gethostname())
                inspect_footer = footer_line(session.screen)
                ac.check(inspect_footer == "Esc back  ? help  q quit",
                         f"inspection footer should be minimal back/help/quit: {inspect_footer!r}")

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
                              lambda s: header_has(s, "Processes")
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
            cleanup_extra_process(extra_proc)
            cleanup_extra_process(probe_proc)
        return "search/filter/reverse/pause/inspect preserves context and reports disappeared identity", {
            "probe_comm": probe_comm,
            "paused_snapshot": paused_text[:200],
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
                lambda s: re.search(r"Docker[^\n]*2 running", s.text()) is not None,
                timeout=8.0,
                desc="healthy Docker sample with 2 running containers",
            )
            healthy_text = session.screen.text()
            host = socket.gethostname()
            assert_header(session.screen, "Overview", host=host)
            ac.check(healthy_text.count(host) == 1, "healthy 160-column Overview should show host identity once")
            ac.check(env_marker not in healthy_text, "environment secret marker appeared on screen")

            # Stall Docker, then apply bounded synthetic CPU load.
            fx.set_docker_mode("stall")
            workers = max(1, min(2, os.cpu_count() or 1))
            burners = start_bounded_cpu_load(fx.root, burn_marker, workers, seconds=4.0)

            # Host metrics must continue updating while Docker becomes stale.
            stalled_ok = False
            host_advanced = False
            deadline = time.monotonic() + 10.0
            baseline_host = host_lines_fingerprint(session.screen)
            while time.monotonic() < deadline:
                session.pump(0.1)
                text = session.screen.text()
                docker_text = docker_source_text(session.screen)
                if re.search(r"\bstale\b", docker_text, re.I):
                    stalled_ok = True
                current_host = host_lines_fingerprint(session.screen)
                if current_host and current_host != baseline_host:
                    host_advanced = True
                if stalled_ok and host_advanced:
                    break
            ac.check(stalled_ok, f"Docker did not become visibly stale/unavailable during stall: {session.screen.text()!r}")
            ac.check(host_advanced, "host metrics did not continue updating while Docker stalled")
            stall_text = session.screen.text()
            assert_header(session.screen, "Overview", host=host)
            ac.check(host in stall_text or host.split(".")[0] in stall_text,
                     "host identity lost during Docker stall")
            ac.check(env_marker not in stall_text, "environment secret marker leaked during stall")

            # Resize 160 -> 40 columns while Docker is still stalled; input must remain responsive.
            session.resize(40, 24)
            session.wait_until(
                lambda s: overview_header(s, host) and "CPU" in s.text(),
                timeout=4.0,
                desc="40-column redraw during stall",
            )
            compact = session.screen.text()
            compact_head = header_line(session.screen)
            ac.check(host in compact_head or host.split(".")[0] in compact_head,
                     f"40-column phone Overview header missing host identity: {compact_head!r}")
            ac.check("frame" not in compact_head.lower() and "LIVE" not in compact_head,
                     f"40-column phone Overview header carries removed metadata: {compact_head!r}")
            ac.check(compact.count(host) == 1, "40-column fallback during stall must show host identity once")
            ac.check(any(token in compact for token in ("CPU", "Mem", "Disk", "Host")), "40-column fallback unusable during stall")
            compact_footer = footer_line(session.screen)
            ac.check("q" in compact_footer and "?" in compact_footer and
                     any(token in compact_footer for token in ("1-6", "views")),
                     f"40-column fallback lacks quit/help/navigation hints: {compact_footer!r}")
            send_and_wait(session, b"2", lambda s: header_has(s, "Processes"), timeout=3.0,
                          desc="responsive key during stall")
            send_and_wait(session, b"1", lambda s: overview_header(s, host)
                          and "CPU" in s.text(), timeout=3.0,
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
            "healthy_screen_excerpt": healthy_text[:200],
            "workers": workers,
            "stub_pids": stub_pids,
        }


def wait_for_docker_command(fx: ac.Fixture, command: str, session: ac.PtySession, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    expected_kind = {"ps": "inventory", "stats": "stats", "inspect": "inspect"}.get(command, command)
    while time.monotonic() < deadline:
        session.pump(0.05)
        if fx.native_docker:
            for item in fx.socket_requests():
                if item.get("kind") == expected_kind:
                    return
        else:
            for call in fx.docker_calls():
                argv = call.get("argv") or []
                if argv and argv[0] == command:
                    return
        if session.returncode is not None:
            break
    if fx.native_docker:
        raise AssertionError(
            f"timed out waiting for Docker socket {expected_kind!r} request; requests={fx.socket_requests()!r}"
        )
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
            if ctx.native_docker:
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline and fx.native_server.active_connections() > 0:
                    time.sleep(0.02)
                ac.check(fx.native_server.active_connections() == 0,
                         "stalled stats socket request was not cancelled on quit")
                ac.check(not fx.docker_calls(), "native hung-stats session invoked docker CLI trap")
            timings["quit"] = round(elapsed, 3)
        finally:
            session.close()

    # External termination while `docker ps` is hung (1.5s deadline).
    with ctx.fixture() as fx:
        fx.set_docker_mode("hang-ps")
        session = start_session(
            ctx, fx, cols=80, rows=24,
            env_extra=None if ctx.native_docker else {"DOCKER_HOST": "unix:///var/run/docker.sock"},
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
            if ctx.native_docker:
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline and fx.native_server.active_connections() > 0:
                    time.sleep(0.02)
                ac.check(fx.native_server.active_connections() == 0,
                         "stalled inventory socket request was not cancelled on SIGTERM")
                ac.check(not fx.docker_calls(), "native SIGTERM session invoked docker CLI trap")
            timings["sigterm"] = round(elapsed, 3)
        finally:
            session.close()

    # PTY disconnect (SSH hangup/broken output) while `docker ps` is hung.
    with ctx.fixture() as fx:
        fx.set_docker_mode("hang-ps")
        session = start_session(
            ctx, fx, cols=80, rows=24,
            env_extra=None if ctx.native_docker else {"DOCKER_HOST": "unix:///var/run/docker.sock"},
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
            if ctx.native_docker:
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline and fx.native_server.active_connections() > 0:
                    time.sleep(0.02)
                ac.check(fx.native_server.active_connections() == 0,
                         "stalled inventory socket request was not cancelled on PTY disconnect")
                ac.check(not fx.docker_calls(), "native disconnect session invoked docker CLI trap")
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
        f"bloodstat  [1 Overview]  {{state}}",
        f"Host {{host}}",
        "CPU 12.3%  Mem 50.0%  Disk / 40.0%  Docker fresh",
        f"{{COLS}}x{{ROWS}} 1-6 views w 5m ? help p pause q quit",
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




# ---------------------------------------------------------------------------
# Native Docker socket acceptance: N3 PTY parity and N4 recovery drill
# ---------------------------------------------------------------------------


def _age_seconds(screen_text: str, field: str) -> float:
    match = re.search(rf"{field}:\s+age\s+([0-9]+(?:\.[0-9]+)?)(ms|s)", screen_text)
    ac.check(match is not None, f"missing {field} age evidence in screen: {screen_text!r}")
    value = float(match.group(1))
    return value / 1000.0 if match.group(2) == "ms" else value


def check_native_n3_pty_parity(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    with ctx.fixture() as fx:
        fx.set_docker_data(ps=ndf.N3_PS, stats=ndf.N3_STATS, inspect=ndf.N3_INSPECT)
        with start_session(ctx, fx, cols=120, rows=34) as session:
            wait_useful(session)
            send_and_wait(session, b"3", lambda s: header_has(s, "Docker"), desc="native N3 Docker view")
            session.wait_until(
                lambda s: "prod-alpha-0001" in s.text() and "prod-alpha-0002" in s.text()
                and re.search(r"(?:2 running|running 2)", s.text()) is not None,
                timeout=8.0,
                desc="native N3 Docker inventory rows",
            )
            send_and_wait(session, b"j", lambda s: selected_container_name(s) == "prod-alpha-0001",
                          desc="native N3 select first container")
            send_and_wait(
                session, b"\r",
                lambda s: "Container prod-alpha-0001" in s.text() and "State:" in s.text(),
                timeout=3.0, desc="native N3 container inspect",
            )
            session.wait_until(
                lambda s: (
                    "ID:" in s.text()
                    and "Inspect: age" in s.text()
                    and "Stats: age" in s.text()
                    and "CPU: 1.5%" in s.text()
                    and "Restarts: 2" in s.text()
                ),
                timeout=24.0,
                desc="native N3 inspect values and ages",
            )
            detail = session.screen.text()
            expected = ndf.N3_EXPECTED["prod-alpha-0001"]
            ac.check("Container prod-alpha-0001" in detail, f"N3 PTY missing container heading: {detail!r}")
            ac.check(f"ID: {ndf.full_id(expected['raw_id'])}" in detail,
                     f"N3 PTY inspect missing full ID: {detail!r}")
            ac.check("State: running  Health: healthy" in detail,
                     f"N3 PTY inspect state/health mismatch: {detail!r}")
            ac.check(f"Status: {expected['status']}" in detail,
                     f"N3 PTY inspect status mismatch: {detail!r}")
            ac.check("Restarts: 2" in detail, f"N3 PTY restarts mismatch: {detail!r}")
            ac.check("CPU: 1.5%" in detail, f"N3 PTY CPU mismatch: {detail!r}")
            ac.check("Memory usage: 12.5MiB  limit: 100.0MiB" in detail,
                     f"N3 PTY memory mismatch: {detail!r}")
            inventory_age = _age_seconds(detail, "Inventory")
            stats_age = _age_seconds(detail, "Stats")
            inspect_age = _age_seconds(detail, "Inspect")
            ac.check(stats_age > inventory_age > inspect_age,
                     f"N3 PTY observed ages not ordered stats>inventory>inspect: "
                     f"{stats_age} {inventory_age} {inspect_age}")
            ac.check(inventory_age <= 30.0 and stats_age <= 30.0 and inspect_age <= 30.0,
                     f"N3 PTY ages exceed bounded window: {detail!r}")
            send_and_wait(session, b"\x1b",
                          lambda s: header_has(s, "Docker") and "Container prod-alpha-0001" not in s.text(),
                          timeout=3.0, desc="native N3 Esc back")
            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"native N3 PTY quit exit {code}")
            assert_restored_and_reaped(session)
        reqs = fx.socket_requests()
        targets = [item["target"] for item in reqs]
        ac.check(sum(1 for item in reqs if item["kind"] == "version") == 1,
                 f"N3 PTY negotiated more than once: {targets}")
        ac.check(all(item["method"] == "GET" and item["kind"] != "unknown" for item in reqs),
                 f"N3 PTY unexpected requests: {reqs}")
        stopped_id = ndf.full_id(ndf.N3_EXPECTED["prod-alpha-0003"]["raw_id"])
        ac.check(not any(f"/containers/{stopped_id}/stats" in target for target in targets),
                 f"N3 PTY requested stats for stopped container: {targets}")
        ac.check(f"/v1.56/containers/{ndf.full_id(expected['raw_id'])}/json" in targets,
                 f"N3 PTY inspect target missing: {targets}")
        ac.check(not fx.docker_calls(), "native N3 PTY invoked docker CLI trap")
        ac.assert_no_markers(detail, [ndf.SOCKET_LABEL_MARKER, ndf.SOCKET_PAYLOAD_MARKER,
                                      ndf.SOCKET_ENV_MARKER, ndf.SOCKET_ARG_MARKER], "N3 PTY detail")
        return (
            "N3 PTY inspect agrees with deterministic JSON/plain fixture on identity, fields and ages",
            {
                "id": ndf.full_id(expected["raw_id"]),
                "ages": {"inventory": inventory_age, "stats": stats_age, "inspect": inspect_age},
                "requests": len(reqs),
            },
        )


def check_native_n4_recovery_drill(ctx: PtyContext) -> tuple[str, dict[str, Any]]:
    env_marker = ac.make_secret_marker("N4ENV")
    burn_marker = ac.make_secret_marker("N4BURN")
    burners: list[subprocess.Popen] = []
    timeline: dict[str, Any] = {}
    with ctx.fixture(df_used_kb=50000, df_avail_kb=50000) as fx:
        session = start_session(
            ctx, fx, cols=160, rows=40,
            env_extra={"BLOODSTAT_ACCEPTANCE_RECOVERY_SECRET": env_marker},
        )
        try:
            wait_useful(session)
            session.wait_until(
                lambda s: re.search(r"Docker[^\n]*2 running", s.text()) is not None
                and "collecting" not in s.text(),
                timeout=8.0,
                desc="healthy native Docker sample with 2 running containers",
            )
            host = socket.gethostname()
            assert_header(session.screen, "Overview", host=host)
            healthy_text = session.screen.text()
            ac.check(healthy_text.count(host) == 1, "healthy 160-column Overview repeated host identity")
            ac.check(env_marker not in healthy_text, "environment marker leaked before recovery drill")
            timeline["healthy_at_s"] = round(time.monotonic(), 3)

            # Stall the healthy source and apply bounded CPU pressure.
            fx.set_docker_mode("stall")
            workers = max(1, min(2, os.cpu_count() or 1))
            burners = start_bounded_cpu_load(fx.root, burn_marker, workers, seconds=10.0)
            baseline_host = host_lines_fingerprint(session.screen)
            stalled_ok = False
            host_advanced = False
            stale_deadline = time.monotonic() + 12.0
            while time.monotonic() < stale_deadline:
                session.pump(0.1)
                text = session.screen.text()
                docker_text = docker_source_text(session.screen)
                if re.search(r"\bstale\s+(?:age\s+)?[0-9]+(?:\.[0-9]+)?(?:ms|s)\b", docker_text, re.I):
                    stalled_ok = True
                current_host = host_lines_fingerprint(session.screen)
                if current_host and current_host != baseline_host:
                    host_advanced = True
                if stalled_ok and host_advanced:
                    break
            ac.check(stalled_ok, f"Docker did not expose stale age during stall: {session.screen.text()!r}")
            ac.check(host_advanced, "host metrics did not advance while Docker was stalled")
            assert_header(session.screen, "Overview", host=host)
            ac.check(env_marker not in session.screen.text(), "environment marker leaked during stale window")
            timeline["stale_at_s"] = round(time.monotonic(), 3)

            # Resize 160 -> 40 while stalled; input and host updates stay responsive.
            session.resize(40, 24)
            session.wait_until(
                lambda s: overview_header(s, host) and "CPU" in s.text(),
                timeout=4.0,
                desc="40-column redraw during native stall",
            )
            compact = session.screen.text()
            compact_head = header_line(session.screen)
            ac.check(host in compact_head or host.split(".")[0] in compact_head,
                     f"40-column header lost host identity: {compact_head!r}")
            ac.check(any(token in compact for token in ("CPU", "Mem", "Disk", "Host")),
                     "40-column fallback unusable during stall")
            ac.check(env_marker not in compact, "environment marker leaked in compact layout")
            send_and_wait(session, b"2", lambda s: header_has(s, "Processes"), timeout=3.0,
                          desc="responsive Processes key during stall")
            send_and_wait(session, b"1", lambda s: overview_header(s, host) and "CPU" in s.text(),
                          timeout=3.0, desc="return Overview during stall")
            timeline["resized_at_s"] = round(time.monotonic(), 3)

            # Restore the daemon and require real recovery with one collector and no duplicates.
            fx.set_docker_mode("ok")
            recovery_start = time.monotonic()
            recovered = False
            recovery_text = ""
            recovery_deadline = recovery_start + 45.0
            while time.monotonic() < recovery_deadline:
                session.pump(0.1)
                text = session.screen.text()
                docker_blob = docker_source_text(session.screen)
                stale = re.search(r"\bstale\b", docker_blob, re.I) is not None
                unavailable = "unavailable" in docker_blob.lower() or "collecting" in docker_blob.lower()
                if re.search(r"2 run(?:ning)?", docker_blob, re.I) and not stale and not unavailable:
                    recovered = True
                    recovery_text = text
                    break
            targets = fx.native_server.targets()
            ac.check(
                recovered,
                "Docker did not recover from stall within 45s with one collector; "
                f"elapsed={time.monotonic() - recovery_start:.1f}s targets={targets} "
                f"screen={session.screen.text()!r}",
            )
            timeline["recovered_after_s"] = round(time.monotonic() - recovery_start, 2)
            ac.check(env_marker not in recovery_text, "environment marker leaked after recovery")

            # Inspect Docker view at 40 columns: fresh status, exact 2 rows, no duplicate evidence.
            send_and_wait(session, b"3", lambda s: header_has(s, "Docker"), timeout=3.0,
                          desc="Docker view after recovery")
            session.wait_until(
                lambda s: "ok age" in s.text() and "Containers (2/2)" in s.text()
                and "prod-alpha-0001" in s.text() and "prod-alpha-0002" in s.text(),
                timeout=5.0, desc="recovered Docker view with fresh age and 2 unique containers",
            )
            recovered_docker = session.screen.text()
            ac.check("stale" not in recovered_docker.lower() and "unavailable" not in recovered_docker.lower(),
                     f"stale/unavailable status remained after recovery: {recovered_docker!r}")
            ac.check(recovered_docker.count("prod-alpha-0001") == 1 and recovered_docker.count("prod-alpha-0002") == 1,
                     f"duplicate container rows after recovery: {recovered_docker!r}")
            send_and_wait(session, b"1", lambda s: overview_header(s, host) and "CPU" in s.text(),
                          timeout=3.0, desc="Overview after recovery")

            session.write(b"q")
            code = session.wait_exit(timeout=3.0)
            ac.check(code == 0, f"native recovery quit exit {code}")
            ac.check(env_marker not in session.screen.text(), "environment marker leaked at quit")
            assert_restored_and_reaped(session)
            raw = session.raw_output().decode("utf-8", "replace")
            ac.check(env_marker not in raw, "environment marker leaked in raw PTY output")
            ac.check(burn_marker not in raw, "burner marker leaked into PTY output")

            reqs = fx.socket_requests()
            targets = [item["target"] for item in reqs]
            ac.check(not fx.docker_calls(), "native recovery drill invoked docker CLI trap")
            ac.check(sum(1 for item in reqs if item["kind"] == "version") == 1,
                     f"recovery renegotiated or spawned a duplicate collector: {reqs!r}")
            ac.check(fx.native_server.max_active_connections() <= 1,
                     f"recovery overlapped {fx.native_server.max_active_connections()} socket requests")
            ac.check(all(item["method"] == "GET" and item["kind"] != "unknown" for item in reqs),
                     f"unexpected Docker request during recovery: {reqs!r}")
            inventory_events = [item for item in reqs if item["kind"] == "inventory"]
            ac.check(len(inventory_events) >= 2,
                     f"expected advancing inventory requests across healthy/stall/recovery: {targets}")
            ac.check(inventory_events[-1]["monotonic"] > inventory_events[0]["monotonic"],
                     "inventory timestamps did not advance")
            successful_after_ok = [
                item for item in reqs
                if item["mode"] == "ok" and item["status"] == 200 and not item["stalled"]
            ]
            ac.check(successful_after_ok, f"no successful recovery request recorded: {reqs!r}")
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline and fx.native_server.active_connections() > 0:
                time.sleep(0.02)
            ac.check(fx.native_server.active_connections() == 0,
                     "stalled/recovery socket connection survived quit")
            ac.assert_no_markers(
                raw,
                [ndf.SOCKET_LABEL_MARKER, ndf.SOCKET_PAYLOAD_MARKER,
                 ndf.SOCKET_ENV_MARKER, ndf.SOCKET_ARG_MARKER, ndf.SOCKET_DENIED_BODY_MARKER],
                "N4 recovery PTY output",
            )
            timeline["requests"] = len(reqs)
            timeline["workers"] = workers
            return (
                "Native PTY healthy -> stall under bounded CPU -> 160->40 resize -> recovery "
                "keeps host fresh, one collector, two unique rows and clean shutdown",
                timeline,
            )
        finally:
            for burner in burners:
                cleanup_extra_process(burner)


NATIVE_CHECKS = [
    ("N3.pty-parity", "native N3 PTY inspect values/ages match deterministic fixture", check_native_n3_pty_parity),
    ("N4.recovery-drill", "native PTY stall/pressure 160->40 resize/recover/no duplicates/shutdown", check_native_n4_recovery_drill),
]


CHECKS = [
    ("C1.tty", "TTY mode selection and plain fallbacks", check_tty_fallback),
    ("P1.pressure-parity", "80x24 pressure warning, contributor inspection, return and JSON parity", check_pressure_parity),
    ("U1.hostile", "hostile strings, duplicate container prefixes and NO_COLOR", check_hostile_no_color),
    ("U2.resize", "resize sequence 120x40→80x24→40x16→32x12→80x24 and restore", check_resize),
    ("U3.six-views", "six views and full-screen inspection", check_six_views),
    ("U3.phone-views", "48x26 all six phone views bound rows with identity, help, pause and return", check_phone_views),
    ("U3.phone-paging", "48x26 long list paging uses compact capacity without skipped entries", check_phone_paging),
    ("U3.phone-breakpoints", "48x26 breakpoint sequence keeps selected identity and restores phone layout", check_phone_breakpoints),
    ("U3.phone-palettes", "48x26 all views keep semantics across color/ANSI256/ASCII/NO_COLOR", check_phone_palettes),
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
    parser.add_argument(
        "--native-docker", "--native-socket", dest="native_docker", action="store_true",
        help="drive the native socket collector against a recording synthetic Unix socket fixture",
    )
    args = parser.parse_args(argv)

    if args.self_check:
        return run_self_check()

    candidate = ac.resolve_candidate(args.candidate)
    suite = ac.CheckSuite("acceptance_pty v0.1.0-22", candidate)
    print(f"candidate: {candidate} ({candidate.stat().st_size} bytes, transport={'native-socket' if args.native_docker else 'legacy-cli'})")
    with tempfile.TemporaryDirectory(prefix="bloodstat-accept-pty-") as tmp:
        ctx = PtyContext(candidate=candidate, repo=ac.REPO, tmp_root=Path(tmp), native_docker=args.native_docker)
        selected = CHECKS + (NATIVE_CHECKS if ctx.native_docker else [])
        for check_id, name, func in selected:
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
