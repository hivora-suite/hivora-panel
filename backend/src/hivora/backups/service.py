"""Back up an app as Docker runs it, whatever its shape; restore it.

What a backup holds comes from Docker, not from the template: every writable mount of
every container of the app (bind folders, named and anonymous volumes), plus the files
written in a container's own layer, outside any volume. Template volumes marked
`backup: false` (caches, media) stay out by default; each item can be kept or left
out by hand. Contents travel through the Engine's archive API (owners kept), so a
volume Hivora cannot see on disk is saved the same way as a folder it can.

When the app keeps running during a backup, a known database (Postgres, MySQL,
MariaDB) is dumped instead of copied: its files would not be consistent.

Restoring recreates the containers from scratch (`down`, the app's named volumes
removed, `create`), then puts each archive back in place, loads the dumps, and starts
the app again. Both run in the app's job lane, so they never overlap with a deploy.

Archives: one uncompressed tar holding `manifest.json` and one `NN.tar.gz` per item.
Backups made before (`.tar.gz` of the template's volumes) still restore.
"""

import asyncio
import json
import logging
import posixpath
import re
import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hivora.apps.core import get_app, latest_revision
from hivora.apps.models import Application, DesiredState, Origin
from hivora.apps.service import AppService
from hivora.backups.models import Backup, BackupSchedule
from hivora.core.errors import ConflictError, NotFoundError, ValidationError
from hivora.core.schedule import local_zone, next_run
from hivora.docker_gateway import ContainerInfo, DockerGateway
from hivora.jobs import Job, JobContext, JobKind

logger = logging.getLogger(__name__)

FORMAT = 2
# Mounts that are the host's, never the app's data.
SYSTEM_TARGETS = {"/etc/localtime", "/etc/timezone", "/etc/hosts", "/etc/hostname",
                  "/etc/resolv.conf", "/var/run/docker.sock", "/run/docker.sock"}  # fmt: skip
# Changes of a container's own layer that are not data.
LAYER_SKIP = ("/tmp", "/var/tmp",  # noqa: S108 "/run", "/var/run", "/proc", "/sys", "/dev", "/var/cache",
              "/var/log", "/root/.cache", "/root/.npm", "/etc/hosts", "/etc/hostname",
              "/etc/resolv.conf", "/etc/mtab")  # fmt: skip
# ponytail: one archive call per changed path; beyond this, declare a volume instead.
LAYER_MAX = 200
DUMP = "/tmp/hivora-dump.sql"  # noqa: S108 (in the database's container)
# Fixed commands run in the database's own container (no user input; passwords stay in
# the container's environment). Restored on a freshly initialized server.
ENGINES: dict[str, dict[str, list[str]]] = {
    "postgres": {
        "ready": ["pg_isready", "-h", "127.0.0.1"],
        "dump": ["sh", "-c", f'pg_dumpall -U "${{POSTGRES_USER:-postgres}}" > {DUMP}'],
        "load": [
            "sh",
            "-c",
            f'psql -q -U "${{POSTGRES_USER:-postgres}}" -d postgres -f {DUMP}; '
            f"s=$?; rm -f {DUMP}; exit $s",
        ],
    },
    "mysql": {
        "ready": [
            "sh",
            "-c",
            'export MYSQL_PWD="${MARIADB_ROOT_PASSWORD:-$MYSQL_ROOT_PASSWORD}"; '
            "$(command -v mariadb-admin || echo mysqladmin) "
            "ping -uroot -h 127.0.0.1 --protocol=tcp",
        ],
        "dump": [
            "sh",
            "-c",
            'export MYSQL_PWD="${MARIADB_ROOT_PASSWORD:-$MYSQL_ROOT_PASSWORD}"; '
            "$(command -v mariadb-dump || echo mysqldump) -uroot --all-databases "
            f"--single-transaction --routines --events > {DUMP}",
        ],
        "load": [
            "sh",
            "-c",
            'export MYSQL_PWD="${MARIADB_ROOT_PASSWORD:-$MYSQL_ROOT_PASSWORD}"; '
            f"$(command -v mariadb || echo mysql) -uroot < {DUMP}; "
            f"s=$?; rm -f {DUMP}; exit $s",
        ],
    },
}


class BackupNotFoundError(NotFoundError):
    code = "backup_not_found"


