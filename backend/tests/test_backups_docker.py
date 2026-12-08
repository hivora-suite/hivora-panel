"""Backups against a real Engine: archives of a named volume, a bind folder and a
container's own files, and a Postgres dump loaded into a fresh server.

Skipped when Docker is unreachable. Uses small public images (alpine, postgres).
"""

import secrets
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hivora.backups.service import DUMP, ENGINES, layer_paths
from hivora.compose_runner import ComposeRunner
from hivora.docker_gateway import DockerUnavailableError
from hivora.docker_gateway.local import LocalDockerGateway

pytestmark = pytest.mark.docker

WRITE = (
    '["sh", "-c", "echo written > /etc/app.conf; mkdir -p /data/sub; echo v1 > /data/sub/f;'
    ' chown -R 1234:5678 /data/sub; echo bound > /bind/b; sleep 3600"]'
)
COMPOSE = """\
services:
  app:
    image: alpine:3.22
    command: {command}
    volumes: [data:/data, {bind}:/bind]
  db:
    image: postgres:17-alpine
    environment: {{POSTGRES_PASSWORD: example, POSTGRES_USER: hv}}
    volumes: [db:/var/lib/postgresql/data]
volumes: {{data: {{}}, db: {{}}}}
"""


@pytest.fixture
async def gateway() -> AsyncIterator[LocalDockerGateway]:
    gw = LocalDockerGateway()
    try:
        await gw.ping()
    except DockerUnavailableError:
        await gw.close()
        pytest.skip("Docker is not reachable")
    yield gw
    await gw.close()


async def _ready(gw: LocalDockerGateway, cid: str) -> None:
    import asyncio

    for _ in range(60):
        if (await gw.exec_run(cid, ENGINES["postgres"]["ready"]))[0] == 0:
            return
        await asyncio.sleep(1)
    raise AssertionError("postgres did not start")


async def test_archives_and_dump_round_trip(gateway: LocalDockerGateway, tmp_path: Path) -> None:
    import asyncio

    slug = f"bk-{secrets.token_hex(4)}"
    bind = tmp_path / "bind"
    bind.mkdir()
    runner = ComposeRunner(tmp_path / "apps")
    runner.write(slug, COMPOSE.format(bind=bind, command=WRITE))
    gw = gateway

    async def by_service() -> dict[str, str]:
        found = await gw.list_containers({"com.docker.compose.project": slug})
        return {c.labels["com.docker.compose.service"]: c.id for c in found}

    try:
        await runner.up(slug, wait=False)
        ids = await by_service()
        app = await gw.get_container(ids["app"])
        assert {(m.kind, m.target, m.rw) for m in app.mounts} == {
            ("volume", "/data", True), ("bind", "/bind", True),
        }  # fmt: skip
        assert next(m for m in app.mounts if m.kind == "volume").name == f"{slug}_data"
        await asyncio.sleep(2)  # the command has written its files
        assert "/etc/app.conf" in layer_paths(
            await gw.changes(ids["app"]), [m.target for m in app.mounts]
        )

        # Postgres: a table, dumped while it runs.
        await _ready(gw, ids["db"])
        sql = "CREATE TABLE kept (v int); INSERT INTO kept VALUES (42);"
        create = ["psql", "-U", "hv", "-d", "hv", "-c", sql]
        assert (await gw.exec_run(ids["db"], create))[0] == 0
        assert (await gw.exec_run(ids["db"], ENGINES["postgres"]["dump"]))[0] == 0

        await runner.stop(slug)
        parts = {
            p: tmp_path / f"{i}.tar.gz" for i, p in enumerate(["/data", "/bind", "/etc/app.conf"])
        }
        for path, part in parts.items():
            assert await gw.get_archive(ids["app"], path, part) > 0
        dump = tmp_path / "dump.tar.gz"
        await gw.get_archive(ids["db"], DUMP, dump)
        with tarfile.open(parts["/data"]) as tar:
            owned = tar.getmember("data/sub/f")
            assert (owned.uid, owned.gid) == (1234, 5678)

        # From scratch: no containers, no volumes; then created, not started.
        await runner.down(slug)
        assert await gw.remove_volume(f"{slug}_data") and await gw.remove_volume(f"{slug}_db")
        assert not await gw.remove_volume(f"{slug}_data")
        for f in bind.iterdir():
            f.unlink()
        runner.write(slug, COMPOSE.format(bind=bind, command='["sleep", "3600"]'))  # writes none
        await runner.create(slug)
        ids = await by_service()
        for path, part in parts.items():
            await gw.put_archive(ids["app"], path.rsplit("/", 1)[0] or "/", part)
        await runner.up(slug, wait=False, services=["db"])
        await _ready(gw, ids["db"])
        await gw.put_archive(ids["db"], "/tmp", dump)
        code, out = await gw.exec_run(ids["db"], ENGINES["postgres"]["load"])
        assert code == 0, out
        await runner.up(slug, wait=False)
        await asyncio.sleep(1)

        check = ["sh", "-c", "cat /data/sub/f /bind/b /etc/app.conf; stat -c %u:%g /data/sub/f"]
        code, out = await gw.exec_run(ids["app"], check)
        assert out.split() == ["v1", "bound", "written", "1234:5678"], out
        query = ["psql", "-U", "hv", "-d", "hv", "-tAc", "SELECT v FROM kept"]
        assert (await gw.exec_run(ids["db"], query))[1].strip() == "42"
    finally:
        await runner.down(slug, remove_volumes=True)
