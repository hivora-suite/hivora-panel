import io
import json
import os
import sqlite3
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from helpers import API, admin, code, wait_job

from hivora.backups.models import BackupSchedule
from hivora.backups.service import ENGINES, InvalidBackupError, engine, extract, layer_paths
from hivora.core.schedule import next_run
from hivora.docker_gateway import ContainerInfo, ContainerState, Mount

PARIS = ZoneInfo("Europe/Paris")


def test_next_run_in_local_time() -> None:
    at = datetime(2026, 9, 28, 1, 30, tzinfo=UTC)  # 03:30 in Paris (UTC+2), a Monday
    daily = BackupSchedule(frequency="daily", hour=4, minute=0)
    assert next_run(daily, at, PARIS) == datetime(2026, 9, 28, 2, 0, tzinfo=UTC)
    later = datetime(2026, 9, 28, 2, 0, tzinfo=UTC)  # exactly 04:00: the next day
    assert next_run(daily, later, PARIS) == datetime(2026, 9, 29, 2, 0, tzinfo=UTC)
    weekly = BackupSchedule(frequency="weekly", hour=4, minute=0, weekday=6)  # Sunday
    assert next_run(weekly, at, PARIS) == datetime(2026, 10, 4, 2, 0, tzinfo=UTC)
    hourly = BackupSchedule(frequency="hours", every_hours=6)
    assert next_run(hourly, at, PARIS) == datetime(2026, 9, 28, 7, 30, tzinfo=UTC)
    # Winter time: 04:00 in Paris is 03:00 UTC.
    winter = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
    assert next_run(daily, winter, PARIS) == datetime(2026, 11, 3, 3, 0, tzinfo=UTC)


