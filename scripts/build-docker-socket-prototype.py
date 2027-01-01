#!/usr/bin/env python3
"""Build the isolated native Docker socket prototype binary.

The production CLI build is deliberately left untouched. This script stages a
temporary source copy under target/, enables the package FFI capability needed
for std.os.unix_connect_nonblocking, copies prototype/docker_socket.blood into
the package, swaps main/workers to SocketDockerCollector and stages the JSON
contract fixtures needed by the staged test suite. It never adds CLI flags or
environment variables to the executable surface.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PROTOTYPE = REPO / "prototype" / "docker_socket.blood.template"
STAGE_DIR_NAME = "docker-socket-prototype-src"
OUTPUT_NAME = "bloodstat-docker-socket"


def reject_unsafe_output(output: Path) -> None:
    """Reject symlinked, non-regular, or hard-linked fixed output paths."""
    if output.is_symlink():
        raise SystemExit("output binary must not be a symlink")
    if output.exists():
        if not output.is_file():
            raise SystemExit("output binary path must not be a directory")
        if output.lstat().st_nlink != 1:
            raise SystemExit("output binary must not be a hard link")


def fixed_paths(repo: Path) -> tuple[Path, Path]:
    """Return the fixed stage/output paths after strict target/ safety checks."""
    repo = Path(repo)
    if repo.is_symlink() or not repo.is_dir():
        raise SystemExit("repository root must be a real directory")
    target = repo / "target"
    if target.is_symlink():
        raise SystemExit("target directory must not be a symlink")
    if target.exists() and not target.is_dir():
        raise SystemExit("target must be a directory")
    stage = target / STAGE_DIR_NAME
    output = target / OUTPUT_NAME
    if stage.is_symlink():
        raise SystemExit("stage directory must not be a symlink")
    if stage.exists() and not stage.is_dir():
        raise SystemExit("stage directory must be a directory")
    reject_unsafe_output(output)
    target_real = target.resolve()
    for label, path in (("stage directory", stage), ("output binary", output)):
        if path.resolve().parent != target_real:
            raise SystemExit(f"{label} must stay directly inside the repository target/ directory")
    return stage, output


def remove_stage_tree(stage: Path) -> None:
    """Remove a stage tree only after rejecting symlinks anywhere inside it."""
    if stage.is_symlink():
        raise SystemExit("stage directory must not be a symlink")
    if not stage.exists():
        return
    if not stage.is_dir():
        raise SystemExit("stage directory must be a directory")
    for root, dir_names, file_names in os.walk(stage, followlinks=False):
        root_path = Path(root)
        for name in dir_names + file_names:
            entry = root_path / name
            if entry.is_symlink():
                raise SystemExit(f"refusing to remove symlink inside stage: {entry}")
    shutil.rmtree(stage)


def add_needs(text: str, function: str, additions: list[str]) -> str:
    marker = f"fn {function}("
    start = text.find(marker)
    if start < 0:
        raise SystemExit(f"function not found: {function}")
    needs_at = text.find("needs {", start)
    if needs_at < 0:
        raise SystemExit(f"needs row not found: {function}")
    open_at = needs_at + len("needs {")
    close_at = text.find("}", open_at)
    if close_at < 0:
        raise SystemExit(f"unterminated needs row: {function}")
    current = text[open_at:close_at]
    missing = [item for item in additions if item not in current]
    if not missing:
        return text
    insert = " " + ", ".join(missing) + ","
    return text[:open_at] + insert + text[open_at:]


def patch_main(text: str) -> str:
    text = text.replace("DockerCollector", "SocketDockerCollector")
    old_once = (
        "        let docker_collector = SocketDockerCollector.from_config(cfg)\n"
        "        let metrics = docker_collector.collect(std.sys.Clock.now())\n"
    )
    new_once = "        let metrics = socket_docker_collect_once(cfg)\n"
    if old_once not in text:
        raise SystemExit("one-shot Docker collector call pair not found")
    text = text.replace(old_once, new_once, 1)
    main_functions = {
        "collect_live_for_command": ["std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"],
        "run_plain_once": ["std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"],
        "run_watch": ["std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"],
        "run_plain_watch": ["std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"],
        "run_json_once": ["std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"],
        "run_json_watch": ["std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"],
        "run_json": ["std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"],
        "run_interactive_session": ["std.os.Libc", "std.sys.Net", "std.tasks.Tasks"],
        "run_interactive": ["std.os.Libc", "std.sys.Net", "std.tasks.Tasks"],
        "run_cli": ["std.os.Libc", "std.sys.Net", "std.tasks.Tasks"],
    }
    for function, needs in main_functions.items():
        text = add_needs(text, function, needs)
    text = add_needs(text, "main", ["std.sys.Net"])
    old_provide = "provide { std.tasks.PoolTasks, std.sys.Env.Snapshot } {"
    new_provide = "provide { std.tasks.PoolTasks, std.sys.Env.Snapshot, std.os.Libc } {"
    if old_provide not in text:
        raise SystemExit("main provide block not found")
    return text.replace(old_provide, new_provide, 1)


def patch_workers(text: str) -> str:
    text = text.replace("DockerCollector", "SocketDockerCollector")
    return add_needs(text, "docker_worker_loop", ["std.os.Libc", "std.sys.Net", "std.sys.Poll"])


def patch_docker_cli(text: str) -> str:
    # main/workers now reach SocketDockerCollector, so keep the retained CLI
    # adapter private in the staged candidate and avoid dead public exports.
    text = text.replace("pub struct DockerCollector", "priv struct DockerCollector", 1)
    return text.replace("pub fn DockerCollector.", "priv fn DockerCollector.")


def patch_package(text: str) -> str:
    marker = 'toolchain: "0.0.26"'
    if marker not in text:
        raise SystemExit("package toolchain marker not found")
    if "ffi: Ffi" in text:
        return text
    return text.replace(marker, marker + "\n    ffi: Ffi {}", 1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true", help="stage and type-check without building")
    args = parser.parse_args()

    stage, output = fixed_paths(REPO)
    target = stage.parent
    if target.is_symlink():
        raise SystemExit("target directory must not be a symlink")
    target.mkdir(exist_ok=True)
    if target.is_symlink() or not target.is_dir():
        raise SystemExit("target directory must be a real directory")
    stage, output = fixed_paths(REPO)
    if not PROTOTYPE.is_file():
        raise SystemExit(f"missing prototype source: {PROTOTYPE}")

    remove_stage_tree(stage)
    if stage.is_symlink():
        raise SystemExit("stage directory must not be a symlink")
    stage.mkdir()

    for path in sorted(REPO.glob("*.blood")):
        shutil.copy2(path, stage / path.name)
    shutil.copy2(REPO / "package.blood", stage / "package.blood")
    shutil.copy2(PROTOTYPE, stage / "docker_socket.blood")
    stage_docs = stage / "docs"
    stage_docs.mkdir()
    for name in ("schema-v1.json", "json.md"):
        shutil.copy2(REPO / "docs" / name, stage_docs / name)

    for name, patcher in (
        ("package.blood", patch_package),
        ("main.blood", patch_main),
        ("workers.blood", patch_workers),
        ("docker.blood", patch_docker_cli),
    ):
        path = stage / name
        path.write_text(patcher(path.read_text(encoding="utf-8")), encoding="utf-8")

    print(f"staged prototype source at {stage}")
    check = subprocess.run(["blood", "check"], cwd=stage)
    if check.returncode != 0:
        return check.returncode
    if args.check_only:
        return 0
    reject_unsafe_output(output)
    build = subprocess.run(["blood", "build", "--release", "-o", str(output)], cwd=stage)
    if build.returncode != 0:
        return build.returncode
    print(f"built prototype {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