class NothingToBackUpError(ConflictError):
    code = "nothing_to_back_up"


class InvalidBackupError(ValidationError):
    code = "invalid_backup"


def engine(image: str) -> str | None:
    """The database engine an image runs, None for anything else."""
    name = image.split("@")[0].rsplit("/", 1)[-1].split(":")[0].lower()
    if name.startswith(("postgres", "postgis", "pgvecto")):
        return "postgres"
    if name.startswith(("mysql", "mariadb")):
        return "mysql"
    return None


def layer_paths(changes: list[tuple[str, int]], mounts: list[str]) -> list[str]:
    """Data written in a container's layer: the added folders and files, top-most only,
    and changed files; never a mount, its parents' metadata or system paths."""
    kept = {p: k for p, k in changes if k in (0, 1)}

    def skipped(p: str) -> bool:
        return any(p == s or p.startswith(s + "/") for s in (*LAYER_SKIP, *mounts)) or any(
            m.startswith(p + "/") for m in mounts
        )

    out = []
    for p, k in sorted(kept.items()):
        if skipped(p) or kept.get(posixpath.dirname(p)) == 1:
            continue  # under an added folder: archived with it
        if k == 0 and any(q.startswith(p + "/") for q in kept):
            continue  # a folder whose content changed, not data itself
        out.append(p)
    return out


@dataclass
class Item:
    """One thing a backup holds: a mount, a container's own files, or a database dump."""

    key: str  # "<service>:<path>", or "<service>:layer"
    service: str
    kind: str  # bind, volume, layer, dump
    path: str  # in the container ("" for the layer)
    source: str = ""  # bind: host path; volume: its name
    included: bool = True
    default: bool = True  # included unless chosen otherwise
    engine: str | None = None  # the service is a known database


def extract(src: Path, base: Path, volumes: dict[str, Path]) -> list[str]:
    """Restore a backup made before format 2: each volume folder under ``base``."""
    with tarfile.open(src, "r:gz") as tar:
        members = tar.getmembers()
        tops = {m.name.split("/", 1)[0] for m in members}
        if unknown := tops - set(volumes):
            raise InvalidBackupError("the archive holds unknown volumes", volumes=sorted(unknown))
        for name in tops:
            _empty(volumes[name])
        # "tar" filter: no absolute paths, no escaping links; owners kept (numeric).
        tar.extractall(base, numeric_owner=True, filter="tar")
    return sorted(tops)


