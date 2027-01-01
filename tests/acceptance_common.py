#!/usr/bin/env python3
"""Shared stdlib-only helpers for the bloodstat v0.1.0 acceptance and measurement harnesses.

The harness is intentionally independent of the Blood toolchain and of the
implementation modules. It drives the candidate executable through its public
CLI/JSON/PTY surfaces, validates records against docs/schema-v1.json with a
small dependency-free JSON Schema subset validator, and supplies temporary
PATH stubs for df and docker so host state can be made deterministic.
"""

from __future__ import annotations

import codecs
import dataclasses
import fcntl
import hashlib
import json
import math
import os
import pty
import re
import secrets
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import traceback
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

REPO = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO / "docs" / "schema-v1.json"
JSON_DOC_PATH = REPO / "docs" / "json.md"

DEFAULT_TIMEOUT_S = 5.0
ALT_SCREEN_ENTER = b"\x1b[?1049h"
ALT_SCREEN_LEAVE = b"\x1b[?1049l"


# ---------------------------------------------------------------------------
# Small test/reporting primitives
# ---------------------------------------------------------------------------


class SkipCheck(Exception):
    """Raised when an evidence prerequisite is unavailable on this host."""


@dataclasses.dataclass
class CheckResult:
    check_id: str
    name: str
    status: str
    detail: str
    duration_ms: float
    evidence: dict[str, Any] = dataclasses.field(default_factory=dict)


class CheckSuite:
    """Ordered PASS/FAIL/SKIP log with optional machine-readable evidence."""

    def __init__(self, title: str, candidate: Optional[Path] = None) -> None:
        self.title = title
        self.candidate = candidate
        self.results: list[CheckResult] = []
        self.started_at = time.time()

    def run(self, check_id: str, name: str, func: Callable[[], Any]) -> CheckResult:
        start = time.perf_counter()
        evidence: dict[str, Any] = {}
        try:
            value = func()
            status = "PASS"
            detail = ""
            if isinstance(value, tuple) and len(value) == 2:
                detail, extra = value
                if isinstance(extra, dict):
                    evidence.update(extra)
            elif isinstance(value, str):
                detail = value
            elif isinstance(value, dict):
                evidence.update(value)
        except SkipCheck as exc:
            status = "SKIP"
            detail = str(exc)
        except AssertionError as exc:
            status = "FAIL"
            detail = str(exc) or "assertion failed"
        except Exception as exc:  # noqa: BLE001 - report harness/candidate failures cleanly
            status = "FAIL"
            detail = f"{type(exc).__name__}: {exc}"
            evidence["traceback"] = traceback.format_exc(limit=8)
        duration_ms = (time.perf_counter() - start) * 1000.0
        result = CheckResult(check_id, name, status, detail, duration_ms, evidence)
        self.results.append(result)
        marker = {"PASS": "PASS", "FAIL": "FAIL", "SKIP": "SKIP"}[status]
        suffix = f": {detail}" if detail else ""
        print(f"{marker} [{check_id}] {name} ({duration_ms:.1f} ms){suffix}", flush=True)
        return result

    def report(self, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        counts = {"PASS": 0, "FAIL": 0, "SKIP": 0}
        for result in self.results:
            counts[result.status] = counts.get(result.status, 0) + 1
        report: dict[str, Any] = {
            "harness": "bloodstat-acceptance",
            "schema_version": 1,
            "title": self.title,
            "candidate": str(self.candidate) if self.candidate else None,
            "candidate_info": candidate_info(self.candidate) if self.candidate else None,
            "started_at_unix": self.started_at,
            "finished_at_unix": time.time(),
            "counts": counts,
            "overall": "pass" if counts["FAIL"] == 0 and counts["SKIP"] == 0 else "incomplete",
            "results": [dataclasses.asdict(r) for r in self.results],
            "release_claim": False,
        }
        if extra:
            report.update(extra)
        return report

    def exit_code(self) -> int:
        return 0 if all(r.status == "PASS" for r in self.results) else 1


def write_report(path: Optional[str], report: dict[str, Any]) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def candidate_info(candidate: Optional[Path]) -> dict[str, Any]:
    if candidate is None or not candidate.exists():
        return {}
    digest = hashlib.sha256()
    with candidate.open("rb") as handle:
        for chunk in iter(lambda: handle.read(131072), b""):
            digest.update(chunk)
    stat = candidate.stat()
    return {
        "path": str(candidate),
        "bytes": stat.st_size,
        "mode": oct(stat.st_mode & 0o777),
        "sha256": digest.hexdigest(),
        "mtime_unix": stat.st_mtime,
    }


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def resolve_candidate(value: Optional[str]) -> Path:
    raw = value or os.environ.get("BLOODSTAT_CANDIDATE")
    path = Path(raw) if raw else REPO / "bloodstat"
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.is_file():
        raise SystemExit(f"candidate executable not found: {path}")
    if not os.access(path, os.X_OK):
        raise SystemExit(f"candidate is not executable: {path}")
    return path


# ---------------------------------------------------------------------------
# Strict JSON and dependency-free JSON Schema subset validation
# ---------------------------------------------------------------------------


class SchemaValidationError(ValueError):
    pass


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


def parse_json_strict(text: str | bytes) -> Any:
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    return json.loads(text, parse_constant=_reject_json_constant)


def load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if expected == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, float) and math.isfinite(value) and value.is_integer()
    return False


