#!/usr/bin/env python3
"""Real-PTY lifecycle checks for terminal.blood on Linux.

Builds a temporary test package from terminal.blood and tests/pty_driver.blood,
then compares `stty -g` before and after each exit path, checks screen/cursor
sequences, exercises resize while idle, and verifies PTY disconnect shutdown.
"""

from __future__ import annotations

import fcntl
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DRIVER_ENTRY = """
namespace main

pub fn main() -> u8 needs { std.sys.Env, std.sys.Stdio, std.sys.Tty, std.sys.Signals, std.sys.Poll, std.sys.Clock } {
    pty_driver()
}
"""
PACKAGE_MANIFEST = """Package {
    name: "pty_probe"
    entry: "main.main"
    toolchain: "0.0.26"
}
"""
ENTER_SEQUENCE = b"\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H"
LEAVE_SEQUENCE = b"\x1b[0m\x1b[?25h\x1b[?1049l"


def set_winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def stty_g(fd: int) -> str:
    result = subprocess.run(
        ["stty", "-g"],
        stdin=fd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"stty -g failed: {result.stderr.strip()}")
    return result.stdout.strip()


def child_controlling_tty() -> None:
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def build_driver(build_root: Path) -> Path:
    shutil.copy2(REPO / "terminal.blood", build_root / "terminal.blood")
    shutil.copy2(REPO / "tests" / "pty_driver.blood", build_root / "pty_driver.blood")
    (build_root / "main.blood").write_text(DRIVER_ENTRY, encoding="utf-8")
    (build_root / "package.blood").write_text(PACKAGE_MANIFEST, encoding="utf-8")
    output = build_root / "driver"
    result = subprocess.run(
        ["blood", "build", "-o", str(output)],
        cwd=build_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not output.is_file():
        raise RuntimeError(
            "blood build failed for PTY driver:\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return output


class PtySession:
    def __init__(
        self,
        argv: list[str],
        *,
        cols: int = 80,
        rows: int = 24,
        term: str = "xterm-256color",
    ) -> None:
        self.master, self.slave = pty.openpty()
        self.master_open = True
        self.slave_open = True
        self.buffer = bytearray()
        set_winsize(self.master, cols, rows)
        self.before_stty = stty_g(self.slave)
        env = os.environ.copy()
        env["TERM"] = term
        try:
            self.proc = subprocess.Popen(
                argv,
                stdin=self.slave,
                stdout=self.slave,
                stderr=self.slave,
                env=env,
                close_fds=True,
                preexec_fn=child_controlling_tty,
            )
        except Exception:
            self.close()
            raise

    def __enter__(self) -> "PtySession":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def output(self) -> bytes:
        return bytes(self.buffer)

    def read_available(self, timeout: float) -> bool:
        if not self.master_open:
            return False
        ready, _, _ = select.select([self.master], [], [], timeout)
        if not ready:
            return False
        try:
            data = os.read(self.master, 4096)
        except OSError:
            return False
        if not data:
            return False
        self.buffer.extend(data)
        return True

    def read_until(self, marker: bytes, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while marker not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"timed out waiting for {marker!r}; output={self.output()!r}"
                )
            if not self.read_available(min(remaining, 0.2)):
                time.sleep(0.01)
        if self.proc.poll() is not None:
            self.drain()

    def drain(self, quiet: float = 0.05, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + timeout
        while self.master_open and time.monotonic() < deadline:
            if not self.read_available(quiet):
                break

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def wait_exit(self, timeout: float = 3.0) -> int:
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise AssertionError(
                f"process did not exit in {timeout}s; output={self.output()!r}"
            ) from exc
        finally:
            self.drain()

    def resize(self, cols: int, rows: int) -> None:
        set_winsize(self.master, cols, rows)

    def assert_restored(self) -> None:
        after = stty_g(self.slave)
        if after != self.before_stty:
            raise AssertionError(
                f"stty -g changed across session:\nbefore={self.before_stty}\n"
                f"after={after}"
            )
        attrs = termios.tcgetattr(self.slave)
        if not attrs[3] & termios.ECHO:
            raise AssertionError("ECHO is not restored")
        if not attrs[3] & termios.ICANON:
            raise AssertionError("ICANON is not restored")
        if not attrs[3] & termios.ISIG:
            raise AssertionError("ISIG is not restored")
        self.drain()
        probe = b"echo-probe\n"
        os.write(self.master, probe)
        deadline = time.monotonic() + 1.0
        echoed = b""
        while b"echo-probe" not in echoed and time.monotonic() < deadline:
            ready, _, _ = select.select([self.master], [], [], 0.1)
            if not ready:
                continue
            try:
                chunk = os.read(self.master, 4096)
            except OSError:
                break
            if not chunk:
                break
            echoed += chunk
            self.buffer.extend(chunk)
        if b"echo-probe" not in echoed:
            raise AssertionError(f"terminal echo did not recover; read={echoed!r}")

    def assert_screen_restored(self, output: bytes) -> None:
        if ENTER_SEQUENCE not in output:
            raise AssertionError(f"missing enter screen sequence in {output!r}")
        if LEAVE_SEQUENCE not in output:
            raise AssertionError(f"missing leave screen sequence in {output!r}")
        if output.rfind(LEAVE_SEQUENCE) < output.rfind(ENTER_SEQUENCE):
            raise AssertionError("leave screen sequence precedes enter")
        if output.rfind(b"\x1b[?25l") > output.rfind(b"\x1b[?25h"):
            raise AssertionError("cursor remains hidden after leave sequence")

    def assert_no_survivors(self) -> None:
        pid = self.proc.pid
        if self.proc.poll() is None:
            raise AssertionError("child process is still running")
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError(f"process {pid} still exists after exit")
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError(f"process group {pid} still has survivors")

    def close(self) -> None:
        proc = getattr(self, "proc", None)
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        if self.master_open:
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master_open = False
        if self.slave_open:
            try:
                os.close(self.slave)
            except OSError:
                pass
            self.slave_open = False


def expect_exit(session: PtySession, timeout: float = 3.0) -> int:
    deadline = time.monotonic() + timeout
    while session.proc.poll() is None and time.monotonic() < deadline:
        session.read_available(0.05)
    code = session.wait_exit(timeout=1.0)
    session.drain()
    return code


def test_quit_restores_terminal(driver: Path) -> None:
    with PtySession([str(driver)]) as session:
        session.read_until(b"READY 80x24")
        session.send(b"q")
        session.read_until(b"BYE char:q")
        code = session.wait_exit()
        if code != 0:
            raise AssertionError(f"quit exit code {code}, expected 0")
        session.assert_screen_restored(session.output())
        session.assert_restored()
        session.assert_no_survivors()


def test_ctrl_c_key_restores_terminal(driver: Path) -> None:
    with PtySession([str(driver)]) as session:
        session.read_until(b"READY 80x24")
        session.send(b"\x03")
        session.read_until(b"BYE ctrl-c")
        code = session.wait_exit()
        if code != 130:
            raise AssertionError(f"Ctrl-C key exit code {code}, expected 130")
        if b"SIGNAL SIGINT" in session.output():
            raise AssertionError("raw Ctrl-C was not delivered as a key")
        session.assert_screen_restored(session.output())
        session.assert_restored()
        session.assert_no_survivors()


def test_catchable_signals_restore_terminal(driver: Path) -> None:
    cases = [
        (signal.SIGINT, b"SIGNAL SIGINT", 130),
        (signal.SIGTERM, b"SIGNAL SIGTERM", 143),
        (signal.SIGHUP, b"SIGNAL SIGHUP", 129),
        (signal.SIGQUIT, b"SIGNAL SIGQUIT", 131),
        (signal.SIGUSR1, b"SIGNAL SIGUSR1", 138),
        (signal.SIGUSR2, b"SIGNAL SIGUSR2", 140),
    ]
    for sig, marker, expected in cases:
        with PtySession([str(driver)]) as session:
            session.read_until(b"READY 80x24")
            os.kill(session.proc.pid, sig)
            session.read_until(marker)
            code = session.wait_exit()
            if code != expected:
                raise AssertionError(
                    f"{sig.name} exit code {code}, expected {expected}"
                )
            session.assert_screen_restored(session.output())
            session.assert_restored()
            session.assert_no_survivors()


def test_partial_initialization_rollback(driver: Path) -> None:
    cases = [
        ("1", b"INITERR output", False),
        ("2", b"INITERR signal", True),
        ("3", b"INITERR poll", True),
    ]
    for stage, marker, screen_touched in cases:
        with PtySession([str(driver), "partial", stage]) as session:
            code = expect_exit(session)
            output = session.output()
            if code != 7:
                raise AssertionError(
                    f"partial stage {stage} exit code {code}, expected 7; "
                    f"output={output!r}"
                )
            if marker not in output:
                raise AssertionError(
                    f"partial stage {stage} missing {marker!r}; output={output!r}"
                )
            if b"UNEXPECTED_OK" in output:
                raise AssertionError(f"partial stage {stage} unexpectedly succeeded")
            if screen_touched:
                session.assert_screen_restored(output)
            else:
                if ENTER_SEQUENCE in output or LEAVE_SEQUENCE in output:
                    raise AssertionError(
                        f"partial stage {stage} touched the screen: {output!r}"
                    )
            session.assert_restored()
            session.assert_no_survivors()


def test_unsupported_term_leaves_terminal_untouched(driver: Path) -> None:
    with PtySession([str(driver), "fail-init"], term="dumb") as session:
        code = expect_exit(session)
        output = session.output()
        if code != 3:
            raise AssertionError(
                f"TERM=dumb exit code {code}, expected 3; output={output!r}"
            )
        if b"INITERR unsupported-term" not in output:
            raise AssertionError(f"missing unsupported-term diagnostic: {output!r}")
        if b"\x1b[" in output:
            raise AssertionError(f"TERM=dumb emitted escapes: {output!r}")
        session.assert_restored()
        session.assert_no_survivors()


def test_resize_while_waiting_for_input(driver: Path) -> None:
    with PtySession([str(driver)], cols=80, rows=24) as session:
        session.read_until(b"READY 80x24")
        session.resize(120, 40)
        session.read_until(b"RESIZE 120x40", timeout=3.0)
        session.resize(40, 16)
        session.read_until(b"RESIZE 40x16", timeout=3.0)
        session.resize(80, 24)
        session.read_until(b"RESIZE 80x24", timeout=3.0)
        session.send(b"q")
        session.read_until(b"BYE char:q")
        code = session.wait_exit()
        if code != 0:
            raise AssertionError(f"resize quit exit code {code}, expected 0")
        session.assert_screen_restored(session.output())
        session.assert_restored()
        session.assert_no_survivors()


def test_disconnect_ends_session(driver: Path) -> None:
    session = PtySession([str(driver)])
    try:
        session.read_until(b"READY 80x24")
        pid = session.proc.pid
        os.close(session.master)
        session.master_open = False
        try:
            code = session.proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired as exc:
            raise AssertionError("session survived PTY disconnect") from exc
        if code != 129:
            raise AssertionError(f"disconnect exit code {code}, expected 129")
        session.assert_no_survivors()
    finally:
        session.close()


TESTS = [
    ("quit restores terminal", test_quit_restores_terminal),
    ("Ctrl-C key restores terminal", test_ctrl_c_key_restores_terminal),
    ("catchable signals restore terminal", test_catchable_signals_restore_terminal),
    ("partial init rollback restores terminal", test_partial_initialization_rollback),
    ("TERM=dumb leaves terminal untouched", test_unsupported_term_leaves_terminal_untouched),
    ("resize while waiting", test_resize_while_waiting_for_input),
    ("PTY disconnect ends session", test_disconnect_ends_session),
]


def main() -> int:
    target = REPO / "target"
    target.mkdir(exist_ok=True)
    failures = 0
    with tempfile.TemporaryDirectory(prefix="pty-terminal-", dir=target) as tmp:
        build_root = Path(tmp)
        try:
            driver = build_driver(build_root)
        except Exception as exc:
            print(f"FAIL build driver: {exc}")
            return 2
        for name, test in TESTS:
            try:
                test(driver)
            except Exception as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
            else:
                print(f"PASS {name}")
    if failures:
        print(f"failed: {failures}/{len(TESTS)} PTY scenarios")
        return 1
    print(f"ok: {len(TESTS)} PTY terminal scenarios passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
