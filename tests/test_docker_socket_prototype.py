#!/usr/bin/env python3
"""Regression tests for the isolated Docker socket prototype safeguards.

These tests build disposable scratch repositories so destructive path checks
never touch the real checkout. They cover the removed custom --stage-dir /
--output options, symlink and hard-link rejection before delete/copy/build,
staged worker confinement, and the fixed target/ staging paths. The FIFO config
regression lives with the staged Blood prototype tests because it exercises
Docker config resolution directly.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "build-docker-socket-prototype.py"
STAGE_NAME = "docker-socket-prototype-src"
OUTPUT_NAME = "bloodstat-docker-socket"


def make_scratch_repo(root: Path, *, with_target: bool = True) -> Path:
    repo = root / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "prototype").mkdir()
    shutil.copy2(SCRIPT, repo / "scripts" / SCRIPT.name)
    for name in ("package.blood", "main.blood", "workers.blood", "docker.blood"):
        shutil.copy2(REPO / name, repo / name)
    shutil.copy2(
        REPO / "prototype" / "docker_socket.blood.template",
        repo / "prototype" / "docker_socket.blood.template",
    )
    (repo / "docs").mkdir()
    for name in ("schema-v1.json", "json.md"):
        shutil.copy2(REPO / "docs" / name, repo / "docs" / name)
    if with_target:
        (repo / "target").mkdir()
    return repo


def make_fake_blood(root: Path) -> tuple[Path, Path]:
    bin_dir = root / "fake-bin"
    bin_dir.mkdir()
    log = root / "fake-blood.log"
    fake = bin_dir / "blood"
    fake.write_text(
        "#!/bin/sh\n"
        "printf '%s|%s\\n' \"$1\" \"$*\" >> \"$FAKE_BLOOD_LOG\"\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bin_dir, log


def run_script(
    repo: Path,
    bin_dir: Path,
    log: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["FAKE_BLOOD_LOG"] = str(log)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(repo / "scripts" / SCRIPT.name), *args],
        cwd=repo,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=15,
        check=False,
    )


def function_needs(text: str, function: str) -> set[str]:
    marker = f"fn {function}("
    start = text.index(marker)
    needs_at = text.index("needs {", start)
    open_at = needs_at + len("needs {")
    close_at = text.index("}", open_at)
    return {item.strip() for item in text[open_at:close_at].split(",") if item.strip()}


class DockSocketPrototypeScriptTests(unittest.TestCase):
    def test_removed_custom_stage_and_output_options_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsock-build-opts-") as tmp:
            root = Path(tmp)
            repo = make_scratch_repo(root)
            bin_dir, log = make_fake_blood(root)
            outside = root / "outside"
            outside.mkdir()
            sentinel = outside / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")

            for option in (("--stage-dir", str(outside)), ("--output", str(outside / "bin"))):
                result = run_script(repo, bin_dir, log, *option, "--check-only")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("unrecognized arguments", result.stderr)
                self.assertTrue(sentinel.is_file())
                self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
                self.assertFalse(log.exists())
                self.assertFalse((repo / "target" / STAGE_NAME).exists())

    def test_symlink_target_stage_entries_and_output_are_rejected_before_use(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsock-build-symlink-") as tmp:
            root = Path(tmp)

            with self.subTest("target symlink"):
                sub = root / "target-symlink"
                sub.mkdir()
                repo = make_scratch_repo(sub, with_target=False)
                bin_dir, log = make_fake_blood(sub)
                outside = sub / "outside"
                (outside / "victim").mkdir(parents=True)
                sentinel = outside / "victim" / "keep.txt"
                sentinel.write_text("keep", encoding="utf-8")
                (repo / "target").symlink_to(outside, target_is_directory=True)
                result = run_script(repo, bin_dir, log)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("symlink", result.stderr)
                self.assertTrue(sentinel.is_file())
                self.assertFalse(log.exists())

            with self.subTest("stage directory symlink"):
                sub = root / "stage-symlink"
                sub.mkdir()
                repo = make_scratch_repo(sub)
                bin_dir, log = make_fake_blood(sub)
                outside = sub / "outside"
                outside.mkdir()
                sentinel = outside / "keep.txt"
                sentinel.write_text("keep", encoding="utf-8")
                (repo / "target" / STAGE_NAME).symlink_to(outside, target_is_directory=True)
                result = run_script(repo, bin_dir, log)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("symlink", result.stderr)
                self.assertTrue(sentinel.is_file())
                self.assertTrue((repo / "target" / STAGE_NAME).is_symlink())
                self.assertFalse(log.exists())

            with self.subTest("symlink inside existing stage tree"):
                sub = root / "stage-child-symlink"
                sub.mkdir()
                repo = make_scratch_repo(sub)
                bin_dir, log = make_fake_blood(sub)
                outside = sub / "outside"
                outside.mkdir()
                sentinel = outside / "keep.txt"
                sentinel.write_text("keep", encoding="utf-8")
                stage = repo / "target" / STAGE_NAME
                stage.mkdir()
                (stage / "linked").symlink_to(outside, target_is_directory=True)
                result = run_script(repo, bin_dir, log)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("symlink", result.stderr)
                self.assertTrue(sentinel.is_file())
                self.assertTrue((stage / "linked").is_symlink())
                self.assertFalse(log.exists())

            with self.subTest("output symlink"):
                sub = root / "output-symlink"
                sub.mkdir()
                repo = make_scratch_repo(sub)
                bin_dir, log = make_fake_blood(sub)
                victim = sub / "victim"
                victim.write_text("original", encoding="utf-8")
                (repo / "target" / OUTPUT_NAME).symlink_to(victim)
                result = run_script(repo, bin_dir, log)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("symlink", result.stderr)
                self.assertEqual(victim.read_text(encoding="utf-8"), "original")
                self.assertFalse(log.exists())

    def test_hardlinked_output_is_rejected_before_stage_and_build(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsock-build-hardlink-") as tmp:
            root = Path(tmp)

            with self.subTest("preflight hard link"):
                sub = root / "preflight"
                sub.mkdir()
                repo = make_scratch_repo(sub)
                bin_dir, log = make_fake_blood(sub)
                victim = sub / "victim"
                victim.write_text("original", encoding="utf-8")
                output = repo / "target" / OUTPUT_NAME
                os.link(victim, output)
                result = run_script(repo, bin_dir, log)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("hard link", result.stderr)
                self.assertEqual(victim.read_text(encoding="utf-8"), "original")
                self.assertFalse(log.exists())
                self.assertFalse((repo / "target" / STAGE_NAME).exists())

            with self.subTest("prebuild hard link race"):
                sub = root / "prebuild"
                sub.mkdir()
                repo = make_scratch_repo(sub)
                victim = sub / "victim"
                victim.write_text("original", encoding="utf-8")
                output = repo / "target" / OUTPUT_NAME
                bin_dir = sub / "fake-bin"
                bin_dir.mkdir()
                log = sub / "fake-blood.log"
                fake = bin_dir / "blood"
                fake.write_text(
                    "#!/bin/sh\n"
                    "printf '%s|%s\\n' \"$1\" \"$*\" >> \"$FAKE_BLOOD_LOG\"\n"
                    "if [ \"$1\" = check ]; then\n"
                    "  ln \"$FAKE_BLOOD_HARDLINK_SRC\" \"$FAKE_BLOOD_HARDLINK_DST\"\n"
                    "fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                fake.chmod(0o755)
                result = run_script(
                    repo,
                    bin_dir,
                    log,
                    env_extra={
                        "FAKE_BLOOD_HARDLINK_SRC": str(victim),
                        "FAKE_BLOOD_HARDLINK_DST": str(output),
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("hard link", result.stderr)
                self.assertEqual(victim.read_text(encoding="utf-8"), "original")
                calls = log.read_text(encoding="utf-8").splitlines()
                self.assertTrue(any(line.startswith("check|") for line in calls), calls)
                self.assertFalse(any(line.startswith("build|") for line in calls), calls)

    def test_fixed_paths_stage_only_under_real_target(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bsock-build-fixed-") as tmp:
            root = Path(tmp)
            repo = make_scratch_repo(root)
            bin_dir, log = make_fake_blood(root)
            result = run_script(repo, bin_dir, log)
            self.assertEqual(result.returncode, 0, result.stderr)
            stage = repo / "target" / STAGE_NAME
            output = repo / "target" / OUTPUT_NAME
            self.assertTrue((stage / "docker_socket.blood").is_file())
            self.assertTrue((stage / "docs" / "schema-v1.json").is_file())
            self.assertTrue((stage / "docs" / "json.md").is_file())
            docker_text = (stage / "docker.blood").read_text(encoding="utf-8")
            self.assertIn("priv struct DockerCollector", docker_text)
            self.assertNotIn("pub fn DockerCollector.", docker_text)
            package_text = (stage / "package.blood").read_text(encoding="utf-8")
            self.assertIn("ffi: Ffi {}", package_text)
            self.assertNotIn("ffi:", (REPO / "package.blood").read_text(encoding="utf-8"))

            main_text = (stage / "main.blood").read_text(encoding="utf-8")
            self.assertIn("let metrics = socket_docker_collect_once(cfg)", main_text)
            self.assertNotIn("SocketDockerCollector.from_config(cfg)", main_text)
            self.assertNotIn("docker_collector.collect(std.sys.Clock.now())", main_text)
            self.assertNotIn("std.sys.Net.Live", main_text)
            self.assertIn("provide { std.tasks.PoolTasks, std.sys.Env.Snapshot, std.os.Libc } {", main_text)
            self.assertTrue(
                {"std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"}
                <= function_needs(main_text, "collect_live_for_command")
            )
            self.assertTrue(
                {"std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"}
                <= function_needs(main_text, "run_plain_once")
            )
            self.assertTrue(
                {"std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"}
                <= function_needs(main_text, "run_json_once")
            )
            self.assertIn("std.sys.Net", function_needs(main_text, "main"))

            worker_text = (stage / "workers.blood").read_text(encoding="utf-8")
            self.assertTrue(
                {"std.os.Libc", "std.sys.Net", "std.sys.Poll"}
                <= function_needs(worker_text, "docker_worker_loop")
            )

            socket_text = (stage / "docker_socket.blood").read_text(encoding="utf-8")
            helper_start = socket_text.index("priv fn socket_docker_collect_once(cfg: Config)")
            helper_text = socket_text[helper_start : helper_start + 1200]
            self.assertIn("fork {", helper_text)
            self.assertIn("std.tasks.Task.join_ok(move task)", helper_text)
            self.assertTrue(
                {"std.os.Libc", "std.sys.Net", "std.sys.Poll", "std.tasks.Tasks"}
                <= function_needs(socket_text, "socket_docker_collect_once")
            )

            legacy_main = (REPO / "main.blood").read_text(encoding="utf-8")
            self.assertIn("let docker_collector = DockerCollector.from_config(cfg)", legacy_main)
            self.assertNotIn("socket_docker_collect_once", legacy_main)
            self.assertNotIn("SocketDockerCollector", legacy_main)
            self.assertNotIn("SocketDockerCollector", (REPO / "workers.blood").read_text(encoding="utf-8"))

            calls = log.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any(line.startswith("check|") for line in calls))
            self.assertTrue(
                any(line.startswith("build|") and str(output) in line for line in calls),
                calls,
            )


if __name__ == "__main__":
    unittest.main()