def _legacy(dest: Path, volumes: dict[str, Path]) -> None:
    """A backup as made before format 2: a tar.gz of the template's volume folders."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tar:
        for name, path in volumes.items():
            tar.add(path, arcname=name)


def test_legacy_backups_still_extract_and_refuse_strangers(tmp_path: Path) -> None:
    base = tmp_path / "srv" / "cube"
    data = base / "data"
    (data / "world").mkdir(parents=True)
    (data / "world" / "level.dat").write_bytes(b"v1")
    if os.getuid() == 0:
        os.chown(data / "world" / "level.dat", 1000, 1000)
    dest = tmp_path / "backups" / "cube.tar.gz"
    _legacy(dest, {"data": data})

    (data / "world" / "level.dat").write_bytes(b"v2")
    (data / "new.txt").write_text("created after the backup")
    assert extract(dest, base, {"data": data}) == ["data"]
    assert (data / "world" / "level.dat").read_bytes() == b"v1"
    assert not (data / "new.txt").exists()
    if os.getuid() == 0:
        assert (data / "world" / "level.dat").stat().st_uid == 1000

    evil = tmp_path / "evil.tar.gz"
    with tarfile.open(evil, "w:gz") as tar:
        body = b"x"
        info = tarfile.TarInfo("data/../../escape.txt")
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    with pytest.raises(tarfile.OutsideDestinationError):
        extract(evil, base, {"data": data})
    with pytest.raises(InvalidBackupError):
        extract(dest, base, {"other": data})


def test_engines_and_files_written_outside_volumes() -> None:
    assert engine("postgres:17-alpine") == "postgres"
    assert engine("docker.io/tensorchord/pgvecto-rs:pg16@sha256:ab") == "postgres"
    assert engine("mariadb:11") == engine("mysql:8") == "mysql"
    assert engine("phpmyadmin:5") is None and engine("vaultwarden/server:1") is None
    changes = [("/etc", 0), ("/etc/app.conf", 1), ("/opt/plugins", 1), ("/opt/plugins/a", 1),
               ("/data", 1), ("/var/log/app.log", 1), ("/tmp/x", 1), ("/usr/bin/tool", 0),
               ("/usr", 0), ("/usr/bin", 0), ("/srv", 0), ("/srv/data", 1)]  # fmt: skip
    # Mounts (and the folders above them) are not the layer's; logs and /tmp neither.
    assert layer_paths(changes, ["/data", "/srv/data"]) == [
        "/etc/app.conf", "/opt/plugins", "/usr/bin/tool",
    ]  # fmt: skip


def _containers(rt: Any, slug: str, *, db: bool = False) -> dict[str, Path]:
    """The app's containers in the fake Docker; each one's file system is a folder."""
    gw = rt.apps.gateway
    root = rt.settings.volumes_root / slug  # so that the bind /data is the app's data folder
    labels = {"com.docker.compose.project": slug, "io.hivora.app": slug}
    gw.put(ContainerInfo(
        id="web", name=f"{slug}-server-1", image="vaultwarden/server:1",
        state=ContainerState.RUNNING,
        labels={**labels, "com.docker.compose.service": "server"},
        mounts=(Mount("bind", "/data", str(root / "data")),
                Mount("volume", "/cache", "/var/lib/docker/volumes/x", f"{slug}_cache"),
                Mount("bind", "/etc/localtime", "/etc/localtime", rw=False)),
    ))  # fmt: skip
    gw.roots["web"] = root
    gw.layer_changes["web"] = [("/etc", 0), ("/etc/app.conf", 1)]
    roots = {"web": root}
    if db:
        gw.put(ContainerInfo(
            id="db", name=f"{slug}-db-1", image="postgres:17", state=ContainerState.RUNNING,
            labels={**labels, "com.docker.compose.service": "db"},
            mounts=(Mount("volume", "/var/lib/postgresql/data", "", f"{slug}_db"),),
        ))  # fmt: skip
        gw.roots["db"] = roots["db"] = rt.settings.data_dir / "fake-db"
    return roots


def _manifest(path: Path) -> dict[str, Any]:
    with tarfile.open(path) as tar:
        member = tar.extractfile("manifest.json")
        assert member is not None
        return dict(json.load(member))


def test_backup_holds_every_mount_and_the_layer_and_restores_them(client: Any) -> None:
    admin(client)
    body = {"template": "vaultwarden", "name": "Coffre", "inputs": {"web_port": 8090}}
    deployed = client.post(f"{API}/apps", json=body).json()
    assert wait_job(client, deployed["job"]["id"])["status"] == "succeeded"
    app_id = deployed["app"]["id"]
    rt = client.app.state.runtime

    # No container yet: nothing Docker shows, nothing to back up.
    assert client.get(f"{API}/apps/{app_id}/backups").json()["items"] == []
    refused = client.post(f"{API}/apps/{app_id}/backups")
    assert refused.status_code == 409 and code(refused) == "nothing_to_back_up"

    root = _containers(rt, "coffre")["web"]
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "data" / "db.sqlite3").write_text("first")
    (root / "cache").mkdir(parents=True, exist_ok=True)
    (root / "cache" / "index").write_text("named volume")  # out of Hivora's own folders
    (root / "etc").mkdir(exist_ok=True)
    (root / "etc" / "app.conf").write_text("written in the container")

    items = client.get(f"{API}/apps/{app_id}/backups").json()["items"]
    assert [(i["key"], i["kind"], i["included"]) for i in items] == [
        ("server:/data", "bind", True), ("server:/cache", "volume", True),
        ("server:layer", "layer", True),
    ]  # fmt: skip
    job = client.post(f"{API}/apps/{app_id}/backups").json()
    assert job["kind"] == "backup" and wait_job(client, job["id"])["status"] == "succeeded"
    [first] = client.get(f"{API}/apps/{app_id}/backups").json()["backups"]
    assert first["status"] == "ok" and first["size"] > 0 and not first["scheduled"]
    download = client.get(f"{API}/apps/{app_id}/backups/{first['id']}/download")
    assert download.status_code == 200 and download.headers["content-type"] == "application/x-tar"
    path = rt.backups.root / "coffre" / first["name"]
    assert [(i["kind"], i["path"]) for i in _manifest(path)["items"]] == [
        ("bind", "/data"), ("volume", "/cache"), ("layer", "/etc/app.conf"),
    ]  # fmt: skip

    (root / "data" / "db.sqlite3").write_text("changed")
    (root / "data" / "new.txt").write_text("created after the backup")
    (root / "cache" / "index").write_text("changed")
    (root / "etc" / "app.conf").write_text("changed")
    job = client.post(f"{API}/apps/{app_id}/backups/{first['id']}/restore").json()
    assert wait_job(client, job["id"])["status"] == "succeeded"
    assert (root / "data" / "db.sqlite3").read_text() == "first"
    assert not (root / "data" / "new.txt").exists()  # the bind folder was emptied first
    assert (root / "cache" / "index").read_text() == "named volume"
    assert rt.apps.gateway.removed_volumes == ["coffre_cache"]  # recreated empty by compose
    assert (root / "etc" / "app.conf").read_text() == "written in the container"

    # A cache left out by hand stays out; an unknown key is refused.
    put = client.put(f"{API}/apps/{app_id}/backups/content", json={"server:/cache": False})
    assert [i["included"] for i in put.json()] == [True, False, True]
    bad = client.put(f"{API}/apps/{app_id}/backups/content", json={"server:/nope": False})
    assert bad.status_code == 422
    job = client.post(f"{API}/apps/{app_id}/backups").json()
    assert wait_job(client, job["id"])["status"] == "succeeded"
    newest = client.get(f"{API}/apps/{app_id}/backups").json()["backups"][0]
    kept = _manifest(rt.backups.root / "coffre" / newest["name"])["items"]
    assert "/cache" not in [i["path"] for i in kept]

    schedule = {"enabled": True, "frequency": "daily", "hour": 4, "minute": 0, "keep": 1}
    assert client.put(f"{API}/apps/{app_id}/backups/schedule", json=schedule).status_code == 200
    assert client.get(f"{API}/apps/{app_id}/backups").json()["next_run_at"] is not None
    for _ in range(2):  # two scheduled runs; retention keeps the newest one
        with sqlite3.connect(rt.settings.db_path) as db:
            db.execute("UPDATE backup_schedule SET next_run_at = '2000-01-01 00:00:00.000000'")
        client.portal.call(rt.backups.tick)
        pending = [j for j in client.get(f"{API}/jobs").json() if j["kind"] == "backup"]
        wait_job(client, pending[0]["id"])
    rows = client.get(f"{API}/apps/{app_id}/backups").json()["backups"]
    assert [b["scheduled"] for b in rows].count(True) == 1 and len(rows) == 3

    assert client.delete(f"{API}/apps/{app_id}/backups/{first['id']}").status_code == 204
    gone = client.get(f"{API}/apps/{app_id}/backups/{first['id']}/download")
    assert gone.status_code == 404 and code(gone) == "backup_not_found"


def test_a_running_database_is_dumped_and_loaded_back(client: Any) -> None:
    admin(client)
    body = {"template": "vaultwarden", "name": "Coffre", "inputs": {"web_port": 8092}}
    deployed = client.post(f"{API}/apps", json=body).json()
    assert wait_job(client, deployed["job"]["id"])["status"] == "succeeded"
    app_id = deployed["app"]["id"]
    rt = client.app.state.runtime
    roots = _containers(rt, "coffre", db=True)
    for folder in ("data", "cache", "etc"):
        (roots["web"] / folder).mkdir(parents=True, exist_ok=True)
    (roots["web"] / "etc" / "app.conf").write_text("x")
    (roots["db"] / "tmp").mkdir(parents=True)
    (roots["db"] / "tmp" / "hivora-dump.sql").write_text("CREATE TABLE t ();")  # pg_dumpall's
    gw = rt.apps.gateway
    db = next(i for i in client.get(f"{API}/apps/{app_id}/backups").json()["items"]
              if i["service"] == "db")  # fmt: skip
    assert db["engine"] == "postgres"

    schedule = {"enabled": False, "stop": False}  # the app keeps running
    assert client.put(f"{API}/apps/{app_id}/backups/schedule", json=schedule).status_code == 200
    job = client.post(f"{API}/apps/{app_id}/backups").json()
    assert wait_job(client, job["id"])["status"] == "succeeded"
    assert ENGINES["postgres"]["dump"] in gw.exec_calls
    [made] = client.get(f"{API}/apps/{app_id}/backups").json()["backups"]
    items = _manifest(rt.backups.root / "coffre" / made["name"])["items"]
    assert [(i["service"], i["kind"], bool(i["part"])) for i in items][:2] == [
        ("db", "dump", True), ("db", "volume", False),  # its files: emptied, not copied
    ]  # fmt: skip

    (roots["db"] / "tmp" / "hivora-dump.sql").unlink()
    job = client.post(f"{API}/apps/{app_id}/backups/{made['id']}/restore").json()
    assert wait_job(client, job["id"])["status"] == "succeeded"
    assert "coffre_db" in gw.removed_volumes
    assert ENGINES["postgres"]["ready"] in gw.exec_calls
    assert ENGINES["postgres"]["load"] in gw.exec_calls
    assert (roots["db"] / "tmp" / "hivora-dump.sql").read_text() == "CREATE TABLE t ();"


def test_backups_made_before_restore_their_volumes(client: Any) -> None:
    from hivora.backups.models import Backup

    admin(client)
    body = {"template": "vaultwarden", "name": "Coffre", "inputs": {"web_port": 8093}}
    deployed = client.post(f"{API}/apps", json=body).json()
    assert wait_job(client, deployed["job"]["id"])["status"] == "succeeded"
    app_id = deployed["app"]["id"]
    rt = client.app.state.runtime
    data = rt.settings.volumes_root / "coffre" / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "db.sqlite3").write_text("old format")
    old = rt.backups.root / "coffre" / "coffre-20261101-040000.tar.gz"
    _legacy(old, {"data": data})
    (data / "db.sqlite3").write_text("changed")

    async def insert() -> int:
        async with rt.sessions() as session, session.begin():
            row = Backup(app_id=app_id, created_at=datetime(2026, 11, 1, 4, tzinfo=UTC),
                         status="ok", size=1, path=str(old))  # fmt: skip
            session.add(row)
            await session.flush()
            return row.id

    backup_id = client.portal.call(insert)
    job = client.post(f"{API}/apps/{app_id}/backups/{backup_id}/restore").json()
    assert wait_job(client, job["id"])["status"] == "succeeded"
    assert (data / "db.sqlite3").read_text() == "old format"


def test_backups_overview_lists_newest_first_and_404s_unknown_apps(client: Any) -> None:
    """GET /apps/{id}/backups, pinned before its SQL moves into BackupService."""
    from datetime import timedelta

    from hivora.backups.models import Backup

    admin(client)
    body = {"template": "vaultwarden", "name": "Coffre", "inputs": {"web_port": 8091}}
    deployed = client.post(f"{API}/apps", json=body).json()
    assert wait_job(client, deployed["job"]["id"])["status"] == "succeeded"
    app_id = deployed["app"]["id"]
    rt = client.app.state.runtime

    # No schedule yet: the defaults, no next run, the server's time zone.
    empty = client.get(f"{API}/apps/{app_id}/backups").json()
    assert empty == {"schedule": {"enabled": False, "frequency": "daily", "hour": 4,
                                  "minute": 0, "weekday": 0, "every_hours": 6, "keep": 7,
                                  "stop": True},
                     "next_run_at": None, "timezone": rt.settings.timezone,
                     "items": [], "backups": []}  # fmt: skip

    # Rows inserted out of time order: the list follows created_at, newest first.
    base = datetime(2026, 9, 1, 12, tzinfo=UTC)

    async def insert() -> None:
        async with rt.sessions() as session, session.begin():
            for hours, scheduled, status in ((3, True, "ok"), (1, False, "failed"),
                                             (2, False, "ok")):  # fmt: skip
                session.add(Backup(app_id=app_id, created_at=base + timedelta(hours=hours),
                                   scheduled=scheduled, status=status, size=hours * 10,
                                   path=f"/backups/coffre/b{hours}.tar.gz"))  # fmt: skip

    client.portal.call(insert)
    rows = client.get(f"{API}/apps/{app_id}/backups").json()["backups"]
    assert [b["name"] for b in rows] == ["b3.tar.gz", "b2.tar.gz", "b1.tar.gz"]
    assert [b["id"] for b in rows] != sorted(b["id"] for b in rows)  # not the id order
    assert [(b["scheduled"], b["status"], b["size"]) for b in rows] == [
        (True, "ok", 30), (False, "ok", 20), (False, "failed", 10),
    ]  # fmt: skip

    missing = client.get(f"{API}/apps/999999/backups")
    assert missing.status_code == 404 and code(missing) == "app_not_found"
