"""Docker runtime adapter for resident pi workspaces (Colima-compatible).

The interface intentionally mirrors the subset of ``AppleContainerRuntime``
used by resident pi: deterministic key-scoped container/volume names, ensure,
inspect, start/stop/delete and exec. It does not implement one-shot Sandbox
script execution.

Code Mode extension point (P6): a future one-shot Docker sandbox runner can
support ``RunRequest.code_mode`` by bridging the stdio JSON-line callback
protocol (``webchat/sandbox/__init__.py``) through ``docker exec -i`` or
attach streams; the contract is runner-agnostic on purpose.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


class DockerRuntimeError(RuntimeError):
    pass


@dataclass
class ContainerInfo:
    key: str
    name: str
    volume: str
    image: str
    state: str = "missing"
    container_id: str = ""
    container_user: str = ""
    cap_drop: list[str] = field(default_factory=list)
    cap_add: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "volume": self.volume,
            "image": self.image,
            "state": self.state,
            "container_id": self.container_id,
            "container_user": self.container_user,
        }


# Compatibility alias with Apple RuntimeInfo-shaped consumers.
RuntimeInfo = ContainerInfo


class DockerContainerRuntime:
    name = "docker-container-runtime"

    def __init__(self, settings: Any, *, runner: Callable[[list[str], float], Any] | None = None) -> None:
        self.settings = settings
        self.binary = str(
            getattr(settings, "pi_container_cli", None)
            or getattr(settings, "docker_bin", None)
            or "docker"
        )
        self.image = str(
            getattr(settings, "pi_container_image", None)
            or "xinghuan/pi-agent:1.9.1-node22-bookworm"
        )
        self.cpus = str(getattr(settings, "pi_container_cpus", getattr(settings, "apple_container_cpus", 2)) or 2)
        self.memory = str(
            getattr(settings, "pi_container_memory", getattr(settings, "apple_container_memory", "2G"))
            or "2G"
        )
        self.network = str(
            getattr(settings, "pi_container_network", getattr(settings, "apple_container_network", "default"))
            or "default"
        )
        self._runner = runner

    def available(self) -> bool:
        if "/" in self.binary:
            return Path(self.binary).exists()
        return shutil.which(self.binary) is not None

    def _run(self, args: list[str], *, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        if self._runner is not None:
            result = self._runner([self.binary, *args], timeout)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()[-600:]
                raise DockerRuntimeError(
                    f"docker {' '.join(args)} 失败（exit={result.returncode}）：{detail}"
                )
            return result
        if not self.available():
            raise DockerRuntimeError("Docker CLI 不存在；请先启动 Colima/Docker Desktop")
        try:
            result = subprocess.run(
                [self.binary, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DockerRuntimeError(f"docker {' '.join(args)} 超时") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[-600:]
            raise DockerRuntimeError(
                f"docker {' '.join(args)} 失败（exit={result.returncode}）：{detail}"
            )
        return result

    @staticmethod
    def _key_hash(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def names_for(cls, key: str) -> tuple[str, str]:
        digest = cls._key_hash(key)
        return f"xh-pi-{digest}", f"xh-pi-vol-{digest}"

    def _volume_exists(self, name: str) -> bool:
        try:
            return self._run(["volume", "inspect", name], timeout=20).returncode == 0
        except DockerRuntimeError:
            return False

    def ensure_volume(self, name: str) -> None:
        if not self._volume_exists(name):
            self._run(["volume", "create", name], timeout=30)

    def info(self, key: str) -> ContainerInfo:
        name, volume = self.names_for(key)
        try:
            proc = self._run(["inspect", name], timeout=30)
        except DockerRuntimeError:
            return ContainerInfo(key=key, name=name, volume=volume, image=self.image)
        try:
            payload = json.loads(proc.stdout or "[]")
        except ValueError as exc:
            raise DockerRuntimeError("docker inspect 返回非 JSON") from exc
        items = payload if isinstance(payload, list) else []
        if not items:
            return ContainerInfo(key=key, name=name, volume=volume, image=self.image)
        item = items[0]
        return ContainerInfo(
            key=key,
            name=name,
            volume=volume,
            image=str((item.get("Config") or {}).get("Image") or self.image),
            state=str((item.get("State") or {}).get("Status") or "unknown"),
            container_id=str(item.get("Id") or name),
            container_user=str((item.get("Config") or {}).get("User") or ""),
            cap_drop=list((item.get("HostConfig") or {}).get("CapDrop") or []),
            cap_add=list((item.get("HostConfig") or {}).get("CapAdd") or []),
        )

    def ensure(
        self,
        key: str,
        *,
        image: str | None = None,
        command: list[str] | None = None,
        create_args: list[str] | None = None,
    ) -> ContainerInfo:
        name, volume = self.names_for(key)
        image = image or self.image
        command = command or [
            "sh", "-c",
            "chown -R pi:pi /workspace && exec gosu pi sleep infinity",
        ]
        current = self.info(key)
        # Stale-container detection: two earlier build shapes both break the
        # image's init (`chown` + `gosu` drop): (a) containers created with
        # `--user 10001:10001` — that user also applied to init, so chown could
        # not prepare the volume; (b) containers with `--cap-drop ALL` and no
        # CAP_CHOWN added back — chown is denied even as root. Re-create both;
        # new runs always init as root with the minimal cap set and gosu drops
        # to pi. RPC exec keeps --user 10001:10001.
        init_caps = {"CHOWN", "SETUID", "SETGID", "FOWNER"}
        stale = bool(current.container_user) or (
            "ALL" in current.cap_drop and not (init_caps <= set(current.cap_add))
        )
        if stale:
            if current.state not in {"missing", "unknown"}:
                self._run(["rm", "--force", current.container_id or current.name], timeout=60)
            current = self.info(key)
        if current.state == "running":
            return current
        self.ensure_volume(volume)
        if current.state in {"missing", "unknown"}:
            args = [
                "run", "-d",
                "--name", name,
                "--label", "xh.managed=true",
                "--label", f"xh.key={self._key_hash(key)}",
                "--label", f"xh.volume={volume}",
                "--volume", f"{volume}:/workspace",
                "--cpus", self.cpus,
                "--memory", self.memory,
                "--security-opt", "no-new-privileges",
                "--cap-drop", "ALL",
                # Init needs chown (prepare the volume) and setuid/setgid/fowner
                # (gosu drop to the unprivileged pi user). Everything else stays
                # dropped; RPC exec keeps --user 10001:10001.
                "--cap-add", "CHOWN",
                "--cap-add", "SETUID",
                "--cap-add", "SETGID",
                "--cap-add", "FOWNER",
            ]
            if create_args:
                args.extend(str(item) for item in create_args)
            if self.network and self.network != "default":
                args.extend(["--network", self.network])
            args.extend([image, *command])
            self._run(args, timeout=90)
        elif current.state in {"exited", "created", "stopped"}:
            self._run(["start", name], timeout=60)
        return self.info(key)

    def start(self, key: str) -> ContainerInfo:
        current = self.info(key)
        if current.state == "running":
            return current
        self._run(["start", current.container_id or current.name], timeout=60)
        return self.info(key)

    def stop(self, key: str) -> ContainerInfo:
        current = self.info(key)
        if current.state in {"missing", "unknown", "exited"}:
            return current
        self._run(["stop", "--time", "5", current.container_id or current.name], timeout=30)
        return self.info(key)

    def delete(self, key: str, *, delete_volume: bool = False) -> bool:
        current = self.info(key)
        if current.state not in {"missing", "unknown"}:
            self._run(["rm", "--force", current.container_id or current.name], timeout=60)
        if delete_volume and self._volume_exists(current.volume):
            self._run(["volume", "rm", current.volume], timeout=30)
        return True

    def exec(
        self,
        key: str,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float = 30,
        workdir: str | None = None,
        user: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        current = self.info(key)
        if current.state != "running":
            raise DockerRuntimeError(f"runtime {key!r} 未运行")
        args = ["exec"]
        if user:
            args.extend(["--user", user])
        if command and command[0] == "mkdir":
            path = command[-1]
            # /workspace is chowned to pi by the image init, so workspace prep
            # runs as pi itself — no root, no chown, no extra capabilities.
            args.extend([
                "--user", "10001:10001",
                current.container_id or current.name,
                "mkdir", "-p", path,
            ])
            return self._run(args, timeout=timeout)
        for name, value in (env or {}).items():
            args.extend(["-e", f"{name}={value}"])
        if workdir:
            args.extend(["-w", workdir])
        args.extend([current.container_id or current.name, *command])
        return self._run(args, timeout=timeout)
