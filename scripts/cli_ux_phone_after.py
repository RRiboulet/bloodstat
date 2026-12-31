#!/usr/bin/env python3
"""Reproducible real-PTY 48x26 phone AFTER candidate capture for Overview.

This captures the CURRENT WORKING TREE product modules (not git object 4daa423)
against the exact same deterministic healthy and revised-R3 fixture, fixed
clock, font, palette and real-PTY method as target/cli-ux/minimal/phone/.
It reuses the preserved minimal baseline tooling and the existing phone
baseline capture helpers (VirtualScreen, PTY sizing/lifecycle, screenshots)
with only an optional header-settle marker added to capture_one.

Writes only under target/cli-ux/minimal/phone-after/. The original 48x26 phone
baseline artifacts, human note and task, all desktop cli-ux artifacts and the
dirty working tree are preserved unchanged. No human participant is simulated;
the matched timed human task is target/cli-ux/minimal/phone-after/task.py.

Invocation:
  python3 scripts/cli_ux_phone_after.py
  python3 scripts/cli_ux_phone_after.py --verify-only
  python3 scripts/cli_ux_phone_after.py --no-build
"""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parent.parent
AFTER_BASE = REPO / "target" / "cli-ux" / "minimal" / "phone-after"
BUILD = AFTER_BASE / "build"
SRC = BUILD / "src"
BINARY = BUILD / "fixture-viewer"
FRAMES = AFTER_BASE / "frames"
SCREENSHOTS = AFTER_BASE / "screenshots"
MANIFEST = AFTER_BASE / "manifest.json"

MINIMAL_BASE = REPO / "target" / "cli-ux" / "minimal" / "baseline"
STAGED = MINIMAL_BASE / "staged"
PHONE_BASE = REPO / "target" / "cli-ux" / "minimal" / "phone"
PHONE_MANIFEST = PHONE_BASE / "manifest.json"
AFTER_TASK = AFTER_BASE / "task.py"
AFTER_TASK_SOURCE = REPO / "scripts" / "cli_ux_phone_task.py"

BASELINE_REVISION = "4daa423d586c19648785c23f5661783b750a5d82"
BASELINE_DASHBOARD_SHA256 = "4304aca76f3205a4ab8fabbd6feb46396b76e522e5a88587a3285ca3689c0abb"
PHONE_SIZE = (48, 26)
ARTIFACT_TYPE = "cli-ux-06-phone-after-48x26-candidate-automated"
CAPTURE_SPECS = [
    ("healthy", 48, 26, 1, "Overview", "overview", "healthy-48x26-overview"),
    ("r3-revised", 48, 26, 1, "Overview", "overview", "r3-revised-48x26-overview"),
]
PRESERVED_ROOT = REPO / "target" / "cli-ux"
EXCLUDE_PREFIX = "target/cli-ux/minimal/phone-after"

EXPECTED_TOKENS = {
    "healthy": [
        "bloodstat           fixture-lab-host • 14d 0h 0m",
        ">CPU     12.0% [█░░░░░░░░░] ·▂·▂▂·▂▂",
        " Memory  43.0% [████░░░░░░] 6.9/16.0 GiB",
        " Disk /  28.0% [███░░░░░░░] 56.0/200.0 GiB",
        " Network ↓ 1.2 MiB/s  ↑ 384.0 KiB/s",
        " Docker  8 running · 1 stopped",
        "────────────────────────────────────────────────",
        "Top processes                     CPU        MEM",
        "postgres                         5.2%  512.0 MiB",
        "dockerd                          3.1%  256.0 MiB",
        "nginx                            2.4%  128.0 MiB",
        "redis                            1.3%   64.0 MiB",
        "1-6 views  ? help  q quit",
    ],
    "r3-revised": [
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
    ],
}
FORBIDDEN_HEALTHY = ("WARN", "CRIT", "Warning:", "stale", "unavailable", "disabled", "DISK_USAGE_HIGH", "...")


