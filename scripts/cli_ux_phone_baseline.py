#!/usr/bin/env python3
"""Reproducible real-PTY 48x26 phone baseline capture from git 4daa423.

This is the mobile/phone prerequisite baseline for cli-ux-01. It reuses the
preserved minimal baseline tooling and staged test-only fixture templates under
target/cli-ux/minimal/baseline/ (VirtualScreen parser, PTY helpers, git-object
staging, fixture templates, font/palette constants) but:

- builds a separate fixture viewer under target/cli-ux/minimal/phone/build/ from
  git object 4daa423 only (never the dirty working tree);
- configures a REAL PTY to exactly 48x26 via TIOCSWINSZ (width=48, height=26),
  not an 80-column capture clipped down and without any size spoofing;
- captures healthy and r3-revised Overview frames + PNG screenshots separately;
- preserves the existing 80x24/120x36/160x48 minimal and historical baseline
  artifacts and all runner scripts unchanged; and
- records old-layout truncation/missing evidence honestly instead of inventing
  hidden text.

Invocation:
  python3 scripts/cli_ux_phone_baseline.py
  python3 scripts/cli_ux_phone_baseline.py --verify-only
  python3 scripts/cli_ux_phone_baseline.py --no-build
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import importlib.util
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parent.parent
MINIMAL_BASE = REPO / "target" / "cli-ux" / "minimal" / "baseline"
PHONE_BASE = REPO / "target" / "cli-ux" / "minimal" / "phone"
BUILD = PHONE_BASE / "build"
SRC = BUILD / "src"
BINARY = BUILD / "fixture-viewer"
FRAMES = PHONE_BASE / "frames"
SCREENSHOTS = PHONE_BASE / "screenshots"
MANIFEST = PHONE_BASE / "manifest.json"
STAGED = MINIMAL_BASE / "staged"
HISTORICAL_BASE = REPO / "target" / "cli-ux" / "baseline"

EXPECTED_REVISION = "4daa423d586c19648785c23f5661783b750a5d82"
BASELINE_DASHBOARD_SHA256 = "4304aca76f3205a4ab8fabbd6feb46396b76e522e5a88587a3285ca3689c0abb"
PHONE_SIZE = (48, 26)
CAPTURE_SPECS = [
    ("healthy", 48, 26, 1, "Overview", "overview", "healthy-48x26-overview"),
    ("r3-revised", 48, 26, 1, "Overview", "overview", "r3-revised-48x26-overview"),
]
PRESERVED_ROOTS = [
    (REPO / "target" / "cli-ux" / "minimal" / "baseline", "target/cli-ux/minimal/baseline"),
    (HISTORICAL_BASE, "target/cli-ux/baseline"),
]


def load_minimal_tooling():
    path = MINIMAL_BASE / "scripts" / "capture_baseline.py"
    if not path.is_file():
        raise RuntimeError(f"preserved minimal baseline tooling not found: {path}")
    spec = importlib.util.spec_from_file_location("cli_ux_minimal_capture", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load minimal baseline tooling: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["cli_ux_minimal_capture"] = module
    spec.loader.exec_module(module)
    return module


def snapshot_preserved() -> dict[str, str]:
    cb = load_minimal_tooling()
    snap: dict[str, str] = {}
    for root, rel_root in PRESERVED_ROOTS:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            rel = str(path.relative_to(REPO))
            snap[rel] = cb.sha256_file(path)
    return snap


def git_show_bytes(rel_path: str) -> bytes:
    res = subprocess.run(
        ["git", "show", f"{EXPECTED_REVISION}:{rel_path}"],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"git show {EXPECTED_REVISION}:{rel_path} failed: "
            f"{res.stderr.decode('utf-8', 'replace').strip()}"
        )
    return res.stdout


def stage_and_build(cb, no_build: bool) -> dict[str, Any]:
    if no_build:
        if not BINARY.is_file():
            raise RuntimeError(f"binary missing with --no-build: {BINARY}")
        return {
            "product_source_origin": f"git object {EXPECTED_REVISION} (not working tree)",
            "binary_path": str(BINARY.relative_to(REPO)),
            "binary_sha256": cb.sha256_file(BINARY),
            "staged_source_note": "reused existing phone staged build",
        }

    if not STAGED.is_dir():
        raise RuntimeError(f"existing minimal baseline staged templates missing: {STAGED}")
    if SRC.exists():
        shutil.rmtree(SRC)
    SRC.mkdir(parents=True, exist_ok=True)
    ls = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", EXPECTED_REVISION],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout.splitlines()
    product_names = sorted(n for n in ls if "/" not in n and n.endswith(".blood"))
    if not product_names:
        raise RuntimeError("no product .blood files found at baseline revision")
    product_hashes: dict[str, str] = {}
    staged_hashes: dict[str, str] = {}
    for name in product_names:
        data = git_show_bytes(name)
        product_hashes[name] = cb.sha256_bytes(data)
        if name == "main.blood":
            text = data.decode("utf-8")
            needle = "pub fn main() -> u8 needs {"
            if needle not in text:
                raise RuntimeError("expected product main entry signature not found")
            text = text.replace(needle, "pub fn product_main_unused() -> u8 needs {", 1)
            dst = SRC / "product_main.blood"
            dst.write_text(text, encoding="utf-8")
            staged_hashes["product_main.blood"] = cb.sha256_file(dst)
        else:
            dst = SRC / name
            dst.write_bytes(data)
            staged_hashes[name] = cb.sha256_file(dst)
    if product_hashes.get("dashboard.blood") != BASELINE_DASHBOARD_SHA256:
        raise RuntimeError(
            "staged dashboard.blood hash does not match verified 4daa423 baseline: "
            f"{product_hashes.get('dashboard.blood')}"
        )
    hist_manifest = HISTORICAL_BASE / "manifest.json"
    if hist_manifest.is_file():
        hist = json.loads(hist_manifest.read_text(encoding="utf-8"))
        expected_hashes = hist.get("source_and_build", {}).get("product_source_hashes", {})
        for name, digest in product_hashes.items():
            if expected_hashes.get(name) != digest:
                raise RuntimeError(
                    f"staged {name} hash {digest} does not match historical 4daa423 baseline hash "
                    f"{expected_hashes.get(name)}"
                )
    minimal_manifest = MINIMAL_BASE / "manifest.json"
    if minimal_manifest.is_file():
        mm = json.loads(minimal_manifest.read_text(encoding="utf-8"))
        expected_min = mm.get("source_and_build", {}).get("product_source_hashes", {})
        for name, digest in product_hashes.items():
            if expected_min.get(name) != digest:
                raise RuntimeError(
                    f"staged {name} hash {digest} does not match minimal 4daa423 baseline hash "
                    f"{expected_min.get(name)}"
                )
    for name in ("fixture.blood", "main.blood"):
        template = STAGED / f"{name}.template"
        if not template.is_file():
            raise RuntimeError(f"missing existing minimal staged template: {template}")
        shutil.copy2(template, SRC / name)
        staged_hashes[name] = cb.sha256_file(SRC / name)
    for name, digest in product_hashes.items():
        if name == "main.blood":
            continue
        if staged_hashes.get(name) != digest:
            raise RuntimeError(f"staged product source mismatch for {name}")
    result = subprocess.run(
        ["blood", "build", "-o", str(BINARY)],
        cwd=SRC,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not BINARY.is_file():
        raise RuntimeError(f"blood build failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}")
    worktree_dashboard = REPO / "dashboard.blood"
    worktree_dashboard_sha = cb.sha256_file(worktree_dashboard) if worktree_dashboard.is_file() else None
    return {
        "product_source_origin": f"git object {EXPECTED_REVISION} (not working tree)",
        "product_source_hashes": product_hashes,
        "staged_source_hashes": staged_hashes,
        "staged_product_diff": "main.blood renamed to product_main.blood and public entry symbol renamed to product_main_unused; all rendering/product modules unchanged from git object 4daa423",
        "staged_dashboard_matches_verified_baseline": product_hashes.get("dashboard.blood") == BASELINE_DASHBOARD_SHA256,
        "working_tree_dashboard_sha256": worktree_dashboard_sha,
        "working_tree_dashboard_matches_baseline": worktree_dashboard_sha == BASELINE_DASHBOARD_SHA256,
        "binary_path": str(BINARY.relative_to(REPO)),
        "binary_sha256": cb.sha256_file(BINARY),
        "reused_minimal_tooling": {
            "capture_script": str((MINIMAL_BASE / "scripts" / "capture_baseline.py").relative_to(REPO)),
            "capture_script_sha256": cb.sha256_file(MINIMAL_BASE / "scripts" / "capture_baseline.py"),
            "fixture_template": str((STAGED / "fixture.blood.template").relative_to(REPO)),
            "fixture_template_sha256": cb.sha256_file(STAGED / "fixture.blood.template"),
            "viewer_template": str((STAGED / "main.blood.template").relative_to(REPO)),
            "viewer_template_sha256": cb.sha256_file(STAGED / "main.blood.template"),
            "phone_capture_tool": str(Path(__file__).resolve().relative_to(REPO)),
            "phone_capture_tool_sha256": cb.sha256_file(Path(__file__).resolve()),
        },
        "staged_fixture_source_sha256": cb.sha256_file(SRC / "fixture.blood") if (SRC / "fixture.blood").is_file() else None,
        "staged_viewer_source_sha256": cb.sha256_file(SRC / "main.blood") if (SRC / "main.blood").is_file() else None,
    }


def capture_one(cb, fixture: str, view_num: int, view_title: str, cols: int, rows: int, timeout: float = 6.0, header_token: str | None = None) -> dict[str, Any]:
    header_marker = f"[{view_num} {view_title}]" if header_token is None else header_token
    argv = [
        str(BINARY),
        "--fixture", fixture,
        "--view", str(view_num),
        "--palette", cb.PALETTE_NAME,
    ]
    master, slave = pty.openpty()
    cb.set_winsize(master, cols, rows)
    before_stty = cb.stty_g(slave)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(PHONE_BASE),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": cb.TERM,
        "COLORTERM": cb.COLORTERM,
        "TZ": "UTC",
        "NO_COLOR": "",
    }
    proc = subprocess.Popen(
        argv,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        cwd=str(PHONE_BASE),
        close_fds=True,
        preexec_fn=cb.child_controlling_tty,
    )
    screen = cb.VirtualScreen(cols, rows)
    raw = bytearray()
    deadline = time.monotonic() + timeout
    last_change = time.monotonic()
    last_version = screen.version
    committed = False

    def read_once(wait: float) -> bool:
        nonlocal last_change, last_version
        ready, _, _ = select.select([master], [], [], wait)
        if not ready:
            return False
        try:
            data = os.read(master, 65536)
        except OSError:
            return False
        if not data:
            return False
        raw.extend(data)
        screen.feed(data)
        if screen.version != last_version:
            last_version = screen.version
            last_change = time.monotonic()
        return True

    try:
        while time.monotonic() < deadline:
            read_once(0.05)
            lines = screen.lines()
            header_ok = lines[0].startswith("bloodstat") and header_marker in lines[0]
            footer_ok = any("1-6 views" in line for line in lines[1:])
            if header_ok and footer_ok and time.monotonic() - last_change >= 0.18:
                committed = True
                break
            if proc.poll() is not None and not read_once(0.0):
                break
        if not committed:
            raise RuntimeError(
                f"frame did not settle for fixture={fixture} view={view_num} {cols}x{rows}; "
                f"rc={proc.poll()} screen={screen.lines()!r}"
            )
        quiet_until = time.monotonic() + 0.08
        while time.monotonic() < quiet_until:
            if not read_once(0.02):
                break
        lines = screen.lines()
        styles = [[dataclasses.replace(cell.style) for cell in row] for row in screen.grid]
        cells = [[cell.text for cell in row] for row in screen.grid]
        os.write(master, b"q")
        exit_deadline = time.monotonic() + 3.0
        while proc.poll() is None and time.monotonic() < exit_deadline:
            read_once(0.05)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
            raise RuntimeError(f"fixture viewer did not exit on q for {fixture} {view_num} {cols}x{rows}")
        drain_until = time.monotonic() + 0.2
        while time.monotonic() < drain_until:
            if not read_once(0.03):
                break
        rc = proc.wait(timeout=1.0)
        after_stty = cb.stty_g(slave)
    finally:
        try:
            os.close(master)
        except OSError:
            pass
        try:
            os.close(slave)
        except OSError:
            pass
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass

    frame_text = "\n".join(lines) + "\n"
    frame_bytes = frame_text.encode("utf-8")
    raw_bytes = bytes(raw)
    max_cells = max(cb.display_width(line) for line in lines)
    unsafe_visible = any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for line in lines for ch in line)
    raw_has_controls = any(b in raw_bytes for b in (b"\x07", b"\x7f", b"\xc2\x9b", b"fixture-title"))
    header_row = next(
        (i for i, line in enumerate(lines) if line.startswith("bloodstat") and header_marker in line),
        None,
    )
    footer_row = next((i for i, line in enumerate(lines) if "1-6 views" in line), None)
    bottom_row_blank = (len(lines) == rows) and (lines[-1] == "")
    no_scroll = header_row == 0 and footer_row is not None and footer_row < rows and len(lines) == rows and bottom_row_blank
    return {
        "fixture": fixture,
        "view": view_num,
        "view_title": view_title,
        "cols": cols,
        "rows": rows,
        "lines": lines,
        "cells": cells,
        "styles": styles,
        "frame_text": frame_text,
        "frame_sha256": cb.sha256_bytes(frame_bytes),
        "frame_bytes": len(frame_bytes),
        "max_line_cells": max_cells,
        "within_width": max_cells <= cols,
        "within_height": len(lines) <= rows,
        "screen_rows": len(lines),
        "exact_pty_size": cols == PHONE_SIZE[0] and rows == PHONE_SIZE[1],
        "header_row": header_row,
        "footer_row": footer_row,
        "bottom_row_blank": bottom_row_blank,
        "no_scroll": no_scroll,
        "no_visible_controls": not unsafe_visible,
        "raw_pty_bytes": len(raw_bytes),
        "raw_pty_sha256": cb.sha256_bytes(raw_bytes),
        "raw_pty_no_hostile_controls": not raw_has_controls,
        "exit_code": rc,
        "terminal_restored": after_stty == before_stty,
        "alt_screen_entered": b"\x1b[?1049h" in raw_bytes,
        "alt_screen_left": b"\x1b[?1049l" in raw_bytes,
    }


def screenshot_png(cb, capture: dict[str, Any], out_path: Path) -> dict[str, Any]:
    from PIL import Image, ImageDraw, ImageFont

    cols = capture["cols"]
    rows = capture["rows"]
    margin = 8
    width = cols * cb.CELL_W + 2 * margin
    height = rows * cb.CELL_H + 2 * margin
    img = Image.new("RGB", (width, height), cb.DEFAULT_BG)
    draw = ImageDraw.Draw(img)
    font_reg = ImageFont.truetype(cb.FONT_REGULAR, cb.FONT_SIZE)
    font_bold = ImageFont.truetype(cb.FONT_BOLD, cb.FONT_SIZE)
    cell_text = capture["cells"]
    cell_style = capture["styles"]
    for r in range(rows):
        y = margin + r * cb.CELL_H
        for c in range(cols):
            ch = cell_text[r][c]
            st = cell_style[r][c]
            if st.bg is not None:
                draw.rectangle(
                    [margin + c * cb.CELL_W, y, margin + (c + 1) * cb.CELL_W - 1, y + cb.CELL_H - 1],
                    fill=st.bg,
                )
            if not ch:
                continue
            fg = st.fg if st.fg is not None else cb.DEFAULT_FG
            if st.dim and st.fg is None:
                fg = tuple(int(v * 0.62) for v in fg)
            font = font_bold if st.bold else font_reg
            draw.text((margin + c * cb.CELL_W, y), ch, font=font, fill=fg)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return {
        "path": str(out_path.relative_to(PHONE_BASE)),
        "width_px": width,
        "height_px": height,
        "sha256": cb.sha256_file(out_path),
    }


def truncation_notes() -> dict[str, Any]:
    return {
        "summary": (
            "The real old layout at git 4daa423 rendered in an exact 48x26 PTY respects the 48-column width "
            "by truncating long lines with '...' (no horizontal scroll and no 80-column clipping/spoofing). "
            "The old multi-field desktop baseline therefore leaves some evidence not visible at 48x26; "
            "this is recorded honestly and the phone task accepts 'not visible' rather than inventing hidden text. "
            "No mobile single-column redesign is implemented in this baseline."
        ),
        "no_spoofing": "PTY configured with TIOCSWINSZ cols=48 rows=26; fixture viewer receives width=48 height=26 from Terminal.size; nothing is resized to 80 then clipped.",
        "healthy": {
            "visible_core": "Header, host/uptime, no active findings prefix, CPU, Memory/Disk percentages, Network rates, Disk I/O, Docker totals, Top processes and container count are present within 26 rows.",
            "truncated_or_missing": [
                "Header hostname/frame/window tail is truncated at 'win 5...'.",
                "Attention tail 'evaluated)' is truncated at 'evalua...'.",
                "Memory avail value is truncated at 'avail 9.1Gi...'; swap none is not visible.",
                "Disk free space is truncated at 'free 1...'.",
                "Docker summary tail (hl/unhl details) is truncated after 'hl 8 ...'.",
                "Container health values are truncated at 'health=hea...' on the 48-column rows.",
                "Footer loses '? help  q quit' after 'w wi...'.",
            ],
        },
        "r3-revised": {
            "visible_core": "Attention count, WARN DISK_USAGE_HIGH disk:/ 92.0% >= 80.0%, Disk / 92.0% WARN used 92.0GiB/100.0GiB, CPU 22%, Net rates, Docker stale age 17.0s 5c run 3 exit 2, Containers (5) stale age 17.0s and fixture-zero/fixture-exited-old rows are visible.",
            "truncated_or_missing": [
                "Warning line tail (w=0s/first=3m ago/fresh age 3.0s) is truncated after '>= 80.0% ...'.",
                "Disk free value '8.0GiB' is truncated at 'free...'.",
                "Memory avail value is truncated; swap none is not visible.",
                "Docker summary tail after 'rst 0' is truncated.",
                "Duplicate-prefix container names and container health values are truncated at 48 columns.",
                "Footer loses '? help  q quit' after 'w wi...'.",
                "Valid-zero /mnt/empty and swap none are not visible on this Overview baseline.",
            ],
            "not_visible_allowed": True,
        },
    }


def run_capture(args: argparse.Namespace) -> dict[str, Any]:
    cb = load_minimal_tooling()
    git_rev = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO, stdout=subprocess.PIPE, text=True, check=True
    ).stdout.strip()
    git_diff = subprocess.run(
        ["git", "diff", "--name-only"], cwd=REPO, stdout=subprocess.PIPE, text=True, check=True
    ).stdout.strip()
    if git_rev != EXPECTED_REVISION:
        raise RuntimeError(f"expected revision {EXPECTED_REVISION}, got {git_rev}")
    preserved_before = snapshot_preserved()
    source_info = stage_and_build(cb, args.no_build)

    frames_records: list[dict[str, Any]] = []
    for fixture, cols, rows, view_num, view_title, view_slug, name in CAPTURE_SPECS:
        cap = capture_one(cb, fixture, view_num, view_title, cols, rows)
        if cap["exit_code"] != 0:
            raise RuntimeError(f"nonzero exit for {name}: {cap['exit_code']}")
        if not cap["exact_pty_size"]:
            raise RuntimeError(f"PTY size is not exact 48x26 for {name}")
        if not cap["within_width"] or not cap["within_height"]:
            raise RuntimeError(f"frame bounds exceeded for {name}")
        if not cap["no_scroll"]:
            raise RuntimeError(f"frame did not display without scrolling for {name}")
        if not cap["no_visible_controls"] or not cap["raw_pty_no_hostile_controls"]:
            raise RuntimeError(f"unsafe controls in frame for {name}")
        if not cap["terminal_restored"] or not cap["alt_screen_entered"] or not cap["alt_screen_left"]:
            raise RuntimeError(f"terminal lifecycle not restored for {name}")
        frame_path = FRAMES / fixture / f"{cols}x{rows}" / f"{view_slug}.txt"
        frame_path.parent.mkdir(parents=True, exist_ok=True)
        frame_path.write_text(cap["frame_text"], encoding="utf-8")
        shot_path = SCREENSHOTS / fixture / f"{cols}x{rows}" / f"{view_slug}.png"
        shot = screenshot_png(cb, cap, shot_path)
        rec = {
            "id": name,
            "fixture": fixture,
            "view": view_num,
            "view_title": view_title,
            "view_slug": view_slug,
            "cols": cols,
            "rows": rows,
            "frame_path": str(frame_path.relative_to(PHONE_BASE)),
            "frame_sha256": cap["frame_sha256"],
            "frame_bytes": cap["frame_bytes"],
            "max_line_cells": cap["max_line_cells"],
            "within_width": cap["within_width"],
            "within_height": cap["within_height"],
            "exact_pty_size": cap["exact_pty_size"],
            "screen_rows": cap["screen_rows"],
            "header_row": cap["header_row"],
            "footer_row": cap["footer_row"],
            "bottom_row_blank": cap["bottom_row_blank"],
            "no_scroll": cap["no_scroll"],
            "no_visible_controls": cap["no_visible_controls"],
            "raw_pty_no_hostile_controls": cap["raw_pty_no_hostile_controls"],
            "raw_pty_sha256": cap["raw_pty_sha256"],
            "raw_pty_bytes": cap["raw_pty_bytes"],
            "exit_code": cap["exit_code"],
            "terminal_restored": cap["terminal_restored"],
            "alt_screen_entered": cap["alt_screen_entered"],
            "alt_screen_left": cap["alt_screen_left"],
            "screenshot": shot,
        }
        frames_records.append(rec)
        print(
            f"captured {rec['id']} 48x26 frame_sha256={rec['frame_sha256'][:16]} "
            f"shot_sha256={shot['sha256'][:16]} no_scroll={rec['no_scroll']}",
            flush=True,
        )

    preserved_after = snapshot_preserved()
    if preserved_before != preserved_after:
        changed = sorted(set(preserved_before) ^ set(preserved_after))
        raise RuntimeError(f"preserved 80x24 artifacts changed during capture: {changed}")
    manifest = {
        "schema_version": 1,
        "artifact_type": "cli-ux-01-phone-baseline-48x26-automated",
        "release_claim": False,
        "evidence_private": True,
        "repository": "bloodstat",
        "revision": git_rev,
        "task": "mobile-first 48x26 phone prerequisite baseline: independent real-PTY healthy + revised R3 Overview frames from git 4daa423 for matched human phone timing",
        "captured_at_unix": time.time(),
        "captured_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "capture_method": (
            "real Linux PTY (pty.openpty, termios/TIOCSWINSZ cols=48 rows=26, child controlling tty, stty -g restore check) "
            "running a separate phone fixture-viewer built under target/cli-ux/minimal/phone/build from verified git object "
            "4daa423 product modules (never dirty working tree) plus preserved minimal-baseline staged test-only fixture/viewer "
            "templates; visible 48x26 grid parsed from raw ANSI output; PNG screenshots rendered from captured grid cells/SGR"
        ),
        "capture_command": "python3 scripts/cli_ux_phone_baseline.py",
        "phone_terminal": {
            "cols": PHONE_SIZE[0],
            "rows": PHONE_SIZE[1],
            "orientation": "portrait",
            "primary_mobile_target": True,
            "exact_size_configured": "TIOCSWINSZ 48 cols x 26 rows; viewer asked for width=48 height=26 via Terminal.size; no 80-col clipping",
        },
        "fixture_source_path": "target/cli-ux/minimal/baseline/staged/fixture.blood.template (preserved existing minimal baseline tooling)",
        "fixture": cb.fixture_metadata(),
        "terminal": {
            "term": cb.TERM,
            "colorterm": cb.COLORTERM,
            "palette_setting": cb.PALETTE_NAME,
            "palette_source": "viewer --palette truecolor (explicit deterministic palette, matching Terminal detection under COLORTERM=truecolor)",
            "default_foreground": "#e6e6e6",
            "default_background": "#101216",
            "semantic_colors_from_renderer": {
                "brand": "#dc143c",
                "brand_bold": True,
                "critical": "#dc3232",
                "warning": "#e6a01e",
                "ok": "#2ea043",
            },
            "font_regular_path": cb.FONT_REGULAR,
            "font_bold_path": cb.FONT_BOLD,
            "font_size_px": cb.FONT_SIZE,
            "screenshot_cell_px": {"width": cb.CELL_W, "height": cb.CELL_H},
            "screenshot_method": "Pillow raster of captured 2D PTY grid with captured SGR fg/bg/bold/dim styles",
            "phone_pty_cells_px": {
                "width": PHONE_SIZE[0] * cb.CELL_W,
                "height": PHONE_SIZE[1] * cb.CELL_H,
            },
        },
        "fixture_time": {
            "captured_ns": cb.FIXTURE_NOW_NS,
            "captured_utc": cb.FIXTURE_NOW_ISO,
            "window_ns": 300_000_000_000,
            "window_label": "5m",
            "frame_counter": 1,
        },
        "source_and_build": source_info,
        "git_diff_name_only": git_diff,
        "dirty_worktree_preserved": True,
        "preserved_80x24_roots": [rel for _, rel in PRESERVED_ROOTS],
        "preserved_80x24_artifacts_sha256": preserved_after,
        "preserved_80x24_unchanged": preserved_before == preserved_after,
        "baseline_truncation": truncation_notes(),
        "counts": {
            "healthy_phone_frames": 1,
            "r3_revised_phone_frames": 1,
            "total_frames": len(frames_records),
            "screenshots": len(frames_records),
        },
        "frames": frames_records,
        "limits": [
            "Independent 48x26 phone baseline evidence only; not release evidence and not a replacement for desktop 80x24/120x36/160x48 benchmark, V1/V2/V3 or acceptance_pty tests.",
            "Captured baseline layout at 4daa423 is the OLD layout intentionally; the accepted mobile single-column redesign is NOT implemented in these frames.",
            "The old layout truncates some long lines at 48 columns with '...' (honestly documented in baseline_truncation); hidden/truncated text is not fabricated and the human task allows 'not visible'.",
            "Phone human timing/answers are NOT recorded by this script; run target/cli-ux/minimal/phone/task.py locally with a real human participant and store notes privately.",
            "Screenshots are PNG rasters of the captured PTY visible cells and SGR colors using Liberation Mono 18px; actual terminal font/rendering can differ slightly.",
            "Staged scratch copy lives in the isolated phone build/src nested package; product modules are extracted from git object 4daa423, never the dirty working tree; existing minimal/historical 80x24 artifacts and runner scripts are preserved byte-for-byte.",
            "Fixture uses frozen synthetic sanitized names/values and a fixed clock (2026-12-29T12:00:00Z); no host state, network, or collectors are read.",
        ],
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote manifest {MANIFEST.relative_to(REPO)} with {len(frames_records)} frames")
    return manifest


def verify_manifest() -> int:
    cb = load_minimal_tooling()
    if not MANIFEST.is_file():
        print(f"FAIL manifest missing: {MANIFEST}")
        return 1
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    errors: list[str] = []
    if manifest.get("artifact_type") != "cli-ux-01-phone-baseline-48x26-automated":
        errors.append(f"artifact_type mismatch: {manifest.get('artifact_type')}")
    if manifest.get("revision") != EXPECTED_REVISION:
        errors.append(f"revision mismatch: {manifest.get('revision')}")
    git_rev = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO, stdout=subprocess.PIPE, text=True, check=True
    ).stdout.strip()
    if git_rev != EXPECTED_REVISION:
        errors.append(f"HEAD mismatch: {git_rev}")
    src = manifest.get("source_and_build", {})
    if src.get("product_source_hashes", {}).get("dashboard.blood") != BASELINE_DASHBOARD_SHA256:
        errors.append("staged dashboard.blood does not match verified 4daa423 baseline hash")
    if src.get("product_source_origin") != f"git object {EXPECTED_REVISION} (not working tree)":
        errors.append("product source origin is not verified git object 4daa423")
    # Current preserved 80x24 artifacts must still match recorded snapshots.
    expected_preserved = manifest.get("preserved_80x24_artifacts_sha256", {})
    current_preserved = snapshot_preserved()
    if not manifest.get("preserved_80x24_unchanged"):
        errors.append("manifest reports preserved 80x24 artifacts changed during capture")
    if current_preserved != expected_preserved:
        missing = sorted(set(expected_preserved) - set(current_preserved))
        added = sorted(set(current_preserved) - set(expected_preserved))
        changed = sorted(
            k for k in set(expected_preserved) & set(current_preserved)
            if expected_preserved[k] != current_preserved[k]
        )
        errors.append(
            f"preserved 80x24 artifacts differ from manifest (missing={missing[:3]}, added={added[:3]}, changed={changed[:3]})"
        )
    phone_term = manifest.get("phone_terminal", {})
    if phone_term.get("cols") != 48 or phone_term.get("rows") != 26:
        errors.append("phone_terminal is not 48x26")
    frames = manifest.get("frames", [])
    if len(frames) != 2:
        errors.append(f"expected 2 phone frames, got {len(frames)}")
    by_id = {rec["id"]: rec for rec in frames}
    expected_ids = {spec[6] for spec in CAPTURE_SPECS}
    if set(by_id) != expected_ids:
        errors.append(f"frame ids differ: {sorted(set(by_id) ^ expected_ids)}")
    for rec in frames:
        fp = PHONE_BASE / rec["frame_path"]
        if not fp.is_file():
            errors.append(f"missing frame file {fp}")
            continue
        data = fp.read_bytes()
        if cb.sha256_bytes(data) != rec["frame_sha256"]:
            errors.append(f"frame hash mismatch {rec['frame_path']}")
        text = data.decode("utf-8")
        lines = text.splitlines()
        if len(lines) != 26:
            errors.append(f"expected 26 frame rows in {rec['frame_path']}, got {len(lines)}")
        if any(cb.display_width(line) > 48 for line in lines):
            errors.append(f"width exceeded 48 in {rec['frame_path']}")
        if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for line in lines for ch in line):
            errors.append(f"visible control char in {rec['frame_path']}")
        if any(marker in text for marker in ("fixture-title", "\x07", "\x1b")):
            errors.append(f"hostile marker leaked into {rec['frame_path']}")
        if rec.get("cols") != 48 or rec.get("rows") != 26:
            errors.append(f"{rec['id']} dimensions are not 48x26")
        if not rec.get("exact_pty_size"):
            errors.append(f"{rec['id']} exact_pty_size false")
        if not rec.get("no_scroll"):
            errors.append(f"{rec['id']} no_scroll false")
        if rec.get("header_row") != 0:
            errors.append(f"{rec['id']} header row is not 0 (possible scroll)")
        if not rec.get("bottom_row_blank"):
            errors.append(f"{rec['id']} bottom row not visible/blank")
        shot = rec.get("screenshot", {})
        sp = PHONE_BASE / shot.get("path", "")
        if not sp.is_file():
            errors.append(f"missing screenshot {sp}")
        elif cb.sha256_file(sp) != shot.get("sha256"):
            errors.append(f"screenshot hash mismatch {sp}")
        for flag in (
            "within_width", "within_height", "no_visible_controls", "raw_pty_no_hostile_controls",
            "terminal_restored", "alt_screen_entered", "alt_screen_left",
        ):
            if not rec.get(flag):
                errors.append(f"{rec['id']} flag {flag} false")
        if rec.get("exit_code") != 0:
            errors.append(f"{rec['id']} nonzero exit")
    healthy = by_id.get("healthy-48x26-overview")
    if healthy:
        healthy_text = (PHONE_BASE / healthy["frame_path"]).read_text(encoding="utf-8")
        required = [
            "bloodstat  [1 Overview]  LIVE  frame 1  win 5...",
            "Host fixture-lab-host up 14d 0h 0m",
            "Attention: no active findings (7 rules evalua...",
            ">CPU 12.0% OK 4 cores load 0.60/0.45/0.30",
            " Mem 43.0% OK used 6.9GiB/16.0GiB avail 9.1Gi...",
            " Disk / 28.0% OK used 56.0GiB/200.0GiB free 1...",
            " Net rx 1.2MiB/s tx 384.0KiB/s (excl loopback)",
            " Disk I/O 2 dev r 2.0KiB/s w 1.0KiB/s",
            " Docker ok age 0s 9c run 8 exit 1 rst 0 hl 8 ...",
            "Top processes (4)  ok age 0s",
            "Containers (9)  ok age 0s",
            "1-6 views  Tab focus  Enter open  p:off  w wi...",
        ]
        for token in required:
            if token not in healthy_text:
                errors.append(f"healthy phone frame missing visible token: {token!r}")
        for forbidden in ("WARN", "CRIT", "stale", "unavailable", "disabled", "DISK_USAGE_HIGH"):
            if forbidden in healthy_text:
                errors.append(f"healthy phone frame unexpectedly contains {forbidden!r}")
    r3 = by_id.get("r3-revised-48x26-overview")
    if r3:
        r3_text = (PHONE_BASE / r3["frame_path"]).read_text(encoding="utf-8")
        required = [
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
        for token in required:
            if token not in r3_text:
                errors.append(f"r3-revised phone frame missing visible token: {token!r}")
        # Honest truncation check: hidden desktop-only details must not be invented.
        for hidden in ("fresh age 3.0s", "free 8.0GiB", "swap none", "q quit"):
            if hidden in r3_text:
                errors.append(f"r3-revised phone frame unexpectedly contains truncated detail {hidden!r}")
        trunc = manifest.get("baseline_truncation", {})
        if not trunc.get("r3-revised", {}).get("not_visible_allowed"):
            errors.append("manifest does not record that 'not visible' is allowed for truncated phone baseline evidence")
    if errors:
        print("FAIL phone verify:")
        for e in errors:
            print(" -", e)
        return 1
    print(
        "PASS phone verify: healthy + revised R3 real-PTY 48x26 frames, 2 frames/2 screenshots, "
        "exact 48x26 size/no_scroll/bottom-row/bounds/controls/lifecycle/tokens/truncation OK; "
        f"staged dashboard.blood={BASELINE_DASHBOARD_SHA256[:12]} from git 4daa423 (not dirty worktree); "
        "preserved 80x24 minimal + historical artifacts unchanged"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--verify-only", action="store_true", help="verify existing phone manifest/artifacts without recapturing")
    parser.add_argument("--no-build", action="store_true", help="reuse existing phone build/fixture-viewer during capture")
    args = parser.parse_args()
    if args.verify_only:
        return verify_manifest()
    try:
        run_capture(args)
    except Exception as exc:
        print(f"FAIL phone capture: {exc}", file=sys.stderr)
        return 1
    return verify_manifest()


if __name__ == "__main__":
    raise SystemExit(main())
