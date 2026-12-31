#!/usr/bin/env python3
"""Local timed 48x26 phone human reading exercise for the revised cli-ux-01 R3 baseline.

This phone prerequisite task displays the actual captured 48x26 PTY frame from
git 4daa423 using the same revised deterministic R3 fixture as the desktop
minimal baseline (fresh DISK_USAGE_HIGH pressure warning, visible Disk /
contributor row/value, and a stale optional Docker source). The frame is the
OLD baseline layout intentionally; the accepted mobile-first single-column
Overview redesign is NOT implemented in this baseline.

The real old layout at 48x26 truncates some long rows with '...' and leaves
some desktop-only evidence not visible. This is documented honestly in the
baseline manifest; participants may answer 'not visible' where the 48x26
baseline does not show the requested detail and must not invent hidden values.

This script never records results unless a real human runs it in a terminal
and completes the prompts. Timing starts when the frame is displayed after the
participant's first Enter and stops on the next Enter; then it captures the
three free-text answers and an optional manual grading entry. Existing notes
are never overwritten or deleted. Use --self-test to verify the frame, manifest,
preface, truncation notice and notes noninteractively without recording any
human notes/results.

The same source also serves the matched 48x26 phone AFTER candidate task when
copied to target/cli-ux/minimal/phone-after/task.py: it auto-detects the
phone-after profile from its directory and validates the candidate frame,
manifest, single-column/no-truncation preface and notes without simulating a
participant.

Typical use (also runnable as target/cli-ux/minimal/phone/task.py or
 target/cli-ux/minimal/phone-after/task.py):
  python3 target/cli-ux/minimal/phone/task.py
  python3 target/cli-ux/minimal/phone/task.py --self-test
  python3 target/cli-ux/minimal/phone/task.py --grade target/cli-ux/minimal/phone/notes/manual-phone-r3-<stamp>.json
  python3 target/cli-ux/minimal/phone-after/task.py
  python3 target/cli-ux/minimal/phone-after/task.py --self-test
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import sys
import termios
import time
import unicodedata
from pathlib import Path


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in (here.parent, *here.parents):
        if (parent / "package.blood").is_file() and (parent / "docs").is_dir():
            return parent
    raise RuntimeError("could not locate repository root containing package.blood")


REPO = _repo_root()
_HERE = Path(__file__).resolve().parent
if _HERE.name in ("phone", "phone-after") and (_HERE / "manifest.json").is_file():
    BASE = _HERE
else:
    BASE = REPO / "target" / "cli-ux" / "minimal" / "phone"
PROFILE = "after" if BASE.name == "phone-after" else "baseline"
IS_AFTER = PROFILE == "after"
DEFAULT_FRAME = BASE / "frames" / "r3-revised" / "48x26" / "overview.txt"
NOTES_DIR = BASE / "notes"
FIXTURE_NAME = "r3-revised"
MIN_TERM_COLS = 48
MIN_TERM_ROWS = 26
FIXTURE_TIME_UTC = "2026-12-29T12:00:00+00:00"
BASELINE_REVISION = "4daa423d586c19648785c23f5661783b750a5d82"
BASELINE_DASHBOARD_SHA256 = "4304aca76f3205a4ab8fabbd6feb46396b76e522e5a88587a3285ca3689c0abb"
BASELINE_ARTIFACT_TYPE = "cli-ux-01-phone-baseline-48x26-automated"
AFTER_ARTIFACT_TYPE = "cli-ux-06-phone-after-48x26-candidate-automated"
EXPECTED_MANIFEST_ARTIFACT_TYPE = AFTER_ARTIFACT_TYPE if IS_AFTER else BASELINE_ARTIFACT_TYPE
ARTIFACT_TYPE = "manual-phone-r3-after-session" if IS_AFTER else "manual-phone-r3-baseline-session"
RECORD_PREFIX = "manual-phone-after-r3" if IS_AFTER else "manual-phone-r3"
RUBRIC = (
    (
        "Pass only if all three answers are correct for the visible candidate evidence within 5.0 seconds "
        "for the recorded fixture. The after candidate shows all 26 rows within 48x26 without '...' truncation. "
        "Any wrong answer, generic-label guessing, or elapsed time over 5.0 seconds fails."
    )
    if IS_AFTER
    else (
        "Pass only if all three answers are correct for the visible evidence within 5.0 seconds "
        "for the recorded fixture. Where the old 48x26 baseline truncates the requested evidence, "
        "'not visible' is correct and hidden details must not be guessed. Any wrong answer, "
        "guessing hidden values, or elapsed time over 5.0 seconds fails."
    )
)
REFERENCE_NOTES = (
    {
        "pressure": "Visible at 48x26: Warning: Disk 92.0% full (limit 80%) — 5 Storage; root Disk / row shows 92.0% with 92.0/100.0 GiB. Severity is warning (limit 80%, observed 92.0%).",
        "contributor_evidence": "Visible at 48x26: the single Overview warning names Disk 92.0% full and inspection path 5 Storage; the Disk / 92.0% contributor row shows bar and 92.0/100.0 GiB. Top processes postgres/dockerd/nginx/redis are not the disk pressure contributor.",
        "attention_freshness": "Visible at 48x26: attention is the single Disk pressure warning; Docker is inline stale 17.0s retaining last 3 running, 2 stopped. The fresh warning carries no age metadata (only stale is annotated); no unavailable/disabled/collecting/valid-zero resource is shown in this R3 Overview frame.",
    }
    if IS_AFTER
    else {
        "pressure": "Visible at 48x26: disk:/ uses 92.0%; Warning DISK_USAGE_HIGH (severity WARN, threshold 80.0%, observed 92.0%). The warning line is truncated after the threshold; its tail detail is not visible.",
        "contributor_evidence": "Visible at 48x26: the Overview Disk / row shows 92.0% WARN used 92.0GiB/100.0GiB; the free value is truncated ('free...') and not visible. The old 48x26 footer is truncated and the 5 Storage hint is not visible. Top processes postgres/dockerd/nginx/redis are not the disk pressure contributor.",
        "attention_freshness": "Visible at 48x26: Attention has 1 finding (0 critical, 1 warning); optional Docker shows stale age 17.0s with 5c run 3 exit 2, Containers (5) stale age 17.0s, and valid-zero fixture-zero-container plus fixture-exited-old. Warning fresh age 3.0s, /mnt/empty and swap none are truncated/not visible on this baseline; 'not visible' is acceptable for evidence the frame does not show.",
    }
)
AFTER_REQUIRED_TOKENS = [
    "bloodstat           fixture-lab-host • 14d 0h 0m",
    "Warning: Disk 92.0% full (limit 80%) — 5 Storage",
    ">CPU     22.0% [██░░░░░░░░] ·▂·▂▂·▂▃",
    " Memory  43.0% [████░░░░░░] 6.9/16.0 GiB",
    " Disk /  92.0% [█████████░] 92.0/100.0 GiB",
    " Network ↓ 1.2 MiB/s  ↑ 384.0 KiB/s",
    " Docker  stale 17.0s · last 3 running, 2 stopped",
    "Top processes                     CPU        MEM",
    "postgres                         5.2%  512.0 MiB",
    "1-6 views  ? help  q quit",
]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def char_width(ch: str) -> int:
    cp = ord(ch)
    if cp == 0 or cp < 0x20 or cp == 0x7F:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def load_frame(path: Path) -> tuple[str, dict]:
    if not path.is_file():
        raise RuntimeError(f"captured 48x26 phone R3 frame not found: {path}")
    data = path.read_bytes()
    text = data.decode("utf-8")
    lines = text.splitlines()
    errors: list[str] = []
    if len(lines) != 26:
        errors.append(f"expected 26 rows, got {len(lines)}")
    if any(display_width(line) > 48 for line in lines):
        errors.append("frame exceeds 48 columns (would wrap at 48x26)")
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for line in lines for ch in line):
        errors.append("frame contains control characters")
    required_tokens = (
        AFTER_REQUIRED_TOKENS
        if IS_AFTER
        else [
            "bloodstat  [1 Overview]  LIVE  frame 1  win 5...",
            "Host fixture-lab-host up 14d 0h 0m",
            "Attention: 1 finding(s): 0 critical, 1 warning",
            "! WARN DISK_USAGE_HIGH disk:/ 92.0% >= 80.0% ...",
            " Disk / 92.0% WARN used 92.0GiB/100.0GiB free...",
            " Docker stale age 17.0s 5c run 3 exit 2 rst 0...",
            "Containers (5)  stale age 17.0s",
            "fixture-zero-container   running health=none",
            "fixture-exited-old       exited health=none",
            "1-6 views  Tab focus  Enter open  p:off  w wi...",
        ]
    )
    for token in required_tokens:
        if token not in text:
            errors.append(f"frame missing required token: {token!r}")
    if not lines or not lines[0].startswith("bloodstat"):
        errors.append("header row is not first (possible scroll)")
    if len(lines) < 26 or lines[-1].strip() != "":
        errors.append("bottom row not present/blank (possible scroll)")
    if IS_AFTER and "..." in text:
        errors.append("after candidate frame unexpectedly contains ellipsis truncation")
    if errors:
        raise RuntimeError("invalid 48x26 phone R3 frame: " + "; ".join(errors))
    if IS_AFTER:
        info = {
            "path": str(path),
            "sha256": sha256_bytes(data),
            "bytes": len(data),
            "rows": len(lines),
            "cols": max(display_width(line) for line in lines),
            "terminal_size": "48x26",
            "fixture": FIXTURE_NAME,
            "fixture_time_utc": FIXTURE_TIME_UTC,
            "baseline_revision": BASELINE_REVISION,
            "candidate_layout_mobile_single_column": True,
            "baseline_truncated_at_48_columns": False,
            "candidate_no_ellipsis_truncation": True,
            "capture_method": "real Linux PTY visible 48x26 after-candidate frame (see target/cli-ux/minimal/phone-after/manifest.json)",
        }
    else:
        info = {
            "path": str(path),
            "sha256": sha256_bytes(data),
            "bytes": len(data),
            "rows": len(lines),
            "cols": max(display_width(line) for line in lines),
            "terminal_size": "48x26",
            "fixture": FIXTURE_NAME,
            "fixture_time_utc": FIXTURE_TIME_UTC,
            "baseline_revision": BASELINE_REVISION,
            "baseline_layout_old_intentional": True,
            "baseline_truncated_at_48_columns": True,
            "capture_method": "real Linux PTY visible 48x26 baseline frame (see target/cli-ux/minimal/phone/manifest.json)",
        }
    return text, info


def session_preface_lines() -> list[str]:
    """Static human-task preface: layout profile noted, no answers leaked."""
    if IS_AFTER:
        return [
            "Phone 48x26 R3 after-candidate timed reading exercise (deterministic frozen fixture, same fixture/time/palette/method as the phone baseline).",
            "IMPORTANT: This frame shows the AFTER candidate mobile-first single-column Overview layout at 48x26 portrait from the current worktree dashboard.blood.",
            "This candidate layout is NOT the old truncated baseline; the after candidate fits all 26 rows within 48 columns with no '...' truncation.",
            "A real human participant must perform this task. No notes or results are recorded until all prompts finish,",
            "and existing notes are never overwritten or deleted.",
            "",
            "Keys: Enter starts the timer and displays the captured 48x26 frame; Enter again stops timing and asks the three questions; Ctrl-C cancels without saving.",
            "The displayed screen is a static captured frame; navigation/help keys shown in the footer are part of the captured layout and are not active here.",
            "",
            "After you press Enter, the captured 48x26 frame appears and timing starts immediately.",
            "Read the frame WITHOUT opening help. Press Enter once you know all three answers:",
            "  1) Which resource is under pressure, and its severity/finding?",
            "  2) What visible contributor/evidence row or inspection path shows it?",
            "  3) What attention is active, and is its evidence fresh, stale with age, unavailable/missing, or valid zero?",
            "",
        ]
    return [
        "Phone 48x26 R3 baseline timed reading exercise (deterministic frozen fixture at git 4daa423).",
        "IMPORTANT: This frame shows the OLD baseline layout at 4daa423 intentionally at 48x26 portrait.",
        "The accepted mobile-first single-column Overview redesign is NOT implemented in this baseline frame.",
        "This old layout may truncate long rows with '...' leaving some evidence not visible at 48 columns.",
        "You may answer 'not visible' where the 48x26 baseline does not show the requested detail; do not invent hidden values.",
        "A real human participant must perform this task. No notes or results are recorded until all prompts finish,",
        "and existing notes are never overwritten or deleted.",
        "",
        "Keys: Enter starts the timer and displays the captured 48x26 frame; Enter again stops timing and asks the three questions; Ctrl-C cancels without saving.",
        "The displayed screen is a static captured frame; navigation/help keys shown in the old footer are part of the old baseline layout and are not active here.",
        "",
        "After you press Enter, the captured 48x26 frame appears and timing starts immediately.",
        "Read the frame WITHOUT opening help. Press Enter once you know all three answers:",
        "  1) Which resource is under pressure, and its severity/finding?",
        "  2) What visible contributor/evidence row or inspection path shows it?",
        "  3) What attention is active, and is its evidence fresh, stale with age, unavailable/missing, or valid zero?",
        "",
    ]


def terminal_size() -> tuple[int, int]:
    try:
        size = os.get_terminal_size(sys.stdout.fileno())
        return (size.columns, size.lines)
    except OSError:
        return (0, 0)


def wait_for_enter_raw(fd: int) -> None:
    old = termios.tcgetattr(fd)
    new = termios.tcgetattr(fd)
    new[3] = new[3] & ~(termios.ICANON | termios.ECHO)
    new[6][termios.VMIN] = 1
    new[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSADRAIN, new)
    try:
        while True:
            b = os.read(fd, 1)
            if not b:
                raise EOFError("stdin closed while waiting for Enter")
            if b in (b"\r", b"\n"):
                return
            if b == b"\x03":
                raise KeyboardInterrupt
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def clear_and_show(frame_text: str) -> None:
    if sys.stdout.isatty():
        sys.stdout.write("\x1b[2J\x1b[H")
    # Render all 26 rows without a trailing newline: on an exact 48x26
    # terminal, a newline after the 26th row would scroll the header off-screen.
    display_text = "\n".join(frame_text.splitlines())
    sys.stdout.write(display_text)
    sys.stdout.flush()


def parse_manual_grade(raw: str) -> str:
    val = raw.strip().lower()
    if val in ("p", "pass", "passed"):
        return "pass"
    if val in ("f", "fail", "failed"):
        return "fail"
    return "pending"


def write_record(record: dict) -> Path:
    """Write a new uniquely named record without overwriting existing notes."""
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    base = NOTES_DIR / f"{RECORD_PREFIX}-{stamp}.json"
    path = base
    suffix = 1
    while path.exists():
        path = NOTES_DIR / f"{RECORD_PREFIX}-{stamp}-{suffix}.json"
        suffix += 1
    payload = json.dumps(record, indent=2, sort_keys=True) + "\n"
    with path.open("x", encoding="utf-8") as handle:
        handle.write(payload)
    return path


def run_human_session(frame_path: Path) -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            "Refusing to run a human 48x26 phone R3 session without interactive stdin/stdout; "
            "no human notes or results were recorded. Use --self-test for noninteractive verification.",
            file=sys.stderr,
        )
        return 2
    cols, rows = terminal_size()
    if cols < MIN_TERM_COLS or rows < MIN_TERM_ROWS:
        print(
            f"Refusing to run: terminal is {cols}x{rows}, but the captured phone frame requires at least "
            f"{MIN_TERM_COLS}x{MIN_TERM_ROWS} to display without wrapping/scrolling. "
            "No human notes or results were recorded. Resize the terminal and retry.",
            file=sys.stderr,
        )
        return 3
    frame_text, frame_info = load_frame(frame_path)
    for line in session_preface_lines():
        print(line)
    try:
        sys.stdin.readline()
    except KeyboardInterrupt:
        print("\nCancelled before timing; no record written.")
        return 130
    print("Showing 48x26 frame now; timing starts when it appears. Press Enter as soon as you know the answers.", flush=True)
    start = time.monotonic()
    clear_and_show(frame_text)
    try:
        wait_for_enter_raw(sys.stdin.fileno())
    except (KeyboardInterrupt, EOFError) as exc:
        elapsed = time.monotonic() - start
        print(f"\nInterrupted after {elapsed:.4f} s; no record written ({exc}).")
        return 130
    end = time.monotonic()
    raw_elapsed = end - start
    print(f"\nTiming stopped. Elapsed raw: {raw_elapsed:.6f} s (threshold 5.0 s)")
    print()
    suffix_hint = "" if IS_AFTER else " (or 'not visible')"
    try:
        pressure = input(f"Answer 1 - pressure resource and severity/finding{suffix_hint}: ")
        contributor = input(f"Answer 2 - contributor/evidence row or inspection path{suffix_hint}: ")
        attention = input(f"Answer 3 - attention and freshness state{suffix_hint}: ")
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled while collecting answers; no record written.")
        return 130
    print()
    print("Answers captured. Reference for manual grading (do not show to participant before completion):")
    print(f"  Pressure: {REFERENCE_NOTES['pressure']}")
    print(f"  Contributor/evidence: {REFERENCE_NOTES['contributor_evidence']}")
    print(f"  Attention/freshness: {REFERENCE_NOTES['attention_freshness']}")
    print()
    print("Rubric:", RUBRIC)
    try:
        grade_raw = input("Manual grading by reviewer/operator (p=pass, f=fail, Enter=leave pending): ")
        grade_notes = input("Manual grading notes (optional): ")
    except (KeyboardInterrupt, EOFError):
        grade_raw = ""
        grade_notes = ""
    manual_status = parse_manual_grade(grade_raw)
    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    answers = {
        "pressure": pressure,
        "contributor_evidence": contributor,
        "attention_freshness": attention,
    }
    not_visible_flags = {
        key: value.strip().lower() in ("not visible", "not_visible", "notvisible")
        for key, value in answers.items()
    }
    manifest_data = {}
    manifest_path = BASE / "manifest.json"
    if manifest_path.is_file():
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if IS_AFTER:
        record = {
            "schema_version": 1,
            "artifact_type": ARTIFACT_TYPE,
            "phone_terminal": "48x26 portrait",
            "candidate_layout_mobile_single_column": True,
            "baseline_revision": BASELINE_REVISION,
            "candidate_revision": manifest_data.get("revision"),
            "candidate_dashboard_sha256": manifest_data.get("source_and_build", {}).get("candidate_dashboard_sha256"),
            "frame_role": "mobile-first 48x26 phone AFTER candidate Overview from current worktree dashboard.blood",
            "baseline_truncated_at_48_columns": False,
            "candidate_no_ellipsis_truncation": True,
            "allow_not_visible": False,
            "same_fixture_as_phone_baseline": manifest_data.get("same_fixture_as_phone_baseline"),
            "evidence_private": True,
            "release_claim": False,
            "fixture": FIXTURE_NAME,
            "fixture_time_utc": FIXTURE_TIME_UTC,
            "session_started_or_recorded_utc": now_utc,
            "screen": frame_info,
            "screen_text": frame_text,
            "timing": {
                "started": "when the captured 48x26 frame was displayed after the participant's first Enter",
                "stopped": "when the participant pressed Enter once they knew the answers",
                "raw_elapsed_seconds": raw_elapsed,
                "threshold_seconds": 5.0,
                "within_5_seconds": raw_elapsed <= 5.0,
            },
            "answers": answers,
            "answer_not_visible_flags": not_visible_flags,
            "rubric": RUBRIC,
            "reference_notes": REFERENCE_NOTES,
            "manual_grading": {
                "status": manual_status,
                "graded_by": "human" if manual_status != "pending" else None,
                "notes": grade_notes,
                "graded_at_utc": now_utc if manual_status != "pending" else None,
            },
            "recording_note": "Produced only by an actual local interactive human session; no automated participant or fabricated human notes; after candidate frame shows visible evidence without old baseline truncation.",
        }
    else:
        record = {
            "schema_version": 1,
            "artifact_type": ARTIFACT_TYPE,
            "phone_terminal": "48x26 portrait",
            "baseline_layout_old_intentional": True,
            "baseline_revision": BASELINE_REVISION,
            "frame_role": "mobile-first 48x26 phone prerequisite baseline (OLD layout at 4daa423, not the mobile redesign)",
            "baseline_truncated_at_48_columns": True,
            "allow_not_visible": True,
            "evidence_private": True,
            "release_claim": False,
            "fixture": FIXTURE_NAME,
            "fixture_time_utc": FIXTURE_TIME_UTC,
            "session_started_or_recorded_utc": now_utc,
            "screen": frame_info,
            "screen_text": frame_text,
            "timing": {
                "started": "when the captured 48x26 frame was displayed after the participant's first Enter",
                "stopped": "when the participant pressed Enter once they knew the answers",
                "raw_elapsed_seconds": raw_elapsed,
                "threshold_seconds": 5.0,
                "within_5_seconds": raw_elapsed <= 5.0,
            },
            "answers": answers,
            "answer_not_visible_flags": not_visible_flags,
            "rubric": RUBRIC,
            "reference_notes": REFERENCE_NOTES,
            "manual_grading": {
                "status": manual_status,
                "graded_by": "human" if manual_status != "pending" else None,
                "notes": grade_notes,
                "graded_at_utc": now_utc if manual_status != "pending" else None,
            },
            "recording_note": "Produced only by an actual local interactive human session; no automated participant or fabricated human notes; 'not visible' is allowed only where the old 48x26 baseline truncates evidence.",
        }
    out_path = write_record(record)
    print()
    print(f"Saved raw human session record: {out_path}")
    print(f"Manual grading status: {manual_status}")
    if manual_status == "pending":
        print(f"Grade later with: python3 {Path(__file__)} --grade {out_path}")
    return 0


def grade_existing(path: Path) -> int:
    # Manual grading is strictly a human-reviewer action on a real human session
    # record. Assistant rubric assessments and noninteractive automation must not
    # write or overwrite manual_grading.
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Refusing manual grading without interactive stdin/stdout.", file=sys.stderr)
        return 2
    if not path.is_file():
        print(f"record not found: {path}", file=sys.stderr)
        return 2
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("artifact_type") != ARTIFACT_TYPE:
        print(
            f"Refusing to grade: only human {ARTIFACT_TYPE} records may receive "
            f"human grading (got artifact_type={record.get('artifact_type')!r}).",
            file=sys.stderr,
        )
        return 2
    if record.get("assistant_generated") is True:
        print("Refusing to grade an assistant-generated assessment as human.", file=sys.stderr)
        return 2
    timing = record.get("timing", {})
    print(f"Record: {path}")
    print(f"Raw elapsed: {timing.get('raw_elapsed_seconds')} s (within 5.0s: {timing.get('within_5_seconds')})")
    print("Answers:")
    for key, value in record.get("answers", {}).items():
        print(f"  {key}: {value}")
    print("Reference:")
    for key, value in record.get("reference_notes", REFERENCE_NOTES).items():
        print(f"  {key}: {value}")
    print("Rubric:", record.get("rubric", RUBRIC))
    try:
        confirm = input("Human reviewer only: type HUMAN to continue, anything else cancels: ")
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled; grading unchanged.")
        return 130
    if confirm.strip() != "HUMAN":
        print("Cancelled: explicit human reviewer confirmation not given; grading unchanged.")
        return 2
    try:
        grade_raw = input("Manual grading status (p=pass, f=fail, Enter=leave pending): ")
        notes = input("Manual grading notes (optional): ")
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled; grading unchanged.")
        return 130
    status = parse_manual_grade(grade_raw)
    record["manual_grading"] = {
        "status": status,
        "graded_by": "human" if status != "pending" else None,
        "notes": notes,
        "graded_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat() if status != "pending" else None,
    }
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Updated manual grading status: {status}")
    return 0


def snapshot_notes() -> tuple[bool, dict[str, tuple]]:
    if not NOTES_DIR.exists():
        return (False, {})
    snapshot: dict[str, tuple] = {}
    for path in sorted(NOTES_DIR.rglob("*")):
        rel = str(path.relative_to(NOTES_DIR))
        if path.is_dir():
            snapshot[rel] = ("dir",)
        elif path.is_file():
            stat = path.stat()
            snapshot[rel] = ("file", stat.st_size, stat.st_mtime_ns, sha256_bytes(path.read_bytes()))
        else:
            snapshot[rel] = ("other",)
    return (True, snapshot)


def self_test(frame_path: Path) -> int:
    notes_before = snapshot_notes()
    try:
        frame_text, info = load_frame(frame_path)
    except RuntimeError as exc:
        print(f"FAIL self-test: {exc}", file=sys.stderr)
        return 1
    manifest_path = BASE / "manifest.json"
    manifest_ok = True
    manifest_note = "manifest not present"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        rec = next((r for r in manifest.get("frames", []) if r.get("id") == "r3-revised-48x26-overview"), None)
        phone_term = manifest.get("phone_terminal", {})
        src = manifest.get("source_and_build", {})
        if IS_AFTER:
            cand_sha = src.get("candidate_dashboard_sha256")
            layout = manifest.get("layout_checks", {})
            if rec is None:
                manifest_ok = False
                manifest_note = "r3-revised-48x26-overview record missing from manifest"
            elif rec.get("frame_sha256") != info["sha256"]:
                manifest_ok = False
                manifest_note = f"frame sha256 does not match manifest ({rec.get('frame_sha256')})"
            elif manifest.get("artifact_type") != AFTER_ARTIFACT_TYPE:
                manifest_ok = False
                manifest_note = f"manifest artifact_type is not {AFTER_ARTIFACT_TYPE}"
            elif not str(src.get("product_source_origin", "")).startswith("current working tree"):
                manifest_ok = False
                manifest_note = "manifest product source origin is not the current working tree"
            elif cand_sha != src.get("product_source_hashes", {}).get("dashboard.blood"):
                manifest_ok = False
                manifest_note = "manifest candidate dashboard hash does not match staged product source"
            elif manifest.get("baseline_revision") != BASELINE_REVISION:
                manifest_ok = False
                manifest_note = "manifest baseline revision does not match 4daa423"
            elif not manifest.get("preserved_originals_unchanged"):
                manifest_ok = False
                manifest_note = "manifest reports preserved original phone/desktop artifacts changed"
            elif not manifest.get("same_fixture_as_phone_baseline"):
                manifest_ok = False
                manifest_note = "manifest does not confirm same fixture as phone baseline"
            elif phone_term.get("cols") != 48 or phone_term.get("rows") != 26:
                manifest_ok = False
                manifest_note = "manifest phone terminal is not 48x26"
            elif not layout.get("all_26_rows_visible") or not layout.get("no_horizontal_scroll") or not layout.get("no_ellipsis_truncation"):
                manifest_ok = False
                manifest_note = "manifest layout checks do not confirm 26 rows / no scroll / no truncation"
            elif layout.get("max_line_cells") != 48:
                manifest_ok = False
                manifest_note = f"manifest max_line_cells is not 48 ({layout.get('max_line_cells')})"
            else:
                manifest_note = (
                    "frame sha256 matches manifest r3-revised-48x26-overview record; exact 48x26 phone terminal; "
                    f"candidate dashboard matches current worktree staged source ({(cand_sha or '')[:12]}); "
                    "same fixture as phone baseline; preserved originals unchanged; all 26 rows visible with no truncation"
                )
        elif rec is None:
            manifest_ok = False
            manifest_note = "r3-revised-48x26-overview record missing from manifest"
        elif rec.get("frame_sha256") != info["sha256"]:
            manifest_ok = False
            manifest_note = f"frame sha256 does not match manifest ({rec.get('frame_sha256')})"
        elif src.get("product_source_hashes", {}).get("dashboard.blood") != BASELINE_DASHBOARD_SHA256:
            manifest_ok = False
            manifest_note = "manifest staged dashboard.blood does not match verified 4daa423 baseline"
        elif manifest.get("revision") != BASELINE_REVISION:
            manifest_ok = False
            manifest_note = "manifest baseline revision does not match 4daa423"
        elif not manifest.get("preserved_80x24_unchanged"):
            manifest_ok = False
            manifest_note = "manifest reports preserved 80x24 artifacts changed"
        elif phone_term.get("cols") != 48 or phone_term.get("rows") != 26:
            manifest_ok = False
            manifest_note = "manifest phone terminal is not 48x26"
        elif not manifest.get("baseline_truncation", {}).get("r3-revised", {}).get("not_visible_allowed"):
            manifest_ok = False
            manifest_note = "manifest does not record honest truncation / not-visible allowance"
        else:
            manifest_note = (
                "frame sha256 matches manifest r3-revised-48x26-overview record; exact 48x26 phone terminal; "
                "staged dashboard matches 4daa423; preserved 80x24 artifacts unchanged; truncation documented with 'not visible' allowed"
            )
    preface = "\n".join(session_preface_lines())
    leak_check_tokens = (
        (
            "92.0", "92%", "17.0", "DISK_USAGE_HIGH", "Warning:", "Disk", "5 Storage",
            "3 running", "2 stopped", "fresh age 3", "WARN", "CRIT", "production-api",
            "fixture-zero", "postgres", "dockerd", "nginx", "redis", "1 warning",
        )
        if IS_AFTER
        else (
            "92.0", "92%", "17.0", "DISK_USAGE_HIGH", "fresh age 3", "Disk /", "WARN", "CRIT",
            "production-api", "fixture-zero", "postgres", "dockerd", "nginx", "redis",
            "5 containers", "stale age", "1 warning",
        )
    )
    leaked_tokens = [token for token in leak_check_tokens if token in preface]
    if IS_AFTER:
        preface_ok = (
            "AFTER candidate" in preface
            and "single-column" in preface
            and "48x26" in preface
            and "Enter" in preface
            and "Ctrl-C" in preface
            and "not active here" in preface
            and "no '...' truncation" in preface
            and not leaked_tokens
        )
    else:
        preface_ok = (
            "OLD baseline layout" in preface
            and "intentionally" in preface
            and "48x26" in preface
            and "Enter" in preface
            and "Ctrl-C" in preface
            and "not active here" in preface
            and "not visible" in preface
            and not leaked_tokens
        )
    existing_human_records = sorted(str(p) for p in NOTES_DIR.glob(f"{RECORD_PREFIX}-*.json")) if NOTES_DIR.exists() else []
    any_note_files = sorted(str(p.relative_to(BASE)) for p in NOTES_DIR.iterdir()) if NOTES_DIR.exists() else []
    notes_empty = len(any_note_files) == 0
    notes_after = snapshot_notes()
    notes_unchanged = notes_before == notes_after
    if IS_AFTER:
        result = {
            "self_test": "pass" if (manifest_ok and notes_unchanged and preface_ok) else "fail",
            "profile": "phone-after-candidate",
            "human_session_run": False,
            "human_records_written": False,
            "phone_terminal": "48x26 portrait",
            "frame": info,
            "frame_lines": len(frame_text.splitlines()),
            "manifest_check": manifest_note,
            "preface_check": "clear AFTER candidate single-column 48x26 preface with keys, no-truncation note and no leaked answers" if preface_ok else f"preface check failed (leaked tokens: {leaked_tokens})",
            "preface_no_answers_leaked": not leaked_tokens,
            "after_candidate_preface": "AFTER candidate" in preface and "single-column" in preface,
            "allow_not_visible": "not visible" in preface,
            "candidate_layout_note": "after candidate fits all 26 rows within 48x26 with no '...' truncation; no horizontal scroll or wrapping",
            "minimum_terminal_size": f"{MIN_TERM_COLS}x{MIN_TERM_ROWS}",
            "terminal_size_guard": "run_human_session refuses below 48x26 before showing the frame or recording notes",
            "frame_display_no_trailing_newline": "clear_and_show joins 26 rows without a trailing newline to avoid scroll on exact 48x26",
            "notes_dir": str(NOTES_DIR.relative_to(BASE)),
            "notes_dir_empty": notes_empty,
            "notes_files": any_note_files,
            "existing_private_human_record_count": len(existing_human_records),
            "notes_modified": not notes_unchanged,
            "notes_check": (
                "no notes created, modified, or removed during self-test (pre-existing notes preserved)"
                if notes_unchanged
                else "notes directory changed during self-test"
            ),
            "noninteractive_guard": "default human session requires TTY and writes nothing in --self-test",
            "note": "No participant was simulated, no answers/times were recorded, and no human notes or approval were created.",
        }
    else:
        result = {
            "self_test": "pass" if (manifest_ok and notes_unchanged and preface_ok) else "fail",
            "human_session_run": False,
            "human_records_written": False,
            "phone_terminal": "48x26 portrait",
            "frame": info,
            "frame_lines": len(frame_text.splitlines()),
            "manifest_check": manifest_note,
            "preface_check": "clear OLD layout intentional 48x26 preface with keys, not-visible allowance and no leaked answers" if preface_ok else f"preface check failed (leaked tokens: {leaked_tokens})",
            "preface_no_answers_leaked": not leaked_tokens,
            "old_layout_preface_intentional": "OLD baseline layout" in preface and "intentionally" in preface,
            "allow_not_visible": "not visible" in preface,
            "baseline_truncation_note": "old 48x26 baseline may truncate rows with '...'; hidden evidence is not fabricated and 'not visible' is allowed",
            "minimum_terminal_size": f"{MIN_TERM_COLS}x{MIN_TERM_ROWS}",
            "terminal_size_guard": "run_human_session refuses below 48x26 before showing the frame or recording notes",
            "frame_display_no_trailing_newline": "clear_and_show joins 26 rows without a trailing newline to avoid scroll on exact 48x26",
            "notes_dir": str(NOTES_DIR.relative_to(BASE)),
            "notes_dir_empty": notes_empty,
            "notes_files": any_note_files,
            "existing_private_human_record_count": len(existing_human_records),
            "notes_modified": not notes_unchanged,
            "notes_check": (
                "no notes created, modified, or removed during self-test (pre-existing notes preserved)"
                if notes_unchanged
                else "notes directory changed during self-test"
            ),
            "noninteractive_guard": "default human session requires TTY and writes nothing in --self-test",
            "note": "No participant was simulated, no answers/times were recorded, and no human notes or approval were created.",
        }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["self_test"] == "pass" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--frame", type=Path, default=DEFAULT_FRAME, help=f"captured 48x26 phone frame (default: {DEFAULT_FRAME})")
    parser.add_argument("--self-test", action="store_true", help="noninteractive validation; records no human results")
    parser.add_argument("--grade", type=Path, metavar="RECORD_JSON", help="interactively grade an existing human record")
    args = parser.parse_args()
    if args.self_test:
        return self_test(args.frame)
    if args.grade:
        return grade_existing(args.grade)
    try:
        return run_human_session(args.frame)
    except RuntimeError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
