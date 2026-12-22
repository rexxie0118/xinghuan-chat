"""Fake-CLI tests for the Docker pi runtime adapter."""

from __future__ import annotations

import json
import subprocess
import unittest
from types import SimpleNamespace


class FakeDockerCLI:
    def __init__(self):
        self.volumes: set[str] = set()
        self.containers: dict[str, dict] = {}
        self.run_calls: list[list[str]] = []
        self.rm_calls: list[list[str]] = []
        self.exec_calls: list[list[str]] = []
        self.next_exec = (0, "", "")

    @staticmethod
    def result(args, returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(args, returncode, stdout, stderr)

    def __call__(self, args, timeout):
        assert args[0] == "docker"
        args = args[1:]
        if args[:2] == ["volume", "inspect"]:
            return self.result(args, 0 if args[2] in self.volumes else 1)
        if args[:2] == ["volume", "create"]:
            self.volumes.add(args[2])
            return self.result(args)
        if args[:2] == ["volume", "rm"]:
            self.volumes.discard(args[2])
            return self.result(args)
        if args[:1] == ["inspect"]:
            item = self.containers.get(args[1])
            if item is None:
                return self.result(args, 1, "[]", "No such object")
            return self.result(args, 0, json.dumps([item]))
        if args[:1] == ["run"]:
            self.run_calls.append(args)
            values = {}
            host_config = {}
            for index, value in enumerate(args):
                if value in {"--name", "--label"}:
                    if value == "--name":
                        values["name"] = args[index + 1]
                    elif args[index + 1].startswith("xh.key="):
                        values["key"] = args[index + 1].split("=", 1)[1]
                if value == "--volume":
                    values["volume"] = args[index + 1].split(":", 1)[0]
                if value == "--cap-drop":
                    host_config.setdefault("CapDrop", []).append(args[index + 1])
                if value == "--cap-add":
                    host_config.setdefault("CapAdd", []).append(args[index + 1])
            self.containers[values["name"]] = {
                "Id": "docker-id-123",
                "State": {"Status": "running"},
                "Config": {
                    "Image": "xinghuan/pi-agent:1.9.1-node22-bookworm",
                    "User": "",
                },
                "HostConfig": host_config,
            }
            return self.result(args, 0, values["name"])
        if args[:1] == ["start"]:
            name = args[1]
            self.containers[name]["State"]["Status"] = "running"
            return self.result(args)
        if args[:1] == ["stop"]:
            target = args[3] if args[1] == "--time" else args[1]
            for item in self.containers.values():
                if item["Id"].startswith(target) or list(self.containers)[list(self.containers.values()).index(item)] == target:
                    item["State"]["Status"] = "exited"
            return self.result(args)
        if args[:2] == ["rm", "--force"]:
            self.rm_calls.append(args)
            target = args[2]
            self.containers = {
                name: item for name, item in self.containers.items()
                if not (item["Id"].startswith(target) or name == target)
            }
            return self.result(args)
        if args[:1] == ["exec"]:
            self.exec_calls.append(args)
            return self.result(args, self.next_exec[0], self.next_exec[1], self.next_exec[2])
        return self.result(args, 2, "", f"unexpected args: {args}")


class DockerRuntimeTest(unittest.TestCase):
    def settings(self, **overrides):
        values = {
            "pi_container_cli": "docker",
            "pi_container_image": "xinghuan/pi-agent:1.9.1-node22-bookworm",
            "pi_container_cpus": "1",
            "pi_container_memory": "768m",
            "pi_container_network": "default",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_deterministic_key_scoped_names(self):
        from webchat.sandbox.docker_runtime import DockerContainerRuntime

        runtime = DockerContainerRuntime(self.settings(), runner=FakeDockerCLI())
        a = runtime.names_for("user:u1")
        b = runtime.names_for("user:u1")
        c = runtime.names_for("user:u2")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertTrue(a[0].startswith("xh-pi-"))
        self.assertTrue(a[1].startswith("xh-pi-vol-"))

    def test_ensure_creates_volume_and_hardened_container(self):
        from webchat.sandbox.docker_runtime import DockerContainerRuntime

        cli = FakeDockerCLI()
        runtime = DockerContainerRuntime(self.settings(), runner=cli)
        info = runtime.ensure("user:u1")
        self.assertEqual(info.state, "running")
        self.assertEqual(info.container_id, "docker-id-123")
        self.assertTrue(any(name.startswith("xh-pi-vol-") for name in cli.volumes))
        # The image init runs as root, chowns the volume, then gosu drops to pi.
        second = runtime.ensure("user:u1")
        self.assertEqual(second.state, "running")
        self.assertEqual(len(cli.run_calls), 1)
        self.assertNotIn("--user", cli.run_calls[0])
        args = cli.run_calls[0]
        self.assertTrue(any(
            pair == ("--security-opt", "no-new-privileges")
            for pair in zip(args, args[1:])
        ))
        cap_add = [
            args[index + 1]
            for index, value in enumerate(args)
            if value == "--cap-add"
        ]
        self.assertEqual(set(cap_add), {"CHOWN", "SETUID", "SETGID", "FOWNER"})
        self.assertEqual(cap_add.count("CHOWN"), 1)

    def test_ensure_run_argv_uses_custom_memory_and_cpus(self):
        from webchat.sandbox.docker_runtime import DockerContainerRuntime

        cli = FakeDockerCLI()
        runtime = DockerContainerRuntime(
            self.settings(pi_container_cpus="0.5", pi_container_memory="256m"),
            runner=cli,
        )
        runtime.ensure("user:custom-limits")

        args = cli.run_calls[0]
        self.assertEqual(args[args.index("--cpus") + 1], "0.5")
        self.assertEqual(args[args.index("--memory") + 1], "256m")

    def test_runtime_default_container_limits_are_tightened(self):
        import dataclasses
        from webchat.config import Settings
        from webchat.sandbox.docker_runtime import DockerContainerRuntime

        defaults = {
            field.name: field.default
            for field in dataclasses.fields(Settings)
            if field.name in {"pi_container_cpus", "pi_container_memory"}
        }
        self.assertEqual(defaults["pi_container_cpus"], "1")
        self.assertEqual(defaults["pi_container_memory"], "768m")

        runtime = DockerContainerRuntime(self.settings(), runner=FakeDockerCLI())

        self.assertEqual(runtime.cpus, "1")
        self.assertEqual(runtime.memory, "768m")

    def test_settings_env_overrides_container_limits(self):
        import tempfile
        from unittest.mock import patch
        from pathlib import Path

        from webchat.config import Settings

        with tempfile.TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            env = {
                "WEBCHAT_DATA_DIR": str(data_dir),
                "WEBCHAT_DB": str(data_dir / "webchat.sqlite3"),
                "WEBCHAT_KB_DB": str(data_dir / "kb.sqlite3"),
                "WEBCHAT_PI_CONTAINER_CPUS": "0.25",
                "WEBCHAT_PI_CONTAINER_MEMORY": "128m",
            }
            with patch.dict("os.environ", env, clear=True):
                settings = Settings.from_env()

        self.assertEqual(settings.pi_container_cpus, "0.25")
        self.assertEqual(settings.pi_container_memory, "128m")

    def test_ensure_recreates_stale_container_with_container_level_user(self):
        from webchat.sandbox.docker_runtime import DockerContainerRuntime

        cli = FakeDockerCLI()
        name, volume = DockerContainerRuntime.names_for("user:legacy")
        cli.volumes.add(volume)
        cli.containers[name] = {
            "Id": "legacy-id",
            "State": {"Status": "exited"},
            "Config": {
                "Image": "xinghuan/pi-agent:1.9.1-node22-bookworm",
                "User": "10001:10001",
            },
        }
        runtime = DockerContainerRuntime(self.settings(), runner=cli)
        info = runtime.ensure("user:legacy")

        self.assertEqual(info.state, "running")
        self.assertEqual(info.container_user, "")
        self.assertEqual(len(cli.run_calls), 1)
        self.assertNotIn("--user", cli.run_calls[0])
        self.assertEqual(cli.rm_calls, [["rm", "--force", "legacy-id"]])

    def test_ensure_recreates_cap_drop_all_container_without_init_caps(self):
        from webchat.sandbox.docker_runtime import DockerContainerRuntime

        cli = FakeDockerCLI()
        name, volume = DockerContainerRuntime.names_for("user:no-caps")
        cli.volumes.add(volume)
        cli.containers[name] = {
            "Id": "cap-stale-id",
            "State": {"Status": "exited"},
            "Config": {
                "Image": "xinghuan/pi-agent:1.9.1-node22-bookworm",
                "User": "",
            },
            "HostConfig": {"CapDrop": ["ALL"], "CapAdd": ["CHOWN"]},
        }
        runtime = DockerContainerRuntime(self.settings(), runner=cli)
        info = runtime.ensure("user:no-caps")

        self.assertEqual(info.state, "running")
        self.assertEqual(info.cap_drop, ["ALL"])
        self.assertEqual(set(info.cap_add), {"CHOWN", "SETUID", "SETGID", "FOWNER"})
        self.assertEqual(cli.rm_calls, [["rm", "--force", "cap-stale-id"]])
        self.assertEqual(len(cli.run_calls), 1)

    def test_ensure_starts_container_when_all_init_caps_are_granted(self):
        from webchat.sandbox.docker_runtime import DockerContainerRuntime

        cli = FakeDockerCLI()
        name, volume = DockerContainerRuntime.names_for("user:current")
        cli.volumes.add(volume)
        cli.containers[name] = {
            "Id": "current-id",
            "State": {"Status": "exited"},
            "Config": {
                "Image": "xinghuan/pi-agent:1.9.1-node22-bookworm",
                "User": "",
            },
            "HostConfig": {
                "CapDrop": ["ALL"],
                "CapAdd": ["FOWNER", "SETGID", "SETUID", "CHOWN"],
            },
        }
        runtime = DockerContainerRuntime(self.settings(), runner=cli)
        info = runtime.ensure("user:current")

        self.assertEqual(info.state, "running")
        self.assertEqual(cli.rm_calls, [])
        self.assertEqual(cli.run_calls, [])

    def test_stop_delete_and_exec(self):
        from webchat.sandbox.docker_runtime import DockerContainerRuntime

        cli = FakeDockerCLI()
        runtime = DockerContainerRuntime(self.settings(), runner=cli)
        info = runtime.ensure("user:u1")
        mkdir = runtime.exec("user:u1", ["mkdir", "-p", "/workspace/sessions/new"])
        self.assertEqual(mkdir.returncode, 0)
        self.assertIn("--user", cli.exec_calls[-1])
        # Prep runs as the pi user (10001:10001): /workspace is already
        # chowned by the image init, so it's a plain mkdir without chown.
        self.assertIn("10001:10001", cli.exec_calls[-1])
        self.assertIn("/workspace/sessions/new", cli.exec_calls[-1])
        self.assertNotIn("chown", " ".join(cli.exec_calls[-1]))
        prep_args = cli.exec_calls[-1]
        self.assertEqual(prep_args[-4:-1], [info.container_id, "mkdir", "-p"])
        # The complete path is the final argv token; no root shell/chown indirection.
        self.assertTrue(prep_args[-1].startswith("/workspace/sessions/"))
        proc = runtime.exec(
            "user:u1", ["/usr/local/bin/pi", "--version"],
            env={"DEEPSEEK_API_KEY": "runtime-only"},
            workdir="/workspace/sessions/c1", timeout=20,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("-e", cli.exec_calls[1])
        self.assertIn("DEEPSEEK_API_KEY=runtime-only", cli.exec_calls[1])
        self.assertIn("-w", cli.exec_calls[1])
        self.assertIn("/workspace/sessions/c1", cli.exec_calls[1])
        handoff = runtime.exec(
            "user:u1", ["sh", "-c", "printf %s x | base64 -d > /tmp/handoff"],
            user="10001:10001", timeout=20,
        )
        self.assertEqual(handoff.returncode, 0)
        self.assertEqual(
            cli.exec_calls[-1][:4],
            ["exec", "--user", "10001:10001", info.container_id],
        )
        stopped = runtime.stop("user:u1")
        self.assertEqual(stopped.state, "exited")
        self.assertTrue(runtime.delete("user:u1", delete_volume=True))
        self.assertEqual(runtime.info("user:u1").state, "missing")

    def test_custom_network_and_container_id_exec(self):
        from webchat.sandbox.docker_runtime import DockerContainerRuntime

        cli = FakeDockerCLI()
        runtime = DockerContainerRuntime(self.settings(pi_container_network="pi-net"), runner=cli)
        runtime.ensure("user:u1")
        self.assertTrue(runtime.info("user:u1").state == "running")


if __name__ == "__main__":
    unittest.main()