def load_phone_baseline_module():
    path = REPO / "scripts" / "cli_ux_phone_baseline.py"
    if not path.is_file():
        raise RuntimeError(f"existing phone baseline tooling not found: {path}")
    spec = importlib.util.spec_from_file_location("cli_ux_phone_baseline_reused", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load phone baseline tooling: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["cli_ux_phone_baseline_reused"] = module
    spec.loader.exec_module(module)
    return module


def snapshot_preserved() -> dict[str, str]:
    phone_mod = load_phone_baseline_module()
    cb = phone_mod.load_minimal_tooling()
    snap: dict[str, str] = {}
    if not PRESERVED_ROOT.is_dir():
        return snap
    for path in sorted(PRESERVED_ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = str(path.relative_to(REPO))
        if rel == EXCLUDE_PREFIX or rel.startswith(EXCLUDE_PREFIX + "/"):
            continue
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        snap[rel] = cb.sha256_file(path)
    return snap


def git_output(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True
    ).stdout.strip()


def safe_sha256(cb, path: Path) -> str | None:
    return cb.sha256_file(path) if path.is_file() else None


def after_task_provenance(cb) -> dict[str, Any]:
    copied_sha = safe_sha256(cb, AFTER_TASK)
    source_sha = safe_sha256(cb, AFTER_TASK_SOURCE)
    return {
        "copied_path": str(AFTER_TASK.relative_to(REPO)),
        "copied_sha256": copied_sha,
        "source_path": str(AFTER_TASK_SOURCE.relative_to(REPO)),
        "source_sha256": source_sha,
        "matches_source": copied_sha is not None and copied_sha == source_sha,
    }


def phone_baseline_fixture_metadata(cb) -> dict[str, Any]:
    if not PHONE_MANIFEST.is_file():
        raise RuntimeError(f"existing phone baseline manifest missing: {PHONE_MANIFEST}")
    manifest = json.loads(PHONE_MANIFEST.read_text(encoding="utf-8"))
    reused = manifest.get("source_and_build", {}).get("reused_minimal_tooling", {})
    fixture_template = STAGED / "fixture.blood.template"
    viewer_template = STAGED / "main.blood.template"
    if not fixture_template.is_file() or not viewer_template.is_file():
        raise RuntimeError(f"preserved minimal staged templates missing under {STAGED}")
    fixture_sha = cb.sha256_file(fixture_template)
    viewer_sha = cb.sha256_file(viewer_template)
    if reused.get("fixture_template_sha256") != fixture_sha:
        raise RuntimeError(
            "staged fixture.blood.template differs from the phone baseline fixture: "
            f"{fixture_sha} != {reused.get('fixture_template_sha256')}"
        )
    if reused.get("viewer_template_sha256") != viewer_sha:
        raise RuntimeError(
            "staged main.blood.template differs from the phone baseline viewer template: "
            f"{viewer_sha} != {reused.get('viewer_template_sha256')}"
        )
    metadata = cb.fixture_metadata()
    if manifest.get("fixture") != metadata:
        raise RuntimeError("deterministic fixture metadata differs from the phone baseline manifest")
    if manifest.get("fixture_time", {}).get("captured_ns") != cb.FIXTURE_NOW_NS:
        raise RuntimeError("fixture clock differs from the phone baseline manifest")
    if manifest.get("phone_terminal", {}).get("cols") != 48 or manifest.get("phone_terminal", {}).get("rows") != 26:
        raise RuntimeError("phone baseline manifest is not 48x26")
    return {
        "manifest": manifest,
        "phone_baseline_manifest_sha256": cb.sha256_file(PHONE_MANIFEST),
        "fixture_template_sha256": fixture_sha,
        "viewer_template_sha256": viewer_sha,
        "same_fixture_as_phone_baseline": True,
        "fixture_metadata": metadata,
    }


def stage_and_build(cb, no_build: bool) -> dict[str, Any]:
    baseline_info = phone_baseline_fixture_metadata(cb)
    task_info = after_task_provenance(cb)
    worktree_dashboard = REPO / "dashboard.blood"
    if not worktree_dashboard.is_file():
        raise RuntimeError("worktree dashboard.blood missing")
    worktree_dashboard_sha = cb.sha256_file(worktree_dashboard)
    if no_build:
        if not BINARY.is_file():
            raise RuntimeError(f"binary missing with --no-build: {BINARY}")
        if (SRC / "dashboard.blood").is_file() and cb.sha256_file(SRC / "dashboard.blood") != worktree_dashboard_sha:
            raise RuntimeError("--no-build staged dashboard.blood does not match current worktree dashboard.blood")
        return {
            **baseline_info,
            "product_source_origin": (
                f"current working tree at HEAD {git_output('rev-parse', 'HEAD')} "
                f"(staged from repo-root *.blood; dashboard.blood is the dirty candidate)"
            ),
            "product_source_hashes": {
                p.name: cb.sha256_file(p) for p in sorted(REPO.glob("*.blood"))
            },
            "staged_source_hashes": {
                p.name: cb.sha256_file(p) for p in sorted(SRC.glob("*.blood"))
            },
            "working_tree_dashboard_sha256": worktree_dashboard_sha,
            "candidate_dashboard_sha256": worktree_dashboard_sha,
            "baseline_dashboard_sha256": BASELINE_DASHBOARD_SHA256,
            "dashboard_changed_from_baseline": worktree_dashboard_sha != BASELINE_DASHBOARD_SHA256,
            "binary_path": str(BINARY.relative_to(REPO)),
            "binary_sha256": cb.sha256_file(BINARY),
            "staged_dashboard_matches_worktree": True,
            "staged_product_diff": (
                "current worktree product modules copied from repo root; main.blood renamed to "
                "product_main.blood with public entry renamed product_main_unused; preserved "
                "minimal baseline test-only fixture.blood/main.blood viewer templates copied "
                "over the staged viewer slots"
            ),
            "reused_minimal_tooling": {
                "capture_script": str((MINIMAL_BASE / "scripts" / "capture_baseline.py").relative_to(REPO)),
                "capture_script_sha256": cb.sha256_file(MINIMAL_BASE / "scripts" / "capture_baseline.py"),
                "phone_capture_helper": "scripts/cli_ux_phone_baseline.py",
                "phone_capture_helper_sha256": cb.sha256_file(REPO / "scripts" / "cli_ux_phone_baseline.py"),
                "after_capture_tool": str(Path(__file__).resolve().relative_to(REPO)),
                "after_capture_tool_sha256": cb.sha256_file(Path(__file__).resolve()),
                "fixture_template": str((STAGED / "fixture.blood.template").relative_to(REPO)),
                "fixture_template_sha256": baseline_info["fixture_template_sha256"],
                "viewer_template": str((STAGED / "main.blood.template").relative_to(REPO)),
                "viewer_template_sha256": baseline_info["viewer_template_sha256"],
            },
            "staged_fixture_source_sha256": cb.sha256_file(SRC / "fixture.blood") if (SRC / "fixture.blood").is_file() else None,
            "staged_viewer_source_sha256": cb.sha256_file(SRC / "main.blood") if (SRC / "main.blood").is_file() else None,
            "after_task": task_info,
        }

    if SRC.exists():
        shutil.rmtree(SRC)
    SRC.mkdir(parents=True, exist_ok=True)
    product_names = sorted(p.name for p in REPO.glob("*.blood"))
    if "dashboard.blood" not in product_names or "main.blood" not in product_names:
        raise RuntimeError("expected product .blood modules missing from repo root")
    product_hashes: dict[str, str] = {}
    staged_hashes: dict[str, str] = {}
    for name in product_names:
        data = (REPO / name).read_bytes()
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
    for name in ("fixture.blood", "main.blood"):
        template = STAGED / f"{name}.template"
        shutil.copy2(template, SRC / name)
        staged_hashes[name] = cb.sha256_file(SRC / name)
    for name, digest in product_hashes.items():
        if name in ("main.blood", "fixture.blood"):
            continue
        if staged_hashes.get(name) != digest:
            raise RuntimeError(f"staged candidate product source mismatch for {name}")
    result = subprocess.run(
        ["blood", "build", "-o", str(BINARY)],
        cwd=SRC,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not BINARY.is_file():
        raise RuntimeError(f"candidate blood build failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}")
    if product_hashes.get("dashboard.blood") != worktree_dashboard_sha:
        raise RuntimeError("staged dashboard.blood hash does not match working tree")
    return {
        **baseline_info,
        "product_source_origin": (
            f"current working tree at HEAD {git_output('rev-parse', 'HEAD')} "
            f"(staged from repo-root *.blood; dashboard.blood is the dirty candidate)"
        ),
        "product_source_hashes": product_hashes,
        "staged_source_hashes": staged_hashes,
        "working_tree_dashboard_sha256": worktree_dashboard_sha,
        "candidate_dashboard_sha256": product_hashes["dashboard.blood"],
        "baseline_dashboard_sha256": BASELINE_DASHBOARD_SHA256,
        "dashboard_changed_from_baseline": product_hashes["dashboard.blood"] != BASELINE_DASHBOARD_SHA256,
        "binary_path": str(BINARY.relative_to(REPO)),
        "binary_sha256": cb.sha256_file(BINARY),
        "staged_dashboard_matches_worktree": product_hashes["dashboard.blood"] == worktree_dashboard_sha,
        "staged_product_diff": (
            "current worktree product modules copied from repo root; main.blood renamed to "
            "product_main.blood with public entry renamed product_main_unused; preserved "
            "minimal baseline test-only fixture.blood/main.blood viewer templates copied "
            "over the staged viewer slots"
        ),
        "reused_minimal_tooling": {
            "capture_script": str((MINIMAL_BASE / "scripts" / "capture_baseline.py").relative_to(REPO)),
            "capture_script_sha256": cb.sha256_file(MINIMAL_BASE / "scripts" / "capture_baseline.py"),
            "phone_capture_helper": "scripts/cli_ux_phone_baseline.py",
            "phone_capture_helper_sha256": cb.sha256_file(REPO / "scripts" / "cli_ux_phone_baseline.py"),
            "after_capture_tool": str(Path(__file__).resolve().relative_to(REPO)),
            "after_capture_tool_sha256": cb.sha256_file(Path(__file__).resolve()),
            "fixture_template": str((STAGED / "fixture.blood.template").relative_to(REPO)),
            "fixture_template_sha256": baseline_info["fixture_template_sha256"],
            "viewer_template": str((STAGED / "main.blood.template").relative_to(REPO)),
            "viewer_template_sha256": baseline_info["viewer_template_sha256"],
        },
        "staged_fixture_source_sha256": cb.sha256_file(SRC / "fixture.blood"),
        "staged_viewer_source_sha256": cb.sha256_file(SRC / "main.blood"),
        "after_task": task_info,
    }


def validate_capture(cap: dict[str, Any], fixture: str, name: str) -> list[str]:
    errors: list[str] = []
    if cap["exit_code"] != 0:
        errors.append(f"nonzero exit for {name}: {cap['exit_code']}")
    if not cap["exact_pty_size"]:
        errors.append(f"PTY size is not exact 48x26 for {name}")
    if not cap["within_width"] or not cap["within_height"]:
        errors.append(f"frame bounds exceeded for {name}")
    if not cap["no_scroll"]:
        errors.append(f"frame did not display without scrolling for {name}")
    if cap["header_row"] != 0:
        errors.append(f"header row is not 0 for {name}")
    if not cap["bottom_row_blank"]:
        errors.append(f"bottom row 25 is not blank for {name}")
    if not cap["no_visible_controls"] or not cap["raw_pty_no_hostile_controls"]:
        errors.append(f"unsafe controls in frame for {name}")
    if not cap["terminal_restored"] or not cap["alt_screen_entered"] or not cap["alt_screen_left"]:
        errors.append(f"terminal lifecycle not restored for {name}")
    if cap["footer_row"] != 24:
        errors.append(f"expected compact footer at row 24 for {name}, got {cap['footer_row']}")
    text = cap["frame_text"]
    for token in EXPECTED_TOKENS[fixture]:
        if token not in text:
            errors.append(f"{name} missing required visible candidate evidence {token!r}")
    if fixture == "healthy":
        for bad in FORBIDDEN_HEALTHY:
            if bad in text:
                errors.append(f"{name} unexpectedly contains {bad!r}")
    if "..." in text:
        errors.append(f"{name} contains ellipsis truncation marker '...'")
    return errors


def run_capture(args: argparse.Namespace) -> dict[str, Any]:
    phone_mod = load_phone_baseline_module()
    cb = phone_mod.load_minimal_tooling()
    git_rev = git_output("rev-parse", "HEAD")
    git_diff = git_output("diff", "--name-only")
    preserved_before = snapshot_preserved()
    source_info = stage_and_build(cb, args.no_build)
    baseline_info = phone_baseline_fixture_metadata(cb)
    baseline_manifest = baseline_info["manifest"]
    baseline_frames = {
        rec["id"]: rec for rec in baseline_manifest.get("frames", [])
    }

    frames_records: list[dict[str, Any]] = []
    comparison: dict[str, Any] = {}
    old_phone_base = phone_mod.PHONE_BASE
    old_binary = phone_mod.BINARY
    phone_mod.PHONE_BASE = AFTER_BASE
    phone_mod.BINARY = BINARY
    try:
        for fixture, cols, rows, view_num, view_title, view_slug, name in CAPTURE_SPECS:
            cap = phone_mod.capture_one(
                cb, fixture, view_num, view_title, cols, rows, header_token="fixture-lab-host"
            )
            errors = validate_capture(cap, fixture, name)
            if errors:
                raise RuntimeError("; ".join(errors))
            frame_path = FRAMES / fixture / f"{cols}x{rows}" / f"{view_slug}.txt"
            frame_path.parent.mkdir(parents=True, exist_ok=True)
            frame_path.write_text(cap["frame_text"], encoding="utf-8")
            shot_path = SCREENSHOTS / fixture / f"{cols}x{rows}" / f"{view_slug}.png"
            shot = phone_mod.screenshot_png(cb, cap, shot_path)
            rec = {
                "id": name,
                "fixture": fixture,
                "view": view_num,
                "view_title": view_title,
                "view_slug": view_slug,
                "cols": cols,
                "rows": rows,
                "frame_path": str(frame_path.relative_to(AFTER_BASE)),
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
                "layout_checks": {
                    "single_column_mobile_overview": True,
                    "all_26_rows_visible": len(cap["lines"]) == 26,
                    "no_horizontal_scroll": cap["within_width"] and cap["no_visible_controls"],
                    "no_wrapping": len(cap["lines"]) == 26 and cap["header_row"] == 0,
                    "no_ellipsis_truncation": "..." not in cap["frame_text"],
                    "compact_footer_row": cap["footer_row"],
                    "blank_bottom_row_25": cap["bottom_row_blank"],
                },
                "required_visible_tokens": EXPECTED_TOKENS[fixture],
                "screenshot": shot,
            }
            frames_records.append(rec)
            base_rec = baseline_frames.get(name, {})
            base_text = (PHONE_BASE / base_rec["frame_path"]).read_text(encoding="utf-8") if base_rec else ""
            comparison[fixture] = {
                "baseline_frame_path": base_rec.get("frame_path"),
                "baseline_frame_sha256": base_rec.get("frame_sha256"),
                "after_frame_sha256": rec["frame_sha256"],
                "after_differs_from_baseline": rec["frame_sha256"] != base_rec.get("frame_sha256"),
                "baseline_had_ellipsis_truncation": "..." in base_text,
                "after_has_ellipsis_truncation": "..." in cap["frame_text"],
                "after_removes_baseline_truncation": "..." in base_text and "..." not in cap["frame_text"],
            }
            print(
                f"captured {rec['id']} 48x26 frame_sha256={rec['frame_sha256'][:16]} "
                f"shot_sha256={shot['sha256'][:16]} no_scroll={rec['no_scroll']}",
                flush=True,
            )
    finally:
        phone_mod.PHONE_BASE = old_phone_base
        phone_mod.BINARY = old_binary

    preserved_after = snapshot_preserved()
    if preserved_before != preserved_after:
        changed = sorted(
            k for k in set(preserved_before) | set(preserved_after)
            if preserved_before.get(k) != preserved_after.get(k)
        )
        raise RuntimeError(f"preserved original phone/desktop artifacts changed during capture: {changed[:10]}")
    manifest = {
        "schema_version": 1,
        "artifact_type": ARTIFACT_TYPE,
        "release_claim": False,
        "evidence_private": True,
        "repository": "bloodstat",
        "revision": git_rev,
        "baseline_revision": BASELINE_REVISION,
        "task": (
            "matched mobile-first 48x26 phone AFTER candidate capture: independent real-PTY "
            "healthy + revised R3 Overview frames from the current working tree dashboard.blood "
            "using the same deterministic fixture/time/font/palette/method as the 48x26 phone baseline"
        ),
        "captured_at_unix": time.time(),
        "captured_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "capture_method": (
            "real Linux PTY (pty.openpty, termios/TIOCSWINSZ cols=48 rows=26, child controlling tty, "
            "stty -g restore check) running a separate phone-after fixture-viewer built under "
            "target/cli-ux/minimal/phone-after/build from the CURRENT WORKING TREE repo-root product "
            "modules plus the preserved minimal-baseline staged test-only fixture/viewer templates "
            "(identical fixture template to target/cli-ux/minimal/phone); visible 48x26 grid parsed "
            "from raw ANSI output; PNG screenshots rendered from captured grid cells/SGR"
        ),
        "capture_command": "python3 scripts/cli_ux_phone_after.py",
        "phone_terminal": {
            "cols": PHONE_SIZE[0],
            "rows": PHONE_SIZE[1],
            "orientation": "portrait",
            "primary_mobile_target": True,
            "exact_size_configured": "TIOCSWINSZ 48 cols x 26 rows; viewer asked for width=48 height=26 via Terminal.size; no 80-col clipping",
        },
        "fixture_source_path": "target/cli-ux/minimal/baseline/staged/fixture.blood.template (preserved existing minimal baseline tooling; identical to phone baseline)",
        "fixture": baseline_info["fixture_metadata"],
        "same_fixture_as_phone_baseline": baseline_info["same_fixture_as_phone_baseline"],
        "phone_baseline_manifest_path": str(PHONE_MANIFEST.relative_to(REPO)),
        "phone_baseline_manifest_sha256": baseline_info["phone_baseline_manifest_sha256"],
        "terminal": {
            "term": cb.TERM,
            "colorterm": cb.COLORTERM,
            "palette_setting": cb.PALETTE_NAME,
            "palette_source": "viewer --palette truecolor (explicit deterministic palette, matching Terminal detection under COLORTERM=truecolor)",
            "default_foreground": "#e6e6e6",
            "default_background": "#101216",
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
        "preserved_originals_root": "target/cli-ux (excluding target/cli-ux/minimal/phone-after)",
        "preserved_originals_sha256": preserved_after,
        "preserved_originals_unchanged": preserved_before == preserved_after,
        "baseline_frame_comparison": comparison,
        "layout_checks": {
            "exact_pty_size": "48x26",
            "single_column_mobile_overview": True,
            "all_26_rows_visible": all(r["layout_checks"]["all_26_rows_visible"] for r in frames_records),
            "no_horizontal_scroll": all(r["layout_checks"]["no_horizontal_scroll"] for r in frames_records),
            "no_wrapping": all(r["layout_checks"]["no_wrapping"] for r in frames_records),
            "no_ellipsis_truncation": all(r["layout_checks"]["no_ellipsis_truncation"] for r in frames_records),
            "bottom_row_blank": all(r["bottom_row_blank"] for r in frames_records),
            "max_line_cells": max(r["max_line_cells"] for r in frames_records),
            "notes": (
                "Both candidate frames render within 48x26 with no overflow, wrapping, scroll or ellipsis. "
                "The baseline healthy/R3 truncation ('...') is absent in these after frames; the R3 warning "
                "and stale Docker state are fully visible in the single column."
            ),
        },
        "counts": {
            "healthy_phone_after_frames": 1,
            "r3_revised_phone_after_frames": 1,
            "total_frames": len(frames_records),
            "screenshots": len(frames_records),
        },
        "frames": frames_records,
        "limits": [
            "Matched 48x26 phone AFTER candidate evidence only; not release evidence and not a replacement for desktop 80x24/120x36/160x48 benchmark, R2/R3 human approval or acceptance_pty tests.",
            "Candidate frames are captured from the CURRENT WORKING TREE product modules (dirty dashboard.blood), not from git 4daa423; the original phone baseline from 4daa423 is preserved unchanged under target/cli-ux/minimal/phone.",
            "Phone human timing/answers are NOT recorded by this script and no participant was simulated; run target/cli-ux/minimal/phone-after/task.py locally with a real human participant and store notes privately.",
            "Screenshots are PNG rasters of the captured PTY visible cells and SGR colors using Liberation Mono 18px; actual terminal font/rendering can differ slightly.",
            "Staged candidate/test scratch copy lives in the isolated phone-after build/src nested package; all original cli-ux phone/desktop artifacts are preserved byte-for-byte.",
            "Fixture uses frozen synthetic sanitized names/values and a fixed clock (2026-12-29T12:00:00Z); no host state, network, or collectors are read.",
        ],
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote manifest {MANIFEST.relative_to(REPO)} with {len(frames_records)} frames")
    return manifest


def verify_manifest() -> int:
    phone_mod = load_phone_baseline_module()
    cb = phone_mod.load_minimal_tooling()
    if not MANIFEST.is_file():
        print(f"FAIL manifest missing: {MANIFEST}")
        return 1
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    errors: list[str] = []
    if manifest.get("artifact_type") != ARTIFACT_TYPE:
        errors.append(f"artifact_type mismatch: {manifest.get('artifact_type')}")
    if manifest.get("baseline_revision") != BASELINE_REVISION:
        errors.append(f"baseline revision mismatch: {manifest.get('baseline_revision')}")
    src = manifest.get("source_and_build", {})
    candidate_sha = src.get("candidate_dashboard_sha256")
    if candidate_sha != src.get("product_source_hashes", {}).get("dashboard.blood"):
        errors.append("candidate dashboard hash does not match staged product_source_hashes")
    if candidate_sha != src.get("working_tree_dashboard_sha256"):
        errors.append("candidate dashboard hash does not match working tree dashboard hash recorded at capture")
    if not src.get("staged_dashboard_matches_worktree"):
        errors.append("staged dashboard.blood did not match worktree at capture")
    worktree_dashboard = REPO / "dashboard.blood"
    if not worktree_dashboard.is_file():
        errors.append(f"actual worktree dashboard.blood missing: {worktree_dashboard}")
    else:
        actual_dashboard_sha = cb.sha256_file(worktree_dashboard)
        if actual_dashboard_sha != candidate_sha:
            errors.append(
                f"actual worktree dashboard.blood hash {actual_dashboard_sha} does not match captured candidate {candidate_sha}"
            )
        if actual_dashboard_sha != src.get("working_tree_dashboard_sha256"):
            errors.append("actual worktree dashboard.blood hash does not match captured working_tree_dashboard_sha256")
        if actual_dashboard_sha != src.get("product_source_hashes", {}).get("dashboard.blood"):
            errors.append("actual worktree dashboard.blood hash does not match captured product_source_hashes")
        staged_dashboard = SRC / "dashboard.blood"
        if not staged_dashboard.is_file():
            errors.append(f"staged dashboard.blood missing: {staged_dashboard}")
        elif cb.sha256_file(staged_dashboard) != actual_dashboard_sha:
            errors.append("staged build/src dashboard.blood does not match actual worktree dashboard.blood")
        elif src.get("staged_source_hashes", {}).get("dashboard.blood") != actual_dashboard_sha:
            errors.append("staged dashboard.blood hash does not match captured staged_source_hashes")
    task_info = src.get("after_task")
    if not isinstance(task_info, dict):
        errors.append("manifest missing after_task provenance")
    else:
        if task_info.get("copied_path") != str(AFTER_TASK.relative_to(REPO)):
            errors.append("manifest copied after task path mismatch")
        if task_info.get("source_path") != str(AFTER_TASK_SOURCE.relative_to(REPO)):
            errors.append("manifest after task source path mismatch")
        actual_task_sha = safe_sha256(cb, AFTER_TASK)
        actual_source_sha = safe_sha256(cb, AFTER_TASK_SOURCE)
        if actual_task_sha is None:
            errors.append(f"copied after task missing: {AFTER_TASK}")
        elif task_info.get("copied_sha256") != actual_task_sha:
            errors.append("actual copied after task hash does not match captured after_task.copied_sha256")
        if actual_source_sha is None:
            errors.append(f"after task source missing: {AFTER_TASK_SOURCE}")
        elif task_info.get("source_sha256") != actual_source_sha:
            errors.append("actual after task source hash does not match captured after_task.source_sha256")
        if actual_task_sha is None or actual_source_sha is None or actual_task_sha != actual_source_sha:
            errors.append("copied after task does not match scripts/cli_ux_phone_task.py source")
        if not task_info.get("matches_source"):
            errors.append("manifest does not record copied after task matching source")
    if src.get("baseline_dashboard_sha256") != BASELINE_DASHBOARD_SHA256:
        errors.append("baseline dashboard hash is not verified 4daa423 baseline")
    if not str(src.get("product_source_origin", "")).startswith("current working tree"):
        errors.append("product source origin is not current working tree")
    if not manifest.get("same_fixture_as_phone_baseline"):
        errors.append("manifest does not record same fixture as phone baseline")
    try:
        baseline_info = phone_baseline_fixture_metadata(cb)
    except RuntimeError as exc:
        errors.append(str(exc))
    else:
        if manifest.get("phone_baseline_manifest_sha256") != baseline_info["phone_baseline_manifest_sha256"]:
            errors.append("phone baseline manifest changed since capture")
    phone_term = manifest.get("phone_terminal", {})
    if phone_term.get("cols") != 48 or phone_term.get("rows") != 26:
        errors.append("phone_terminal is not 48x26")
    expected_preserved = manifest.get("preserved_originals_sha256", {})
    current_preserved = snapshot_preserved()
    if not manifest.get("preserved_originals_unchanged"):
        errors.append("manifest reports preserved originals changed during capture")
    if current_preserved != expected_preserved:
        missing = sorted(set(expected_preserved) - set(current_preserved))
        added = sorted(set(current_preserved) - set(expected_preserved))
        changed = sorted(
            k for k in set(expected_preserved) & set(current_preserved)
            if expected_preserved[k] != current_preserved[k]
        )
        errors.append(
            f"preserved originals differ from manifest (missing={missing[:3]}, added={added[:3]}, changed={changed[:3]})"
        )
    frames = manifest.get("frames", [])
    if len(frames) != 2:
        errors.append(f"expected 2 phone-after frames, got {len(frames)}")
    by_id = {rec["id"]: rec for rec in frames}
    expected_ids = {spec[6] for spec in CAPTURE_SPECS}
    if set(by_id) != expected_ids:
        errors.append(f"frame ids differ: {sorted(set(by_id) ^ expected_ids)}")
    for rec in frames:
        fp = AFTER_BASE / rec["frame_path"]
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
        if rec.get("footer_row") != 24:
            errors.append(f"{rec['id']} compact footer not at row 24")
        if "..." in text:
            errors.append(f"{rec['id']} unexpectedly contains ellipsis truncation")
        for token in EXPECTED_TOKENS.get(rec.get("fixture"), []):
            if token not in text:
                errors.append(f"{rec['id']} missing visible candidate token {token!r}")
        if rec.get("fixture") == "healthy":
            for bad in FORBIDDEN_HEALTHY:
                if bad in text:
                    errors.append(f"{rec['id']} unexpectedly contains {bad!r}")
        shot = rec.get("screenshot", {})
        sp = AFTER_BASE / shot.get("path", "")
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
        layout = rec.get("layout_checks", {})
        for key in ("single_column_mobile_overview", "all_26_rows_visible", "no_horizontal_scroll",
                    "no_wrapping", "no_ellipsis_truncation", "blank_bottom_row_25"):
            if not layout.get(key):
                errors.append(f"{rec['id']} layout check {key} false")
    comparison = manifest.get("baseline_frame_comparison", {})
    for fixture in ("healthy", "r3-revised"):
        comp = comparison.get(fixture, {})
        if not comp.get("after_differs_from_baseline"):
            errors.append(f"{fixture} after frame does not differ from baseline frame")
        if not comp.get("after_removes_baseline_truncation"):
            errors.append(f"{fixture} does not document removing baseline ellipsis truncation")
    layout = manifest.get("layout_checks", {})
    if not layout.get("all_26_rows_visible") or not layout.get("no_horizontal_scroll"):
        errors.append("manifest layout checks failed")
    if layout.get("max_line_cells") != 48:
        errors.append(f"max_line_cells expected 48, got {layout.get('max_line_cells')}")
    if errors:
        print("FAIL phone-after verify:")
        for e in errors:
            print(" -", e)
        return 1
    print(
        "PASS phone-after verify: healthy + revised R3 real-PTY 48x26 candidate frames, "
        "2 frames/2 screenshots, exact 48x26 size/no_scroll/all-26-rows/no-ellipsis/bounds/controls/lifecycle/tokens OK; "
        f"candidate dashboard.blood={(candidate_sha or '')[:12]} from current worktree; "
        "same fixture as phone baseline; preserved original phone baseline/human note/task and desktop artifacts unchanged"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--verify-only", action="store_true", help="verify existing phone-after manifest/artifacts without recapturing")
    parser.add_argument("--no-build", action="store_true", help="reuse existing phone-after build/fixture-viewer during capture")
    args = parser.parse_args()
    if args.verify_only:
        return verify_manifest()
    try:
        run_capture(args)
    except Exception as exc:
        print(f"FAIL phone-after capture: {exc}", file=sys.stderr)
        return 1
    return verify_manifest()


if __name__ == "__main__":
    raise SystemExit(main())