def _resolve_ref(ref: str, root: dict[str, Any]) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise SchemaValidationError(f"unsupported schema ref: {ref}")
    node: Any = root
    for raw in ref[2:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or part not in node:
            raise SchemaValidationError(f"missing schema ref target: {ref}")
        node = node[part]
    if not isinstance(node, dict):
        raise SchemaValidationError(f"schema ref is not an object: {ref}")
    return node


def _validate_node(instance: Any, schema: dict[str, Any], root: dict[str, Any], path: str, errors: list[str]) -> None:
    if "$ref" in schema:
        _validate_node(instance, _resolve_ref(schema["$ref"], root), root, path, errors)
        return

    if "allOf" in schema:
        for sub in schema["allOf"]:
            _validate_node(instance, sub, root, path, errors)

    if "anyOf" in schema:
        branch_errors: list[list[str]] = []
        for sub in schema["anyOf"]:
            local: list[str] = []
            _validate_node(instance, sub, root, path, local)
            branch_errors.append(local)
            if not local:
                break
        if all(branch_errors):
            errors.append(f"{path}: value does not satisfy anyOf")

    if "not" in schema:
        local_not: list[str] = []
        _validate_node(instance, schema["not"], root, path, local_not)
        if not local_not:
            errors.append(f"{path}: value matches forbidden 'not' subschema")

    if "if" in schema:
        local: list[str] = []
        _validate_node(instance, schema["if"], root, path, local)
        if not local:
            if "then" in schema:
                _validate_node(instance, schema["then"], root, path, errors)
        elif "else" in schema:
            _validate_node(instance, schema["else"], root, path, errors)

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")

    if "enum" in schema:
        matched = False
        for candidate in schema["enum"]:
            if type(candidate) is type(instance) and candidate == instance:
                matched = True
                break
            if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                if isinstance(instance, (int, float)) and not isinstance(instance, bool) and candidate == instance:
                    matched = True
                    break
        if not matched:
            errors.append(f"{path}: value {instance!r} not in enum")

    if "type" in schema:
        expected = schema["type"]
        expected_list = [expected] if isinstance(expected, str) else list(expected)
        if not any(_type_ok(instance, t) for t in expected_list):
            errors.append(f"{path}: expected type {expected_list}, got {type(instance).__name__}")
            return

    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing required property {key!r}")
        for key, sub in schema.get("properties", {}).items():
            if key in instance:
                _validate_node(instance[key], sub, root, f"{path}.{key}", errors)
        if "minProperties" in schema and len(instance) < schema["minProperties"]:
            errors.append(f"{path}: object has fewer than {schema['minProperties']} properties")

    if isinstance(instance, list):
        if "items" in schema:
            for index, item in enumerate(instance):
                _validate_node(item, schema["items"], root, f"{path}[{index}]", errors)

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: string shorter than {schema['minLength']}")
        if "pattern" in schema and re.search(schema["pattern"], instance) is None:
            errors.append(f"{path}: string does not match pattern {schema['pattern']!r}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: value {instance} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: value {instance} > maximum {schema['maximum']}")


def validate_schema(instance: Any, schema: Optional[dict[str, Any]] = None) -> list[str]:
    root = schema if schema is not None else load_schema()
    errors: list[str] = []
    _validate_node(instance, root, root, "$", errors)
    return errors


def validate_schema_or_raise(instance: Any, schema: Optional[dict[str, Any]] = None) -> None:
    errors = validate_schema(instance, schema)
    if errors:
        raise SchemaValidationError("; ".join(errors[:12]))


def extract_json_examples(markdown_path: Path = JSON_DOC_PATH) -> list[dict[str, Any]]:
    text = markdown_path.read_text(encoding="utf-8")
    blocks = re.findall(r"```json\s*\n(.*?)\n```", text, flags=re.S)
    return [parse_json_strict(block) for block in blocks]


# ---------------------------------------------------------------------------
# Byte/output hygiene
# ---------------------------------------------------------------------------


def has_ansi(data: bytes) -> bool:
    return b"\x1b" in data


def assert_no_ansi(data: bytes, label: str = "output") -> None:
    if b"\x1b" in data:
        sample = data[max(0, data.find(b"\x1b") - 20): data.find(b"\x1b") + 40]
        raise AssertionError(f"{label} contains ESC/ANSI bytes near {sample!r}")


def assert_machine_clean(data: bytes, label: str = "output") -> None:
    assert_no_ansi(data, label)
    for byte in data:
        if byte in (9, 10, 13):
            continue
        if byte < 0x20 or byte == 0x7F:
            raise AssertionError(f"{label} contains control byte 0x{byte:02x}")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AssertionError(f"{label} is not valid UTF-8: {exc}") from exc


def make_secret_marker(prefix: str = "BSAC") -> str:
    return f"{prefix}_{secrets.token_hex(8).upper()}_SECRET"


def assert_no_markers(data: bytes | str, markers: Iterable[str], label: str = "output") -> None:
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    for marker in markers:
        if marker and marker in text:
            raise AssertionError(f"{label} leaked synthetic secret marker {marker!r}")


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class ProcResult:
    argv: list[str]
    returncode: Optional[int]
    stdout: bytes
    stderr: bytes
    elapsed_ms: float
    timed_out: bool
    spawn_error: Optional[str] = None


def run_proc(
    argv: Sequence[str],
    *,
    env: Optional[dict[str, str]] = None,
    cwd: Optional[Path | str] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    stdin_bytes: Optional[bytes] = None,
) -> ProcResult:
    start = time.perf_counter()
    try:
        proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=str(cwd) if cwd is not None else None,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        return ProcResult(list(argv), None, b"", b"", (time.perf_counter() - start) * 1000.0, False, str(exc))
    timed_out = False
    try:
        out, err = proc.communicate(input=stdin_bytes, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        out, err = proc.communicate()
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    return ProcResult(list(argv), proc.returncode, out or b"", err or b"", elapsed_ms, timed_out)


# ---------------------------------------------------------------------------
# Minimal ANSI terminal screen model for PTY checks
# ---------------------------------------------------------------------------


def _char_width(ch: str) -> int:
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


class VirtualScreen:
    """Small VT screen emulator covering sequences used by bloodstat.

    It is not a full terminal emulator; it reconstructs visible screen text from
    cursor addressing, clear-screen/line, line feed/carriage return, tab/backspace
    and ignores SGR/private modes while tracking alternate-screen and cursor
    visibility. It is sufficient to assert what a user sees at a given PTY size.
    """

    def __init__(self, cols: int, rows: int) -> None:
        self.cols = max(1, int(cols))
        self.rows = max(1, int(rows))
        self.grid: list[list[str]] = [[" "] * self.cols for _ in range(self.rows)]
        self.row = 0
        self.col = 0
        self.alt_screen = False
        self.cursor_visible = True
        self.version = 0
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._state = "text"
        self._buf = ""
        self._saved = (0, 0)
        self._wrap_pending = False

    def resize(self, cols: int, rows: int) -> None:
        self.cols = max(1, int(cols))
        self.rows = max(1, int(rows))
        self.grid = [[" "] * self.cols for _ in range(self.rows)]
        self.row = min(self.row, self.rows - 1)
        self.col = min(self.col, self.cols - 1)
        self._wrap_pending = False
        self.version += 1

    def _blank_row(self) -> list[str]:
        return [" "] * self.cols

    def _scroll_up(self) -> None:
        self.grid.pop(0)
        self.grid.append(self._blank_row())

    def _clamp(self) -> None:
        self.row = max(0, min(self.rows - 1, self.row))
        self.col = max(0, min(self.cols - 1, self.col))

    def _clear_all(self) -> None:
        self.grid = [self._blank_row() for _ in range(self.rows)]
        self._wrap_pending = False
        self.version += 1

    def _erase_line(self, mode: int) -> None:
        if mode == 2:
            self.grid[self.row] = self._blank_row()
        elif mode == 0:
            if self._wrap_pending:
                start = self.cols
            else:
                start = self.col
            for c in range(start, self.cols):
                self.grid[self.row][c] = " "
        elif mode == 1:
            for c in range(0, min(self.col + 1, self.cols)):
                self.grid[self.row][c] = " "
        self.version += 1

    def _erase_display(self, mode: int) -> None:
        if mode in (2, 3):
            self._clear_all()
        elif mode == 0:
            for c in range(self.col, self.cols):
                self.grid[self.row][c] = " "
            for r in range(self.row + 1, self.rows):
                self.grid[r] = self._blank_row()
            self.version += 1
        elif mode == 1:
            for r in range(0, self.row):
                self.grid[r] = self._blank_row()
            for c in range(0, min(self.col + 1, self.cols)):
                self.grid[self.row][c] = " "
            self.version += 1

    def _put_char(self, ch: str) -> None:
        width = _char_width(ch)
        if width == 0:
            # Attach combining marks to the previous cell when possible.
            c = self.col - 1 if self.col > 0 else self.cols - 1
            r = self.row
            if c >= 0:
                self.grid[r][c] = self.grid[r][c] + ch
            self.version += 1
            return
        if width == 2 and self.col == self.cols - 1:
            self.grid[self.row][self.col] = " "
            self.col = 0
            self.row += 1
            if self.row >= self.rows:
                self._scroll_up()
                self.row = self.rows - 1
        if self._wrap_pending:
            self.col = 0
            self.row += 1
            if self.row >= self.rows:
                self._scroll_up()
                self.row = self.rows - 1
            self._wrap_pending = False
        self.grid[self.row][self.col] = ch
        if width == 2 and self.col + 1 < self.cols:
            self.grid[self.row][self.col + 1] = ""
        self.col += width
        if self.col >= self.cols:
            self.col = self.cols - 1
            self._wrap_pending = True
        self.version += 1

    def _handle_csi(self, body: str, final: str) -> None:
        pending = self._wrap_pending
        if final != "m":
            self._wrap_pending = False
        private = ""
        if body.startswith(("?", ">", "=")):
            private = body[0]
            body = body[1:]
        raw_params = body.split(";") if body else []
        params: list[int] = []
        for item in raw_params:
            item = item.split(":")[0]
            if item == "":
                params.append(0)
            else:
                try:
                    params.append(int(item))
                except ValueError:
                    params.append(0)
        first = params[0] if params else 0

        if private == "?":
            if final == "h":
                for p in params:
                    if p == 1049:
                        self.alt_screen = True
                        self._clear_all()
                    elif p == 25:
                        self.cursor_visible = True
            elif final == "l":
                for p in params:
                    if p == 1049:
                        self.alt_screen = False
                    elif p == 25:
                        self.cursor_visible = False
            return

        if final in ("H", "f"):
            row = (params[0] if len(params) >= 1 and params[0] > 0 else 1) - 1
            col = (params[1] if len(params) >= 2 and params[1] > 0 else 1) - 1
            self.row, self.col = row, col
            self._clamp()
        elif final == "A":
            self.row -= max(1, first)
            self._clamp()
        elif final == "B":
            self.row += max(1, first)
            self._clamp()
        elif final == "C":
            self.col += max(1, first)
            self._clamp()
        elif final == "D":
            self.col -= max(1, first)
            self._clamp()
        elif final == "E":
            self.row += max(1, first)
            self.col = 0
            self._clamp()
        elif final == "F":
            self.row -= max(1, first)
            self.col = 0
            self._clamp()
        elif final == "G":
            self.col = max(0, max(1, first) - 1)
            self._clamp()
        elif final == "d":
            self.row = max(0, max(1, first) - 1)
            self._clamp()
        elif final == "J":
            self._erase_display(first)
            self._wrap_pending = False
        elif final == "K":
            self._wrap_pending = pending
            self._erase_line(first)
            self._wrap_pending = False
        elif final == "s":
            self._saved = (self.row, self.col)
        elif final == "u":
            self.row, self.col = self._saved
            self._clamp()
        # SGR ('m'), scroll regions, device attributes etc. do not alter text.

    def feed(self, data: bytes) -> None:
        text = self._decoder.decode(data)
        for ch in text:
            if self._state == "text":
                if ch == "\x1b":
                    self._state = "esc"
                elif ch == "\r":
                    self.col = 0
                    self._wrap_pending = False
                elif ch == "\n":
                    self._wrap_pending = False
                    self.row += 1
                    if self.row >= self.rows:
                        self._scroll_up()
                        self.row = self.rows - 1
                elif ch == "\b":
                    self.col = max(0, self.col - 1)
                    self._wrap_pending = False
                elif ch == "\t":
                    self.col = min(self.cols - 1, ((self.col // 8) + 1) * 8)
                    self._wrap_pending = False
                elif ord(ch) < 0x20 or ord(ch) == 0x7F:
                    continue
                else:
                    self._put_char(ch)
            elif self._state == "esc":
                if ch == "[":
                    self._state = "csi"
                    self._buf = ""
                elif ch == "]":
                    self._state = "osc"
                    self._buf = ""
                elif ch in "()*+":
                    self._state = "charset"
                elif ch == "7":
                    self._saved = (self.row, self.col)
                    self._state = "text"
                elif ch == "8":
                    self.row, self.col = self._saved
                    self._clamp()
                    self._state = "text"
                else:
                    self._state = "text"
            elif self._state == "csi":
                if "@" <= ch <= "~":
                    self._handle_csi(self._buf, ch)
                    self._state = "text"
                    self._buf = ""
                else:
                    self._buf += ch
                    if len(self._buf) > 1024:
                        self._state = "text"
                        self._buf = ""
            elif self._state == "osc":
                if ch == "\x07":
                    self._state = "text"
                elif ch == "\x1b":
                    self._state = "osc_esc"
            elif self._state == "osc_esc":
                self._state = "text" if ch == "\\" else "osc"
            elif self._state == "charset":
                self._state = "text"

    def lines(self) -> list[str]:
        return ["".join(row).rstrip() for row in self.grid]

    def text(self) -> str:
        lines = self.lines()
        while lines and lines[-1] == "":
            lines.pop()
        return "\n".join(lines)

    def contains(self, needle: str) -> bool:
        return needle in self.text()


# ---------------------------------------------------------------------------
# Real pseudo-terminal session helpers
# ---------------------------------------------------------------------------


def set_winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", int(rows), int(cols), 0, 0))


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


def _child_controlling_tty() -> None:
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _child_no_tty() -> None:
    os.setsid()


class PtySession:
    """Real Linux PTY session with optional wait4 rusage capture."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cols: int = 80,
        rows: int = 24,
        term: str = "xterm-256color",
        env: Optional[dict[str, str]] = None,
        stdin_redirected: bool = False,
        cwd: Optional[Path | str] = None,
    ) -> None:
        self.argv = list(argv)
        self.cols = cols
        self.rows = rows
        self.master, self.slave = pty.openpty()
        self.master_open = True
        self.slave_open = True
        self.buffer = bytearray()
        self.screen = VirtualScreen(cols, rows)
        self.last_rusage = None
        self.returncode: Optional[int] = None
        set_winsize(self.master, cols, rows)
        self.before_stty = stty_g(self.slave)
        child_env = (env or os.environ).copy()
        child_env["TERM"] = term
        stdin_target: Any = subprocess.DEVNULL if stdin_redirected else self.slave
        preexec = _child_no_tty if stdin_redirected else _child_controlling_tty
        self.spawn_started_at = time.monotonic()
        try:
            self.proc = subprocess.Popen(
                self.argv,
                stdin=stdin_target,
                stdout=self.slave,
                stderr=self.slave,
                env=child_env,
                cwd=str(cwd) if cwd is not None else None,
                close_fds=True,
                preexec_fn=preexec,
            )
        except Exception:
            self.close()
            raise
        self.spawned_at = self.spawn_started_at

    def __enter__(self) -> "PtySession":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def raw_output(self) -> bytes:
        return bytes(self.buffer)

    def read_available(self, timeout: float) -> bool:
        if not self.master_open:
            return False
        try:
            ready, _, _ = select.select([self.master], [], [], max(0.0, timeout))
        except (OSError, ValueError):
            return False
        if not ready:
            return False
        try:
            data = os.read(self.master, 65536)
        except OSError:
            return False
        if not data:
            return False
        self.buffer.extend(data)
        self.screen.feed(data)
        return True

    def drain(self, quiet: float = 0.03, timeout: float = 0.5) -> None:
        deadline = time.monotonic() + timeout
        while self.master_open and time.monotonic() < deadline:
            if not self.read_available(quiet):
                break

    def pump(self, duration: float = 0.05) -> None:
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            self.read_available(min(0.02, max(0.0, deadline - time.monotonic())))

    def read_until_bytes(self, marker: bytes, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while marker not in self.buffer:
            if time.monotonic() >= deadline:
                raise AssertionError(f"timed out waiting for {marker!r}; screen={self.screen.text()!r}")
            self.read_available(min(0.1, max(0.0, deadline - time.monotonic())))

    def wait_until(self, predicate: Callable[[VirtualScreen], bool], timeout: float = 3.0, desc: str = "") -> float:
        start = time.monotonic()
        deadline = start + timeout
        while True:
            if predicate(self.screen):
                return (time.monotonic() - start) * 1000.0
            if self.returncode is not None:
                self.drain(quiet=0.01, timeout=0.1)
                if predicate(self.screen):
                    return (time.monotonic() - start) * 1000.0
                raise AssertionError(
                    f"process exited (code {self.returncode}) before {desc or 'condition'}; "
                    f"screen={self.screen.text()!r}"
                )
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"timed out after {timeout:.2f}s waiting for {desc or 'screen condition'}; "
                    f"screen={self.screen.text()!r}"
                )
            remaining = deadline - time.monotonic()
            if not self.read_available(min(0.02, max(0.0, remaining))):
                self._poll_child()

    def _poll_child(self) -> None:
        if self.returncode is not None:
            return
        try:
            wpid, status, rusage = os.wait4(self.proc.pid, os.WNOHANG)
        except ChildProcessError:
            self.returncode = self.proc.returncode if self.proc.returncode is not None else 0
            return
        if wpid == self.proc.pid:
            if os.WIFEXITED(status):
                self.returncode = os.WEXITSTATUS(status)
            elif os.WIFSIGNALED(status):
                self.returncode = -os.WTERMSIG(status)
            else:
                self.returncode = 255
            self.last_rusage = rusage
            self.proc.returncode = self.returncode

    def write(self, data: bytes | str) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        os.write(self.master, data)

    def send_key(self, key: bytes | str) -> None:
        self.write(key)

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = cols, rows
        set_winsize(self.master, cols, rows)
        self.screen.resize(cols, rows)

    def wait_exit(self, timeout: float = 3.0) -> int:
        deadline = time.monotonic() + timeout
        while self.returncode is None:
            self.read_available(min(0.03, max(0.0, deadline - time.monotonic())))
            self._poll_child()
            if self.returncode is not None:
                break
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"process did not exit in {timeout:.2f}s; screen={self.screen.text()!r}"
                )
            time.sleep(0.005)
        self.drain(quiet=0.01, timeout=0.25)
        return self.returncode

    def assert_screen_restored(self) -> None:
        raw = bytes(self.buffer)
        check(ALT_SCREEN_ENTER in raw, "missing alternate-screen enter sequence")
        check(ALT_SCREEN_LEAVE in raw, "missing alternate-screen leave sequence")
        check(raw.rfind(ALT_SCREEN_ENTER) < raw.rfind(ALT_SCREEN_LEAVE), "alternate screen left before entered")
        check(raw.rfind(b"\x1b[?25h") > raw.rfind(b"\x1b[?25l"), "cursor was not shown after being hidden")
        check(self.screen.cursor_visible, "emulated screen cursor is not visible after close")
        check(not self.screen.alt_screen, "emulated screen still in alternate screen after close")

    def assert_restored(self) -> None:
        if not self.slave_open:
            raise AssertionError("slave PTY already closed")
        after = stty_g(self.slave)
        if after != self.before_stty:
            raise AssertionError(f"stty -g changed across session:\nbefore={self.before_stty}\nafter={after}")
        attrs = termios.tcgetattr(self.slave)
        if not attrs[3] & termios.ECHO:
            raise AssertionError("ECHO is not restored")
        if not attrs[3] & termios.ICANON:
            raise AssertionError("ICANON is not restored")
        if not attrs[3] & termios.ISIG:
            raise AssertionError("ISIG is not restored")
        self.drain(quiet=0.01, timeout=0.1)
        probe = f"echo-probe-{secrets.token_hex(4)}\n".encode("ascii")
        os.write(self.master, probe)
        echoed = b""
        deadline = time.monotonic() + 1.0
        while b"echo-probe-" not in echoed and time.monotonic() < deadline:
            ready, _, _ = select.select([self.master], [], [], 0.05)
            if not ready:
                continue
            try:
                chunk = os.read(self.master, 4096)
            except OSError:
                break
            if not chunk:
                break
            echoed += chunk
        if b"echo-probe-" not in echoed:
            raise AssertionError(f"terminal echo did not recover; read={echoed!r}")

    def assert_no_survivors(self) -> None:
        pid = self.proc.pid
        if self.returncode is None:
            self._poll_child()
        check(self.returncode is not None, "child process is still running")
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
        except PermissionError:
            raise AssertionError(f"process group {pid} is not inspectable after exit")
        else:
            raise AssertionError(f"process group {pid} still has survivors")

    def close(self) -> None:
        proc = getattr(self, "proc", None)
        if proc is not None and self.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                try:
                    wpid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
                except ChildProcessError:
                    break
                if wpid == proc.pid:
                    self.last_rusage = rusage
                    self.returncode = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else 255
                    proc.returncode = self.returncode
                    break
                time.sleep(0.01)
            if self.returncode is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.0)
                    self.returncode = proc.returncode
                except Exception:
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


# ---------------------------------------------------------------------------
# Temporary fixtures: PATH docker/df stubs, isolated XDG/HOME/work dirs
# ---------------------------------------------------------------------------

DOCKER_STUB_SCRIPT = r'''#!{python}
import json, os, sys, time
from pathlib import Path

log_path = os.environ.get("ACCEPT_DOCKER_LOG")
mode_path = os.environ.get("ACCEPT_DOCKER_MODE")
pid_path = os.environ.get("ACCEPT_DOCKER_PIDS")
ps_path = os.environ.get("ACCEPT_DOCKER_PS")
stats_path = os.environ.get("ACCEPT_DOCKER_STATS")
inspect_path = os.environ.get("ACCEPT_DOCKER_INSPECT")

def mode():
    try:
        return Path(mode_path).read_text(encoding="utf-8").strip()
    except Exception:
        return "ok"

entry = {
    "ts": time.time(),
    "argv": sys.argv[1:],
    "pid": os.getpid(),
    "host": os.environ.get("DOCKER_HOST"),
    "context_set": "DOCKER_CONTEXT" in os.environ,
    "tls_verify_set": "DOCKER_TLS_VERIFY" in os.environ,
    "cert_path_set": "DOCKER_CERT_PATH" in os.environ,
}
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
if pid_path:
    with open(pid_path, "a", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\n")

args = sys.argv[1:]
cmd = args[0] if args else ""
current = mode()

if current in ("hang", "stall", "hang-all"):
    time.sleep(60)
    sys.exit(0)
if current == "hang-stats" and cmd == "stats":
    time.sleep(60)
    sys.exit(0)
if current == "hang-ps" and cmd == "ps":
    time.sleep(60)
    sys.exit(0)
if current == "denied":
    sys.stderr.write("permission denied\n")
    sys.exit(1)

def read_data(path, default):
    if path:
        try:
            return Path(path).read_text(encoding="utf-8")
        except Exception:
            pass
    return default

if cmd == "context" and len(args) > 1 and args[1] == "inspect":
    if current == "remote-context":
        sys.stdout.write("tcp://user:REMOTE_SECRET@203.0.113.10:2375\n")
    else:
        sys.stdout.write("unix:///var/run/docker.sock\n")
    sys.exit(0)

if current == "empty":
    sys.exit(0)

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
if current == "hostile":
    DEFAULT_PS = (
        "aaa111111111\tabcdefghijkAAAA0123456789\trunning\tUp 2 hours (healthy)\n"
        "bbb222222222\tabcdefghijkBBBB0123456789\trunning\tUp 1 minute (unhealthy)\n"
        "ccc333333333\tbad\x1b[31mINJECT\x1b[2Jname\trunning\tUp 1m \x1b[2J\n"
    )

if cmd == "ps":
    sys.stdout.write(read_data(ps_path, DEFAULT_PS))
elif cmd == "stats":
    sys.stdout.write(read_data(stats_path, DEFAULT_STATS))
elif cmd == "inspect":
    sys.stdout.write(read_data(inspect_path, DEFAULT_INSPECT))
sys.exit(0)
'''

DF_STUB_SCRIPT = r'''#!{python}
import json, os, sys, time
from pathlib import Path

log_path = os.environ.get("ACCEPT_DF_LOG")
config_path = os.environ.get("ACCEPT_DF_CONFIG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"ts": time.time(), "argv": sys.argv[1:], "pid": os.getpid()}) + "\n")
cfg = {"mode": "ok", "source": "/dev/accept", "total_kb": 100000, "used_kb": 50000, "avail_kb": 50000, "mount": "/"}
if config_path:
    try:
        cfg.update(json.loads(Path(config_path).read_text(encoding="utf-8")))
    except Exception:
        pass
if cfg.get("mode") == "fail":
    sys.stderr.write("df: simulated failure\n")
    sys.exit(1)
used = int(cfg["used_kb"])
avail = int(cfg["avail_kb"])
pct = int(round((used / (used + avail)) * 100.0)) if (used + avail) > 0 else 0
total = int(cfg.get("total_kb", used + avail))
sys.stdout.write("Filesystem 1024-blocks Used Available Capacity Mounted on\n")
sys.stdout.write(f"{cfg['source']} {total} {used} {avail} {pct}% {cfg['mount']}\n")
sys.exit(0)
'''


@dataclasses.dataclass
class Fixture:
    root: Path
    bin_dir: Path
    state_dir: Path
    home: Path
    xdg: Path
    work: Path
    env: dict[str, str]
    docker_log: Path
    docker_mode: Path
    docker_pids: Path
    docker_ps: Path
    docker_stats: Path
    docker_inspect: Path
    df_log: Path
    df_config: Path
    native_docker: bool = False
    socket_path: Optional[Path] = None
    native_server: Any = None

    def set_docker_mode(self, mode: str) -> None:
        self.docker_mode.write_text(mode + "\n", encoding="utf-8")

    def set_docker_data(self, *, ps: Optional[str] = None, stats: Optional[str] = None, inspect: Optional[str] = None) -> None:
        if ps is not None:
            self.docker_ps.write_text(ps, encoding="utf-8")
        if stats is not None:
            self.docker_stats.write_text(stats, encoding="utf-8")
        if inspect is not None:
            self.docker_inspect.write_text(inspect, encoding="utf-8")

    def set_df(self, *, used_kb: int = 50000, avail_kb: int = 50000, total_kb: Optional[int] = None,
               source: str = "/dev/accept", mount: str = "/", mode: str = "ok") -> None:
        cfg = {
            "mode": mode,
            "source": source,
            "used_kb": int(used_kb),
            "avail_kb": int(avail_kb),
            "total_kb": int(total_kb if total_kb is not None else used_kb + avail_kb),
            "mount": mount,
        }
        tmp = self.df_config.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg), encoding="utf-8")
        os.replace(tmp, self.df_config)

    def clear_logs(self) -> None:
        for path in (self.docker_log, self.df_log, self.docker_pids):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        if self.native_server is not None:
            self.native_server.clear_events()

    def socket_requests(self) -> list[dict[str, Any]]:
        if self.native_server is None:
            return []
        return self.native_server.requests()

    def socket_connections(self) -> list[dict[str, Any]]:
        if self.native_server is None:
            return []
        return self.native_server.connections()

    def docker_activity_count(self) -> int:
        return len(self.docker_calls()) + len(self.socket_requests())

    def close(self) -> None:
        self.kill_stub_pids()
        if self.native_server is not None:
            try:
                self.native_server.close()
            except Exception:
                pass

    def docker_calls(self) -> list[dict[str, Any]]:
        if not self.docker_log.exists():
            return []
        calls: list[dict[str, Any]] = []
        for line in self.docker_log.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                calls.append(json.loads(line))
        return calls

    def df_calls(self) -> list[dict[str, Any]]:
        if not self.df_log.exists():
            return []
        calls: list[dict[str, Any]] = []
        for line in self.df_log.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                calls.append(json.loads(line))
        return calls

    def stub_pids(self) -> list[int]:
        if not self.docker_pids.exists():
            return []
        pids: list[int] = []
        for line in self.docker_pids.read_text(encoding="utf-8").splitlines():
            try:
                pids.append(int(line.strip()))
            except ValueError:
                pass
        return pids

    def write_config(self, text: str, location: str = "xdg") -> Path:
        if location == "xdg":
            path = self.xdg / "bloodstat" / "config.toml"
        elif location == "home":
            path = self.home / ".config" / "bloodstat" / "config.toml"
        else:
            raise ValueError(f"unknown config location: {location}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def kill_stub_pids(self) -> None:
        for pid in self.stub_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _clean_base_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "NO_COLOR", "COLUMNS", "LINES",
        "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
        "DOCKER_CONFIG",
    ):
        env.pop(key, None)
    env.setdefault("LANG", "C.UTF-8")
    env["LC_ALL"] = "C.UTF-8"
    return env


def socket_connect(path: Path) -> "socket.socket":
    import socket as _socket

    client = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(path))
    return client


def make_fixture(tmp_root: Path, *, include_docker: bool = True, include_df: bool = True,
                 df_used_kb: int = 50000, df_avail_kb: int = 50000,
                 native_docker: bool = False) -> Fixture:
    root = Path(tmp_root)
    bin_dir = root / "bin"
    state_dir = root / "state"
    home = root / "home"
    xdg = root / "xdg"
    work = root / "work"
    for directory in (bin_dir, state_dir, home, xdg, work):
        directory.mkdir(parents=True, exist_ok=True)

    docker_log = state_dir / "docker.log"
    docker_mode = state_dir / "docker.mode"
    docker_pids = state_dir / "docker.pids"
    docker_ps = state_dir / "docker.ps"
    docker_stats = state_dir / "docker.stats"
    docker_inspect = state_dir / "docker.inspect"
    df_log = state_dir / "df.log"
    df_config = state_dir / "df.json"
    docker_mode.write_text("ok\n", encoding="utf-8")

    if include_docker:
        docker_path = bin_dir / "docker"
        docker_path.write_text(DOCKER_STUB_SCRIPT.replace("#!{python}", f"#!{sys.executable}"), encoding="utf-8")
        docker_path.chmod(0o755)
    if include_df:
        df_path = bin_dir / "df"
        df_path.write_text(DF_STUB_SCRIPT.replace("#!{python}", f"#!{sys.executable}"), encoding="utf-8")
        df_path.chmod(0o755)

    env = _clean_base_env()
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg),
        "PATH": str(bin_dir),
        "ACCEPT_DOCKER_LOG": str(docker_log),
        "ACCEPT_DOCKER_MODE": str(docker_mode),
        "ACCEPT_DOCKER_PIDS": str(docker_pids),
        "ACCEPT_DOCKER_PS": str(docker_ps),
        "ACCEPT_DOCKER_STATS": str(docker_stats),
        "ACCEPT_DOCKER_INSPECT": str(docker_inspect),
        "ACCEPT_DF_LOG": str(df_log),
        "ACCEPT_DF_CONFIG": str(df_config),
    })
    socket_path: Optional[Path] = None
    native_server: Any = None
    if native_docker:
        import native_docker_fixture  # local module next to this file; imported lazily
        socket_path = state_dir / "d.sock"
        if len(os.fsencode(str(socket_path))) > 107:
            raise AssertionError(f"synthetic Docker socket path too long: {socket_path}")
        native_server = native_docker_fixture.NativeDockerServer(
            socket_path,
            mode_file=docker_mode,
            ps_file=docker_ps,
            stats_file=docker_stats,
            inspect_file=docker_inspect,
            name="accept-native-docker",
        )
        native_server.start()
        env["DOCKER_HOST"] = f"unix://{socket_path}"
        env.pop("DOCKER_CONTEXT", None)
        env.pop("DOCKER_CONFIG", None)
    fixture = Fixture(
        root=root, bin_dir=bin_dir, state_dir=state_dir, home=home, xdg=xdg, work=work,
        env=env, docker_log=docker_log, docker_mode=docker_mode, docker_pids=docker_pids,
        docker_ps=docker_ps, docker_stats=docker_stats, docker_inspect=docker_inspect,
        df_log=df_log, df_config=df_config,
        native_docker=native_docker, socket_path=socket_path, native_server=native_server,
    )
    fixture.set_df(used_kb=df_used_kb, avail_kb=df_avail_kb)
    return fixture


def snapshot_tree(root: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    if not root.exists():
        return result
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            try:
                stat = path.stat()
                result[str(path.relative_to(root))] = {
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                }
            except OSError:
                pass
    return result


# ---------------------------------------------------------------------------
# JSON record assertions shared by multiple suites
# ---------------------------------------------------------------------------

SOURCE_KEYS = (
    "host", "cpu", "memory", "disk", "processes", "network",
    "storage_mounts", "storage_devices", "docker",
)


def assert_source_invariants(record: dict[str, Any]) -> None:
    sources = record.get("sources")
    check(isinstance(sources, dict) and len(sources) >= 1, "sources must be a non-empty object")
    for name, source in sources.items():
        check(isinstance(source, dict), f"source {name} must be an object")
        status = source.get("status")
        last_success = source.get("last_success")
        age = source.get("age_seconds")
        fresh = source.get("fresh")
        reason = source.get("reason")
        check(status in ("ok", "collecting", "stale", "unavailable", "disabled"), f"{name}: bad status {status!r}")
        check(isinstance(fresh, bool), f"{name}: fresh must be boolean")
        if last_success is None:
            check(age is None, f"{name}: never-successful source must have null age_seconds, got {age!r}")
            check(fresh is False, f"{name}: source without success must not be fresh")
            check(status != "ok" and status != "stale", f"{name}: {status} requires last_success")
        else:
            check(isinstance(age, (int, float)) and age >= 0, f"{name}: age_seconds must be nonnegative number")
        if status == "ok":
            check(fresh is True, f"{name}: ok source must be fresh")
            check(reason is None, f"{name}: ok source should have null reason, got {reason!r}")
        elif status == "stale":
            check(fresh is False, f"{name}: stale source must not be fresh")
            check(last_success is not None, f"{name}: stale source must retain last_success")
            check(isinstance(reason, str) and len(reason) > 0, f"{name}: stale source needs a safe reason")
        elif status == "disabled":
            check(fresh is False, f"{name}: disabled source must not be fresh")
            check(age is None and last_success is None, f"{name}: disabled source must have null success/age")
        elif status == "unavailable":
            check(fresh is False, f"{name}: unavailable source must not be fresh")
            check(isinstance(reason, str) and len(reason) > 0, f"{name}: unavailable source needs a safe reason")
        elif status == "collecting":
            check(fresh is False, f"{name}: collecting source must not be fresh")
            check(last_success is None, f"{name}: collecting source should have null last_success")
        if reason is not None:
            check(isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]*", reason) is not None,
                  f"{name}: unsafe reason code {reason!r}")


def assert_diagnostic_order(record: dict[str, Any]) -> None:
    diagnostics = record.get("diagnostics", [])
    check(isinstance(diagnostics, list), "diagnostics must be an array")
    rank = {"critical": 0, "warning": 1, "info": 2}
    seen: set[tuple[str, str]] = set()
    last_rank = -1
    for item in diagnostics:
        check(isinstance(item, dict), "diagnostic entry must be object")
        severity = item.get("severity")
        check(severity in rank, f"bad severity {severity!r}")
        current = rank[severity]
        check(current >= last_rank, "diagnostics are not ordered critical before warning before info")
        last_rank = current
        key = (str(item.get("code")), str(item.get("resource")))
        check(key not in seen, f"duplicate diagnostic for {key}")
        seen.add(key)


def assert_process_order(records: list[dict[str, Any]]) -> None:
    def key(record: dict[str, Any]) -> tuple[Any, ...]:
        cpu = record.get("cpu_percent")
        rss = record.get("rss_bytes")
        return (
            cpu is None,
            -(float(cpu) if cpu is not None else 0.0),
            rss is None,
            -(int(rss) if rss is not None else 0),
            int(record.get("pid", 0)),
        )

    check(records == sorted(records, key=key), "process records are not sorted CPU desc, RSS desc, PID asc, missing last")


# ---------------------------------------------------------------------------
# Self-check for the shared harness
# ---------------------------------------------------------------------------


def self_check(verbose: bool = True) -> None:
    """Validate the shared helpers using temporary fixtures only."""

    def ok(name: str) -> None:
        if verbose:
            print(f"PASS [common] {name}")

    # Schema validator accepts every published JSON example and rejects mutations.
    schema = load_schema()
    examples = extract_json_examples()
    check(len(examples) >= 5, f"expected published JSON examples, found {len(examples)}")
    for index, example in enumerate(examples):
        validate_schema_or_raise(example, schema)
        if isinstance(example, dict):
            assert_source_invariants(example)
            assert_diagnostic_order(example)
    ok(f"schema validates {len(examples)} docs/json.md examples")

    broken = json.loads(json.dumps(examples[0]))
    broken.pop("schema_version", None)
    check(validate_schema(broken, schema), "validator accepted a record missing schema_version")
    broken2 = json.loads(json.dumps(examples[0]))
    broken2["schema_version"] = 2
    check(validate_schema(broken2, schema), "validator accepted schema_version 2")
    broken3 = json.loads(json.dumps(examples[0]))
    broken3["sampled_at"] = "not-a-timestamp"
    check(validate_schema(broken3, schema), "validator accepted an invalid sampled_at")
    try:
        parse_json_strict('{"x": NaN}')
    except ValueError:
        pass
    else:
        raise AssertionError("strict JSON parser accepted NaN")
    ok("schema validator rejects invalid envelopes and non-finite JSON")

    # VirtualScreen parser with cursor addressing, clear, UTF-8 and resize.
    screen = VirtualScreen(40, 10)
    screen.feed(b"hello\r\nworld")
    check("hello" in screen.text() and "world" in screen.text(), "basic screen text failed")
    screen.feed(b"\x1b[2J\x1b[3;5HCPU 12.5%")
    check(screen.text().splitlines()[2].strip() == "CPU 12.5%", f"cursor addressing failed: {screen.text()!r}")
    screen.feed(b"\x1b[5;1Hcaf\xc3\xa9 \xe7\x8c\xab")
    check("caf\u00e9" in screen.text(), "UTF-8 screen feed failed")
    exact = VirtualScreen(4, 3)
    exact.feed(b"\x1b[1;1Habcd\x1b[K\x1b[2;1Hok")
    check(exact.lines()[0] == "abcd" and exact.lines()[1] == "ok",
          f"exact-width line + EL wrap handling failed: {exact.lines()!r}")
    screen.resize(20, 5)
    check(screen.text() == "", "resize should start from a cleared screen")
    screen.feed(b"\x1b[?1049h\x1b[2J\x1b[H\x1b[?25lready\x1b[0m\x1b[?25h\x1b[?1049l")
    check("ready" in screen.text(), "alternate screen rendering failed")
    check(not screen.alt_screen and screen.cursor_visible, "alternate/cursor tracking failed")
    ok("VirtualScreen handles addressing, clears, UTF-8, resize and modes")

    # Output hygiene helpers.
    assert_no_ansi(b'{"ok": true}\n')
    assert_machine_clean(b'{"ok": true}\n')
    try:
        assert_no_ansi(b"bad\x1b[2J")
    except AssertionError:
        pass
    else:
        raise AssertionError("ANSI detector missed ESC")
    assert_no_markers("hello world", ["NOT_PRESENT"])
    try:
        assert_no_markers("hello SECRET_MARKER", ["SECRET_MARKER"])
    except AssertionError:
        pass
    else:
        raise AssertionError("marker detector missed marker")
    ok("ANSI/control/marker scanners detect leaks")

    # PTY lifecycle and wait4 rusage using a tiny stdlib child.
    driver = f'''#!{sys.executable}
import sys, time, termios, tty
fd = 0
old = termios.tcgetattr(fd)
tty.setraw(fd)
sys.stdout.write("\\x1b[?1049h\\x1b[?25l\\x1b[2J\\x1b[H")
sys.stdout.write("READY\\r\\n")
sys.stdout.flush()
try:
    while True:
        ch = sys.stdin.buffer.read(1)
        if not ch:
            break
        if ch == b"q":
            sys.stdout.write("\\x1b[0m\\x1b[?25h\\x1b[?1049l")
            sys.stdout.flush()
            break
        if ch == b"r":
            sys.stdout.write("RESIZE\\r\\n")
            sys.stdout.flush()
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
'''
    with tempfile.TemporaryDirectory(prefix="bloodstat-common-") as tmp:
        root = Path(tmp)
        child = root / "pty_child.py"
        child.write_text(driver, encoding="utf-8")
        child.chmod(0o755)
        with PtySession([str(child)], cols=80, rows=24) as session:
            session.wait_until(lambda s: s.contains("READY"), timeout=2.0, desc="READY")
            session.resize(120, 40)
            session.write(b"r")
            session.wait_until(lambda s: s.contains("RESIZE"), timeout=2.0, desc="RESIZE")
            session.write(b"q")
            code = session.wait_exit(timeout=2.0)
            check(code == 0, f"PTY child exit {code}")
            session.assert_screen_restored()
            session.assert_restored()
            session.assert_no_survivors()
            check(session.last_rusage is not None, "wait4 rusage was not captured")
            ok("PTY session drives, resizes, restores termios/screen and reaps children")

        fixture = make_fixture(root / "fixture", df_used_kb=90000, df_avail_kb=10000)
        df_run = run_proc([str(fixture.bin_dir / "df"), "-P", "-k", "/"], env=fixture.env)
        check(df_run.returncode == 0 and b"90%" in df_run.stdout, f"df stub output wrong: {df_run.stdout!r}")
        docker_run = run_proc([str(fixture.bin_dir / "docker"), "ps"], env=fixture.env)
        check(docker_run.returncode == 0 and b"prod-alpha-0001" in docker_run.stdout, "docker stub ps wrong")
        calls = fixture.docker_calls()
        check(len(calls) == 1 and calls[0]["argv"] == ["ps"], "docker stub log wrong")
        fixture.set_docker_mode("denied")
        denied = run_proc([str(fixture.bin_dir / "docker"), "ps"], env=fixture.env)
        check(denied.returncode != 0, "docker denied mode did not fail")
        fixture.set_docker_mode("hostile")
        hostile = run_proc([str(fixture.bin_dir / "docker"), "ps"], env=fixture.env)
        check(b"\x1b[31mINJECT" in hostile.stdout, "hostile docker stub did not emit injected escape")
        ok("temporary PATH stubs and call/path logging work")

        native = make_fixture(root / "native-fixture", native_docker=True)
        try:
            check(native.native_server is not None and native.socket_path is not None, "native fixture missing server")
            import native_docker_fixture as ndf
            for target, needle in (
                ("/version", b"ApiVersion"),
                ("/v1.56/containers/json?all=1", b"prod-alpha-0001"),
                (f"/v1.56/containers/{ndf.full_id('aaa111111111')}/json", b"RestartCount"),
                (
                    f"/v1.56/containers/{ndf.full_id('aaa111111111')}/stats?stream=false&one-shot=true",
                    b"cpu_stats",
                ),
            ):
                sock = socket_connect(native.socket_path)
                try:
                    sock.sendall(
                        f"GET {target} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode()
                    )
                    chunks = bytearray()
                    while True:
                        data = sock.recv(65536)
                        if not data:
                            break
                        chunks.extend(data)
                    check(needle in bytes(chunks), f"native fixture response for {target} missing {needle!r}")
                finally:
                    sock.close()
            native.set_docker_mode("empty")
            sock = socket_connect(native.socket_path)
            try:
                sock.sendall(b"GET /v1.56/containers/json?all=1 HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                empty_body = sock.recv(65536)
                check(b"[]" in empty_body, f"native empty inventory response wrong: {empty_body[:200]!r}")
            finally:
                sock.close()
            kinds = [item["kind"] for item in native.socket_requests()]
            check(kinds == ["version", "inventory", "inspect", "stats", "inventory"], f"native fixture request log: {kinds}")
            check(native.native_server.max_active_connections() == 1, "native fixture recorded overlapping requests")
            ok("recording native Unix socket fixture serves versioned inventory/inspect/stats")
        finally:
            native.close()


if __name__ == "__main__":
    self_check(verbose=True)
    print("ok: acceptance_common self-check passed")
