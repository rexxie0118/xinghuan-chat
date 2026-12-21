"""Tests for the pi runtime CLI startup warning check."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat.pi_agent import check_pi_runtime_cli


def _settings(**overrides):
    base = dict(
        pi_agent_enabled=True,
        pi_container_runtime="local",
        pi_command="pi-not-installed-xyz",
        pi_container_cli="docker-not-installed-xyz",
        apple_container_bin="container-not-installed-xyz",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class PiRuntimeCliWarningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.bin_dir = Path(self._tmp.name)
        self._old_path = os.environ.get("PATH")
        self.addCleanup(self._restore_path)

    def _restore_path(self) -> None:
        if self._old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = self._old_path

    def _install_fake(self, name: str) -> None:
        path = self.bin_dir / name
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.environ["PATH"] = str(self.bin_dir) + os.pathsep + (self._old_path or "")

    def test_enabled_missing_cli_warns(self) -> None:
        warnings = check_pi_runtime_cli(_settings(pi_container_runtime="local"))
        self.assertEqual(len(warnings), 1)
        message = warnings[0]
        self.assertIn("pi-not-installed-xyz", message)
        self.assertIn("runtime 'local'", message)
        self.assertIn("mini", message)
        self.assertIn("hint:", message)

    def test_enabled_present_cli_has_no_warning(self) -> None:
        self._install_fake("pi-fake-present")
        warnings = check_pi_runtime_cli(
            _settings(pi_container_runtime="local", pi_command="pi-fake-present")
        )
        self.assertEqual(warnings, [])

    def test_disabled_always_returns_empty(self) -> None:
        for runtime in ("local", "docker", "apple"):
            self.assertEqual(
                check_pi_runtime_cli(
                    _settings(pi_agent_enabled=False, pi_container_runtime=runtime)
                ),
                [],
            )
        self.assertEqual(check_pi_runtime_cli(SimpleNamespace()), [])

    def test_runtime_local_checks_pi_command(self) -> None:
        self._install_fake("pi-fake-local")
        settings = _settings(
            pi_container_runtime="local", pi_command="pi-fake-local"
        )
        self.assertEqual(check_pi_runtime_cli(settings), [])

    def test_runtime_docker_checks_docker(self) -> None:
        self._install_fake("docker-fake")
        present = _settings(
            pi_container_runtime="docker", pi_container_cli="docker-fake"
        )
        self.assertEqual(check_pi_runtime_cli(present), [])
        missing = _settings(
            pi_container_runtime="docker", pi_container_cli="docker-missing-xyz"
        )
        warnings = check_pi_runtime_cli(missing)
        self.assertEqual(len(warnings), 1)
        self.assertIn("docker-missing-xyz", warnings[0])
        self.assertIn("runtime 'docker'", warnings[0])

    def test_runtime_apple_checks_apple_container_bin(self) -> None:
        self._install_fake("container-fake")
        present = _settings(
            pi_container_runtime="apple", apple_container_bin="container-fake"
        )
        self.assertEqual(check_pi_runtime_cli(present), [])
        missing = _settings(
            pi_container_runtime="apple", apple_container_bin="container-missing-xyz"
        )
        warnings = check_pi_runtime_cli(missing)
        self.assertEqual(len(warnings), 1)
        self.assertIn("container-missing-xyz", warnings[0])
        self.assertIn("runtime 'apple'", warnings[0])

    def test_main_logs_warnings_at_startup(self) -> None:
        import dataclasses
        import logging
        from webchat.config import Settings
        from webchat import main as main_module

        data_dir = self.bin_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        settings = dataclasses.replace(
            Settings.from_env(),
            data_dir=data_dir,
            db_path=data_dir / "webchat.db",
            kb_path=data_dir / "kb.sqlite3",
            knowledge_dir=data_dir / "knowledge",
            pi_agent_enabled=True,
            pi_container_runtime="docker",
            pi_container_cli="docker-missing-xyz",
        )
        settings.ensure_dirs()
        with self.assertLogs(logging.getLogger("webchat"), level="WARNING") as cm:
            app = main_module.create_app(settings)
        self.assertTrue(
            any("docker-missing-xyz" in line for line in cm.output),
            cm.output,
        )
        app.state.pi_agent_manager.close()


if __name__ == "__main__":
    unittest.main()