def _empty(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _pack(parts: Path, dest: Path) -> int:
    """The finished backup: one tar of the manifest and the parts, written atomically."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    with tarfile.open(tmp, "w") as tar:
        for f in sorted(parts.iterdir()):
            tar.add(f, arcname=f.name)
    tmp.replace(dest)
    return dest.stat().st_size


def _unpack(src: Path, into: Path) -> dict[str, Any]:
    with tarfile.open(src, "r:") as tar:
        tar.extractall(into, filter="data")
    manifest: dict[str, Any] = json.loads((into / "manifest.json").read_text())
    if manifest.get("format") != FORMAT:
        raise InvalidBackupError("unknown backup format", format=manifest.get("format"))
    return manifest


class BackupService:
    def __init__(self, apps: AppService) -> None:
        self.apps = apps
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def root(self) -> Path:
        return self.apps.settings.data_dir / "backups"

    @property
    def tz(self) -> ZoneInfo:
        return local_zone(self.apps.settings.timezone)

    @property
    def docker(self) -> DockerGateway:
        assert self.apps.gateway is not None
        return self.apps.gateway

    def register(self) -> None:
        self.apps.jobs.register(JobKind.BACKUP, self.run_backup)
        self.apps.jobs.register(JobKind.BACKUP_RESTORE, self.run_restore)

    async def containers(self, slug: str) -> dict[str, ContainerInfo]:
        """The app's containers by service (compose project = slug)."""
        found = await self.docker.list_containers({"com.docker.compose.project": slug})
        out: dict[str, ContainerInfo] = {}
        for c in sorted(found, key=lambda c: c.name):
            out.setdefault(c.labels.get("com.docker.compose.service", c.name), c)
        return out

    async def plan(self, app: Application, choices: dict[str, Any] | None = None) -> list[Item]:
        """What a backup of the app holds now, from its containers as Docker runs them."""
        if app.origin is Origin.ADOPTED:
            return []  # its compose file is not Hivora's: converted first
        caches = {v.source for s in app.services for v in s.volumes if not v.backup}
        items: list[Item] = []
        for name, c in (await self.containers(app.slug)).items():
            db = engine(c.image)
            mounts = [m for m in c.mounts if m.rw and m.kind in ("bind", "volume")
                      and m.target not in SYSTEM_TARGETS
                      and not m.source.endswith("docker.sock")]  # fmt: skip
            for m in mounts:
                default = m.source not in caches
                items.append(Item(key=f"{name}:{m.target}", service=name, kind=m.kind,
                                  path=m.target, source=m.name or m.source, default=default,
                                  engine=db))  # fmt: skip
            changes = await self.docker.changes(c.id)
            if layer_paths(changes, [m.target for m in c.mounts]):
                items.append(Item(key=f"{name}:layer", service=name, kind="layer", path="",
                                  engine=db))  # fmt: skip
        for it in items:
            it.included = bool((choices or {}).get(it.key, it.default))
        return items

    async def _choices(self, app_id: int) -> dict[str, Any]:
        async with self.apps.sessions() as session:
            row = await session.get(BackupSchedule, app_id)
            return dict(row.choices or {}) if row else {}

    # --- requests (API) ---------------------------------------------------
    async def request(self, app_id: int, *, scheduled: bool = False) -> Job:
        s = self.apps
        async with s.sessions() as session:
            app = await s.get(session, app_id)
        if not any(i.included for i in await self.plan(app, await self._choices(app_id))):
            raise NothingToBackUpError("this app has no data to back up", slug=app.slug)
        async with s.sessions() as session, session.begin():
            app = await s.get(session, app_id)
            now = s.clock.now()
            path = self.root / app.slug / f"{app.slug}-{now:%Y%m%d-%H%M%S}.tar"
            backup = Backup(app_id=app.id, created_at=now, scheduled=scheduled, path=str(path))
            session.add(backup)
            await session.flush()
            schedule = await session.get(BackupSchedule, app.id)
            job = s.jobs.add(session, JobKind.BACKUP, app_id=app.id, app_slug=app.slug,
                             params={"backup_id": backup.id,
                                     "stop": schedule.stop if schedule else True})  # fmt: skip
        s.jobs.wake()
        return job

    async def restore(self, app_id: int, backup_id: int) -> Job:
        s = self.apps
        async with s.sessions() as session, session.begin():
            app = await s.get(session, app_id)
            backup = await self.get(session, app_id, backup_id)
            if backup.status != "ok":
                raise InvalidBackupError("this backup did not complete", id=backup_id)
            job = s.jobs.add(session, JobKind.BACKUP_RESTORE, app_id=app.id, app_slug=app.slug,
                             params={"backup_id": backup.id})  # fmt: skip
        s.jobs.wake()
        return job

    async def listing(self, session: AsyncSession,
                      app_id: int) -> tuple[BackupSchedule | None, list[Backup]]:  # fmt: skip
        """The app's backup schedule (None: never set) and its backups, newest first."""
        schedule = await session.get(BackupSchedule, app_id)
        rows = await session.scalars(
            select(Backup).where(Backup.app_id == app_id).order_by(Backup.created_at.desc())
        )
        return schedule, list(rows)

    async def get(self, session: AsyncSession, app_id: int, backup_id: int) -> Backup:
        backup = await session.get(Backup, backup_id)
        if backup is None or backup.app_id != app_id:
            raise BackupNotFoundError("unknown backup", id=backup_id)
        return backup

    async def delete(self, app_id: int, backup_id: int) -> None:
        async with self.apps.sessions() as session, session.begin():
            backup = await self.get(session, app_id, backup_id)
            await asyncio.to_thread(Path(backup.path).unlink, missing_ok=True)
            await session.delete(backup)
        self.apps.bus.publish("backup.deleted", app_id=app_id, target=Path(backup.path).name)

    async def set_schedule(self, app_id: int, **values: object) -> BackupSchedule:
        async with self.apps.sessions() as session, session.begin():
            await get_app(session, app_id)
            row = await session.get(BackupSchedule, app_id) or BackupSchedule(app_id=app_id)
            for key, value in values.items():
                setattr(row, key, value)
            row.next_run_at = next_run(row, self.apps.clock.now(), self.tz) if row.enabled else None
            session.add(row)
        self.apps.bus.publish("backup.schedule_changed", app_id=app_id, enabled=row.enabled)
        return row

    async def set_choices(self, app_id: int, choices: dict[str, bool]) -> list[Item]:
        """Keep or leave out items of the app's backups; a choice equal to the default
        is forgotten."""
        async with self.apps.sessions() as session, session.begin():
            app = await get_app(session, app_id)
            items = await self.plan(app)
            if unknown := set(choices) - {i.key for i in items}:
                raise ValidationError("unknown backup items", keys=sorted(unknown))
            row = await session.get(BackupSchedule, app_id) or BackupSchedule(app_id=app_id)
            kept = dict(row.choices or {})
            for it in items:
                if it.key in choices:
                    kept.pop(it.key, None)
                    if choices[it.key] != it.default:
                        kept[it.key] = choices[it.key]
            row.choices = kept
            session.add(row)
        self.apps.bus.publish("backup.content_changed", app_id=app_id, choices=kept)
        return await self.plan(app, kept)

    # --- jobs ---------------------------------------------------------------
    async def _app(self, ctx: JobContext) -> tuple[Application, Backup]:
        async with self.apps.sessions() as session:
            app = await get_app(session, int(ctx.app_id or 0))
            backup = await self.get(session, app.id, int(ctx.params["backup_id"]))
            return app, backup

    async def _stopped(self, ctx: JobContext, app: Application, stop: bool) -> bool:
        """Stop the app if asked and it should run; True when it must be started again."""
        running = stop and app.desired_state is DesiredState.RUNNING
        if running:
            await ctx.log("stopping the app for a consistent copy")
            await self.apps.runner.stop(app.slug)
        return running

    async def run_backup(self, ctx: JobContext) -> None:
        app, backup = await self._app(ctx)
        restart = False
        try:
            async with self.apps.runner.lock(app.slug):
                restart = await self._stopped(ctx, app, bool(ctx.params.get("stop", True)))
                with tempfile.TemporaryDirectory(dir=self._tmp_root()) as tmp:
                    hot = not restart and app.desired_state is DesiredState.RUNNING
                    manifest = await self._collect(ctx, app, Path(tmp), hot=hot)
                    (Path(tmp) / "manifest.json").write_text(json.dumps(manifest, indent=2))
                    size = await asyncio.to_thread(_pack, Path(tmp), Path(backup.path))
                if restart:
                    await ctx.log("starting the app again")
                    await self.apps.runner.up(app.slug, wait=False)
        except Exception:
            await self._set(backup.id, status="failed")
            raise
        await self._set(backup.id, status="ok", size=size)
        await ctx.log(f"backup written: {Path(backup.path).name} ({size} bytes)")
        self.apps.bus.publish("backup.created", app=app.slug, target=Path(backup.path).name,
                              scheduled=backup.scheduled)  # fmt: skip
        if backup.scheduled:
            await self._prune(app.id)

    def _tmp_root(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root

    async def _collect(self, ctx: JobContext, app: Application, tmp: Path,
                       hot: bool) -> dict[str, Any]:  # fmt: skip
        """Archive every included item into ``tmp``; returns the manifest."""
        items = [i for i in await self.plan(app, await self._choices(app.id)) if i.included]
        containers = await self.containers(app.slug)
        dumped: set[str] = set()
        if hot:  # databases that keep running: a dump, not their files
            for svc in sorted({i.service for i in items if i.engine}):
                c = containers[svc]
                if await self._dump(ctx, c, ENGINES[str(engine(c.image))]):
                    dumped.add(svc)
        entries: list[dict[str, Any]] = []
        n = 0

        async def save(cid: str, path: str, entry: dict[str, Any]) -> None:
            nonlocal n
            n += 1
            part = f"{n:03d}.tar.gz"
            size = await self.docker.get_archive(cid, path, tmp / part)
            entries.append({**entry, "part": part, "path": path, "size": size})
            await ctx.log(f"saved {entry['service']} {path} ({size} bytes)")

        await ctx.progress(20, "Archiving the data")
        for svc in sorted(dumped):
            c = containers[svc]
            await save(c.id, DUMP, {"service": svc, "kind": "dump",
                                    "engine": engine(c.image)})  # fmt: skip
            await self.docker.exec_run(c.id, ["rm", "-f", DUMP])
        for it in items:
            if it.service in dumped:
                if it.kind in ("bind", "volume"):  # emptied on restore, then the dump loads
                    entries.append({"service": it.service, "kind": it.kind, "path": it.path,
                                    "source": it.source, "part": None})  # fmt: skip
                continue
            c = containers[it.service]
            if it.kind != "layer":
                await save(c.id, it.path, {"service": it.service, "kind": it.kind,
                                           "source": it.source})  # fmt: skip
                continue
            paths = layer_paths(await self.docker.changes(c.id), [m.target for m in c.mounts])
            if len(paths) > LAYER_MAX:
                await ctx.log(f"warning: {it.service} wrote {len(paths)} paths outside its "
                              "volumes, too many to save one by one: declare a volume")  # fmt: skip
                continue
            for p in paths:
                await save(c.id, p, {"service": it.service, "kind": "layer"})
        if not any(e["part"] for e in entries):
            raise NothingToBackUpError("this app has no data to back up", slug=app.slug)
        return {"format": FORMAT, "app": app.slug, "revision": await self._revision(app),
                "items": entries}  # fmt: skip

    async def _dump(self, ctx: JobContext, c: ContainerInfo, cmds: dict[str, list[str]]) -> bool:
        code, out = await self.docker.exec_run(c.id, cmds["dump"])
        if code != 0:
            await ctx.log(f"warning: no dump of {c.name} ({out.strip()[-200:]}); "
                          "its files are copied while it runs")  # fmt: skip
            return False
        await ctx.log(f"dumped the database of {c.name}")
        return True

    async def _revision(self, app: Application) -> int | None:
        async with self.apps.sessions() as session:
            rev = await latest_revision(session, app.id)
            return rev.number if rev else None

    async def run_restore(self, ctx: JobContext) -> None:
        app, backup = await self._app(ctx)
        src = Path(backup.path)
        async with self.apps.runner.lock(app.slug):
            if src.name.endswith(".tar.gz"):
                await self._restore_v1(ctx, app, src)
            else:
                with tempfile.TemporaryDirectory(dir=self._tmp_root()) as tmp:
                    manifest = await asyncio.to_thread(_unpack, src, Path(tmp))
                    await self._restore(ctx, app, manifest, Path(tmp))
        self.apps.bus.publish("backup.restored", app=app.slug, target=src.name)

    async def _restore(self, ctx: JobContext, app: Application, manifest: dict[str, Any],
                       tmp: Path) -> None:  # fmt: skip
        items: list[dict[str, Any]] = manifest["items"]
        if manifest.get("revision") != await self._revision(app):
            await ctx.log(f"note: made with revision {manifest.get('revision')}, "
                          "the app has changed since")  # fmt: skip
        await ctx.progress(10, "Removing the current containers")
        await self.apps.runner.down(app.slug)
        roots = [self.apps.volumes_dir(app.slug), self.apps.runner.project_dir(app.slug)]
        for it in items:
            if it["kind"] == "volume" and re.fullmatch(rf"{re.escape(app.slug)}_[\w.-]+",
                                                       it.get("source", "")):  # fmt: skip
                await self.docker.remove_volume(it["source"])  # recreated empty by compose
            elif (
                it["kind"] == "bind"
                and (p := Path(it.get("source", ""))).is_dir()
                and any(p == r or r in p.parents for r in roots)
            ):
                await asyncio.to_thread(_empty, p)
        await ctx.progress(30, "Recreating the containers")
        await self.apps.runner.create(app.slug)
        containers = await self.containers(app.slug)
        if missing := {it["service"] for it in items} - set(containers):
            raise InvalidBackupError("services of the backup are gone", services=sorted(missing))
        await ctx.progress(50, "Putting the data back")
        for it in items:
            if it["kind"] == "dump" or not it.get("part"):
                continue
            target = posixpath.dirname(it["path"].rstrip("/")) or "/"
            await self.docker.put_archive(containers[it["service"]].id, target, tmp / it["part"])
            await ctx.log(f"restored {it['service']} {it['path']}")
        for it in items:
            if it["kind"] == "dump":
                await self._load(ctx, app, containers[it["service"]], it, tmp / it["part"])
        if app.desired_state is DesiredState.RUNNING:
            await ctx.log("starting the app again")
            await self.apps.runner.up(app.slug, wait=False)
        elif any(it["kind"] == "dump" for it in items):
            await self.apps.runner.stop(app.slug)

    async def _load(self, ctx: JobContext, app: Application, c: ContainerInfo,
                    item: dict[str, Any], part: Path) -> None:  # fmt: skip
        cmds = ENGINES[item["engine"]]
        await ctx.log(f"starting {item['service']} to load its dump")
        await self.apps.runner.up(app.slug, services=[item["service"]], wait=False)
        for _ in range(90):  # a fresh server initializes first (up to 3 minutes)
            if (await self.docker.exec_run(c.id, cmds["ready"]))[0] == 0:
                break
            await asyncio.sleep(2)
        else:
            raise InvalidBackupError("the database did not start", service=item["service"])
        await self.docker.put_archive(c.id, posixpath.dirname(DUMP), part)
        code, out = await self.docker.exec_run(c.id, cmds["load"])
        if code != 0:
            raise InvalidBackupError("the dump did not load", service=item["service"],
                                     output=out.strip()[-500:])  # fmt: skip
        await ctx.log(f"loaded the dump of {item['service']}")

    async def _restore_v1(self, ctx: JobContext, app: Application, src: Path) -> None:
        base = self.apps.volumes_dir(app.slug)
        volumes = {Path(v.source).name: Path(v.source) for s in app.services for v in s.volumes
                   if Path(v.source).parent == base}  # fmt: skip
        restart = await self._stopped(ctx, app, True)
        await ctx.progress(20, "Restoring the volumes")
        restored = await asyncio.to_thread(extract, src, base, volumes)
        await ctx.log(f"restored {', '.join(restored)} from {src.name}")
        if restart:
            await ctx.log("starting the app again")
            await self.apps.runner.up(app.slug, wait=False)

    async def _set(self, backup_id: int, **values: object) -> None:
        async with self.apps.sessions() as session, session.begin():
            row = await session.get(Backup, backup_id)
            for key, value in values.items():
                setattr(row, key, value)

    async def _prune(self, app_id: int) -> None:
        """Keep the newest ``keep`` scheduled backups (manual ones stay until deleted)."""
        async with self.apps.sessions() as session, session.begin():
            schedule = await session.get(BackupSchedule, app_id)
            keep = schedule.keep if schedule else 7
            rows = list(await session.scalars(
                select(Backup).where(Backup.app_id == app_id, Backup.scheduled.is_(True),
                                     Backup.status == "ok")
                .order_by(Backup.created_at.desc())
            ))  # fmt: skip
            for old in rows[keep:]:
                await asyncio.to_thread(Path(old.path).unlink, missing_ok=True)
                await session.delete(old)

    # --- scheduler ----------------------------------------------------------
    async def tick(self) -> None:
        """Queue the backups that are due, and plan their next run."""
        now = self.apps.clock.now()
        async with self.apps.sessions() as session, session.begin():
            due = list(await session.scalars(select(BackupSchedule).where(
                BackupSchedule.enabled.is_(True), BackupSchedule.next_run_at <= now
            )))  # fmt: skip
            for row in due:
                row.next_run_at = next_run(row, now, self.tz)
        for row in due:
            try:
                await self.request(row.app_id, scheduled=True)
            except Exception:
                logger.exception("scheduled backup not queued", extra={"app_id": row.app_id})

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.tick()
            except Exception:
                logger.exception("backup scheduler failed")

    async def _forget_removed(self) -> None:
        """An app removed with its data takes its archives along."""
        async with self.apps.bus.subscribe("app.removed") as sub:
            async for event in sub:
                slug = str(event.payload.get("app", ""))
                folder = self.root / slug
                if event.payload.get("data_removed") and slug and folder.parent == self.root:
                    await asyncio.to_thread(shutil.rmtree, folder, True)

    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._loop(), name="backup-scheduler"),
            asyncio.create_task(self._forget_removed(), name="backup-forget"),
        ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
