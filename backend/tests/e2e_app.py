"""ASGI factory for the frontend end-to-end tests: real API and UI, fake Docker.

uvicorn --factory e2e_app:app --app-dir tests   (settings from HIVORA_* env)
"""

import json
import os
import sys
from pathlib import Path
from typing import Any

from fake_teamspeak import FakeTeamSpeak
from fastapi import FastAPI

from hivora.core.config import Settings
from hivora.core.events import Event
from hivora.docker_gateway import (
    ContainerInfo,
    ContainerState,
    Mount,
    PublishedPort,
    StatsSample,
)
from hivora.docker_gateway.fake import FakeDockerGateway
from hivora.hostfw.service import HOST
from hivora.main import create_app
from hivora.runtime import Runtime
from hivora.system import host_updates as hu

FAKE_COMPOSE = [sys.executable, str(Path(__file__).parent / "fake_compose.py")]
# The host's routing table as the agent would read it: a LAN, a Docker bridge, the default
# route. The routes Hivora sets (proto 241) are kept in memory, changed by replace and del.
HOST_TABLE = [
    {"dst": "default", "gateway": "192.168.1.1", "dev": "eth0", "protocol": "dhcp"},
    {"dst": "172.18.0.0/16", "dev": "br-1", "protocol": "kernel", "scope": "link"},
    {"dst": "192.168.1.0/24", "dev": "eth0", "protocol": "kernel", "scope": "link"},
]


def fake_ip(gateway: FakeDockerGateway) -> None:
    """``ip`` on the host, behind the fake host agent (only what the static routes use)."""
    marked: dict[str, dict[str, Any]] = {}
    real = gateway.exec_run

    async def exec_run(
        container_id: str, cmd: list[str], user: str | None = None, stdin: bytes | None = None
    ) -> tuple[int, str]:
        argv = cmd[len(HOST) :]
        if argv == ["ip", "-j", "route"]:
            return 0, json.dumps(HOST_TABLE + list(marked.values()))
        if argv == ["ip", "-j", "route", "show", "proto", "241"]:
            return 0, json.dumps(list(marked.values()))
        if argv[:3] == ["ip", "route", "replace"]:
            marked[argv[3]] = {"dst": argv[3].removesuffix("/32"), "gateway": argv[5]}
            return 0, ""
        if argv[:3] == ["ip", "route", "del"]:
            marked.pop(argv[3], None)
            return 0, ""
        if argv == hu.SIMULATE:  # the host's packages: two upgrades, one a security fix
            return 0, ("Inst openssl [3.0.15-1] (3.0.17-1 Debian-Security:12/stable-security)\n"
                       "Inst tzdata [2024b-0] (2025b-0 Debian:12.12/stable [all])\n")  # fmt: skip
        if argv == hu.UNIT_SHOW:
            return 0, "SubState=exited\nResult=success\nExecMainStatus=0\n"
        return await real(container_id, cmd, user, stdin)

    gateway.exec_run = exec_run  # type: ignore[method-assign]


def _binds(runtime: Runtime, slug: str) -> tuple[Mount, ...]:
    """The app's folders as its container mounts them (what backups read)."""
    import sqlite3

    with sqlite3.connect(runtime.settings.db_path) as db:
        rows = db.execute(
            "SELECT v.source, v.target, v.read_only FROM volume_mount v JOIN service s"
            " ON s.id = v.service_id JOIN application a ON a.id = s.app_id WHERE a.slug = ?",
            (slug,),
        ).fetchall()
    return tuple(Mount("bind", target, source, rw=not ro) for source, target, ro in rows)


def app() -> FastAPI:
    gateway = FakeDockerGateway()
    fake_ip(gateway)
    FakeTeamSpeak().install(gateway)  # any TeamSpeak app's ServerQuery
    runtime = Runtime.build(
        Settings(changelog_path=Path(__file__).parents[2] / "CHANGELOG.md"),  # the notes pop-up
        gateway=gateway,
        compose_cmd=FAKE_COMPOSE,
        compose_env={"FAKE_COMPOSE_MODE": "ok"},
    )
    publish = runtime.bus.publish

    def with_fake_containers(topic: str, **payload: Any) -> Event:
        # Emulate Docker: a deployed app gets a running main container, so pages
        # that only work on running apps (console) are exercised end to end.
        slug = payload.get("app")
        if topic == "app.deployed":
            gateway.put(ContainerInfo(
                id=f"ctr-{slug}", name=f"{slug}-server-1", image="fake",
                state=ContainerState.RUNNING,
                labels={"io.hivora.app": str(slug), "com.docker.compose.service": "server",
                        "com.docker.compose.project": str(slug)},
                mounts=_binds(runtime, str(slug)),
            ), "start")  # fmt: skip
            gateway.roots[f"ctr-{slug}"] = runtime.settings.data_dir / "fake-fs" / str(slug)
            gateway.stats[f"ctr-{slug}"] = StatsSample(25.0, 300 * 1024**2, 2 * 1024**3, 0, 0)
        elif topic == "app.removed" and f"ctr-{slug}" in gateway.containers:
            gateway.remove(f"ctr-{slug}")
        return publish(topic, **payload)

    runtime.bus.publish = with_fake_containers  # type: ignore[method-assign]
    runtime.releases.fetch = fake_github  # never the network during the e2e tests
    if os.environ.get("HIVORA_E2E_DEMO"):  # the README's screenshots (e2e/screenshots)
        demo(runtime, gateway)
    return create_app(runtime=runtime)


def demo(runtime: Runtime, gateway: FakeDockerGateway) -> None:
    """A panel as installed: its own container on the LAN, a panel backup, Docker's version,
    up to date (the health card all green, no dot)."""
    from hivora.__main__ import self_signed  # the image's certificate, as at a real start

    self_signed(runtime.settings.data_dir / "tls", ["localhost"])
    lan = "192.168.1.10"  # an example address, not this machine's
    gateway.put(ContainerInfo(id="hivora-demo", name="hivora", image="hivora",
                              state=ContainerState.RUNNING, labels={"io.hivora.self": "true"},
                              ports=(PublishedPort(8443, "tcp", lan, 8443),)))  # fmt: skip

    async def version() -> str:
        return "27.3.1"

    async def no_release(url: str, headers: dict[str, str]) -> tuple[int, Any]:
        return 200, []

    gateway.ping = version  # type: ignore[method-assign]
    runtime.releases.fetch = no_release
    backups = runtime.settings.data_dir / "backups" / "_hivora"
    backups.mkdir(parents=True, exist_ok=True)
    (backups / "panel-demo-r0024.tar.gz").write_bytes(b"")


async def fake_github(url: str, headers: dict[str, str]) -> tuple[int, Any]:
    """GitHub Releases as the e2e tests see them: a stable release, a newer candidate."""
    page = "https://github.com/hivora-suite/hivora-panel/releases/tag/"
    return 200, [
        {"tag_name": "v9.1.0", "prerelease": False, "draft": False, "html_url": page + "v9.1.0",
         "published_at": "2026-10-20T10:00:00Z", "body": "### Ajouté\n\n- Tout ce qui manquait."},
        {"tag_name": "v9.2.0-rc.1", "prerelease": True, "draft": False,
         "html_url": page + "v9.2.0-rc.1", "published_at": "2026-10-25T10:00:00Z",
         "body": "Candidate"},
    ]  # fmt: skip
