import asyncio
import os
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hivora.apps import (
    AppJobHandlers,
    Application,
    AppRevision,
    AppService,
    DeployRequest,
    DesiredState,
    PortConflictError,
    RevisionStatus,
    slugify,
)
from hivora.apps.models import AppSecret, Service
from hivora.compose_runner import ComposeRunner
from hivora.core.config import Settings
from hivora.core.errors import ConflictError
from hivora.core.events import EventBus
from hivora.crypto.cipher import SecretBox
from hivora.docker_gateway import ContainerInfo, ContainerState, PublishedPort
from hivora.jobs import Job, JobQueue, JobStatus
from hivora.state import StateStore
from hivora.templates import Catalog, FormValidationError

FAKE = [sys.executable, str(Path(__file__).parent / "fake_compose.py")]


@dataclass
class Env:
    service: AppService
    settings: Settings
    state: StateStore
    sessions: async_sessionmaker[AsyncSession]


@pytest.fixture
async def env(
    tmp_path: Path, sessions: async_sessionmaker[AsyncSession], catalog: Catalog
) -> AsyncIterator[Env]:
    settings = Settings(
        data_dir=tmp_path / "data",
        volumes_root=tmp_path / "srv",
        host_lan_ip="192.168.1.10",
        puid=os.getuid(),
        pgid=os.getgid(),
    )
    bus = EventBus()
    state = StateStore()
    jobs = JobQueue(sessions, bus)
    runner = ComposeRunner(settings.apps_dir, compose_cmd=FAKE, env={"FAKE_COMPOSE_MODE": "leak"})
    service = AppService(
        settings=settings,
        sessions=sessions,
        catalog=catalog,
        runner=runner,
        state=state,
        jobs=jobs,
        box=SecretBox(os.urandom(32)),
        bus=bus,
    )
    AppJobHandlers(service).register()
    await jobs.start()
    yield Env(service, settings, state, sessions)
    await jobs.stop()


async def run(env: Env, job: Job) -> Job:
    async with asyncio.timeout(5):
        while True:
            async with env.sessions() as session:
                current = await session.get_one(Job, job.id)
            if current.status not in (JobStatus.QUEUED, JobStatus.RUNNING):
                return current
            await asyncio.sleep(0.02)


def test_slugify() -> None:
    assert slugify("Serveur de Léa !") == "serveur-de-lea"
    assert slugify("---") == "app"


async def test_deploy_vaultwarden(env: Env) -> None:
    app, job = await env.service.deployer.deploy(DeployRequest("vaultwarden", "Coffre fort"))
    assert app.slug == "coffre-fort"
    done = await run(env, job)
    assert done.status is JobStatus.SUCCEEDED, done.error

    async with env.sessions() as session:
        app = await session.get_one(Application, app.id)
        rev = await session.get_one(AppRevision, app.current_revision_id)
        [secret] = (await session.scalars(select(AppSecret))).all()
        [svc] = (await session.scalars(select(Service))).all()
        token = (await env.service.decrypt_secrets(session, app.id))["admin_token"]

    assert rev.status is RevisionStatus.APPLIED and rev.applied_at is not None
    assert "admin_token" not in rev.inputs and rev.inputs["web_port"] == 8080
    assert token.encode() not in secret.ciphertext
    assert [(p.host_port, p.host_ip, p.exposure.value) for p in svc.ports] == [
        (8080, "192.168.1.10", "lan")
    ]

    project = env.settings.apps_dir / "coffre-fort"
    compose = (project / "compose.yaml").read_text()
    dotenv = project / ".env"
    assert compose == rev.compose_yaml and token not in compose
    assert dotenv.read_text() == f"HV_SECRET_ADMIN_TOKEN='{token}'\n"
    assert oct(dotenv.stat().st_mode & 0o777) == "0o600"
    assert (env.settings.volumes_root / "coffre-fort" / "data").is_dir()
    # The fake compose echoes .env: the job log must only show the mask.
    assert "leak HV_SECRET_ADMIN_TOKEN" in done.log and token not in done.log


async def test_invalid_form_creates_nothing(env: Env) -> None:
    with pytest.raises(FormValidationError):
        await env.service.deployer.deploy(
            DeployRequest("minecraft", "Cube", {"eula": False, "version": "1.21.1"})
        )
    async with env.sessions() as session:
        assert (await session.scalars(select(Application))).all() == []


async def test_port_conflicts_with_containers_and_other_apps(env: Env) -> None:
    env.state.upsert(ContainerInfo(
        id="x", name="legacy-nginx", image="nginx", state=ContainerState.RUNNING,
        ports=(PublishedPort(80, "tcp", "0.0.0.0", 8080),),
    ))  # fmt: skip
    with pytest.raises(PortConflictError) as err:
        await env.service.deployer.deploy(DeployRequest("vaultwarden", "vw"))
    assert err.value.details["conflicts"] == [
        {"port": 8080, "protocol": "tcp", "used_by": "legacy-nginx", "suggestion": 8081}
    ]

    await env.service.deployer.deploy(DeployRequest("vaultwarden", "vw", {"web_port": 8081}))
    async with env.sessions() as session:
        plan = await env.service.deployer.plan_deploy(
            session, DeployRequest("vaultwarden", "vw", {"web_port": 8081})
        )
    assert plan.slug == "vw-2"
    assert [(c.port, c.used_by, c.suggestion) for c in plan.conflicts] == [(8081, "vw", 8082)]


async def test_explicit_slug_must_be_free(env: Env) -> None:
    await env.service.deployer.deploy(DeployRequest("vaultwarden", "vw", slug="vault"))
    with pytest.raises(ConflictError):
        await env.service.deployer.deploy(
            DeployRequest("vaultwarden", "vw", {"web_port": 9000}, slug="vault")
        )


async def test_stop_start_record_intent(env: Env) -> None:
    app, job = await env.service.deployer.deploy(DeployRequest("vaultwarden", "vw"))
    await run(env, job)
    assert (await run(env, await env.service.lifecycle.stop(app.id))).status is JobStatus.SUCCEEDED
    async with env.sessions() as session:
        assert (await session.get_one(Application, app.id)).desired_state is DesiredState.STOPPED
    assert (await run(env, await env.service.lifecycle.start(app.id))).status is JobStatus.SUCCEEDED
    async with env.sessions() as session:
        assert (await session.get_one(Application, app.id)).desired_state is DesiredState.RUNNING


async def test_clicked_again_before_it_ends_is_the_same_job(env: Env) -> None:
    app, job = await env.service.deployer.deploy(DeployRequest("vaultwarden", "vw"))
    await run(env, job)
    first = await env.service.lifecycle.restart(app.id)
    again = await env.service.lifecycle.restart(app.id)  # still queued or running
    assert again.id == first.id
    assert (await run(env, first)).status is JobStatus.SUCCEEDED
    later = await env.service.lifecycle.restart(app.id)  # once it ended: a new one
    assert later.id != first.id
    await run(env, later)


@pytest.mark.parametrize("remove_data", [False, True])
async def test_remove(env: Env, remove_data: bool) -> None:
    app, job = await env.service.deployer.deploy(DeployRequest("vaultwarden", "vw"))
    await run(env, job)
    data = env.settings.volumes_root / "vw"
    (data / "data" / "db.sqlite3").write_text("precious")

    plan = await env.service.lifecycle.removal_plan(app.id)
    assert plan.files == [str(env.settings.apps_dir / "vw" / f) for f in (".env", "compose.yaml")]
    assert plan.data == [str(data)]

    done = await run(env, await env.service.lifecycle.remove(app.id, remove_data=remove_data))
    assert done.status is JobStatus.SUCCEEDED, done.error
    assert done.app_id is None and done.app_slug == "vw"  # job history survives
    assert not (env.settings.apps_dir / "vw").exists()
    assert data.exists() is not remove_data
    async with env.sessions() as session:
        assert (await session.scalars(select(Application))).all() == []
        assert (await session.scalars(select(AppSecret))).all() == []


async def test_failed_start_attaches_container_logs(
    tmp_path: Path, sessions: async_sessionmaker[AsyncSession], catalog: Catalog
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        volumes_root=tmp_path / "srv",
        puid=os.getuid(),
        pgid=os.getgid(),
    )
    bus = EventBus()
    jobs = JobQueue(sessions, bus)
    runner = ComposeRunner(
        settings.apps_dir, compose_cmd=FAKE, env={"FAKE_COMPOSE_MODE": "up_fail"}
    )
    service = AppService(
        settings=settings,
        sessions=sessions,
        catalog=catalog,
        runner=runner,
        state=StateStore(),
        jobs=jobs,
        box=SecretBox(os.urandom(32)),
        bus=bus,
    )
    AppJobHandlers(service).register()
    await jobs.start()
    try:
        _, job = await service.deployer.deploy(DeployRequest("vaultwarden", "vw"))
        done = await run(Env(service, settings, StateStore(), sessions), job)
    finally:
        await jobs.stop()
    assert done.status is JobStatus.FAILED
    assert done.error and "container logs" in done.error
    assert "--- container logs (last 40 lines) ---" in done.log
    assert "boom: the application crashed" in done.log


async def test_update_creates_revision_and_keeps_secrets(env: Env) -> None:
    app, job = await env.service.deployer.deploy(DeployRequest("vaultwarden", "vw"))
    await run(env, job)
    async with env.sessions() as session:
        before = (await env.service.decrypt_secrets(session, app.id))["admin_token"]
        settings = await env.service.planner.current_settings(session, app.id)
        assert settings.values["web_port"] == 8080 and settings.secrets_set == ["admin_token"]
        upd = await env.service.revisions.plan_update(
            session, app.id, {**settings.values, "web_port": 8095}
        )
    assert upd.number == 2
    assert "-      published: '8080'" in upd.diff and "+      published: '8095'" in upd.diff

    done = await run(
        env, await env.service.revisions.update(app.id, {**settings.values, "web_port": 8095})
    )
    assert done.status is JobStatus.SUCCEEDED, done.error
    async with env.sessions() as session:
        revs = {r.number: r for r in (await session.scalars(select(AppRevision))).all()}
        app = await session.get_one(Application, app.id)
        after = (await env.service.decrypt_secrets(session, app.id))["admin_token"]
        [svc] = (await session.scalars(select(Service))).all()
    assert revs[1].status is RevisionStatus.SUPERSEDED and revs[2].status is RevisionStatus.APPLIED
    assert app.current_revision_id == revs[2].id and revs[2].diff_from_previous
    assert after == before  # left empty in the form: kept
    assert [p.host_port for p in svc.ports] == [8095]


async def test_ports_from_other_modules_are_published_not_stored(env: Env) -> None:
    """AppPlanner.site_ports: compiled into every revision, never kept in its overrides."""
    from hivora.templates.overrides import ExtraPort, Overrides

    asked: list[str] = []

    async def extra(session: AsyncSession, slug: str, overrides: Overrides) -> list[ExtraPort]:
        asked.append(slug)
        return [ExtraPort(container=9443, host=9443)]

    env.service.planner.site_ports = extra
    app, job = await env.service.deployer.deploy(DeployRequest("vaultwarden", "vw"))
    assert (await run(env, job)).status is JobStatus.SUCCEEDED
    async with env.sessions() as session:
        settings = await env.service.planner.current_settings(session, app.id)
        upd = await env.service.revisions.plan_update(session, app.id, settings.values)
    assert "published: '9443'" in upd.plan.compiled.compose_yaml
    published = [p.host_port or 0 for s in upd.plan.compiled.services for p in s.ports]
    assert sorted(published) == [8080, 9443]
    assert upd.plan.overrides == Overrides()  # the revision keeps only the user's own
    assert asked and set(asked) == {"vw"}
    async with env.sessions() as session:
        [rev] = (await session.scalars(select(AppRevision))).all()
        [svc] = (await session.scalars(select(Service))).all()
    assert "9443" in rev.compose_yaml and rev.overrides is None
    assert sorted(p.host_port or 0 for p in svc.ports) == [8080, 9443]

    # A port taken by another app: the usual conflict, with a free port suggested.
    taken = (PublishedPort(9443, "tcp", "0.0.0.0", 9443),)
    env.state.upsert(ContainerInfo(id="x", name="other", image="x", state=ContainerState.RUNNING,
                                   ports=taken))  # fmt: skip
    async with env.sessions() as session:
        upd = await env.service.revisions.plan_update(session, app.id, settings.values)
    assert [(c.port, c.used_by) for c in upd.plan.conflicts] == [(9443, "other")]
    assert upd.plan.conflicts[0].suggestion not in (None, 9443)


async def test_version_change_requires_confirmation_and_wipes_data(env: Env) -> None:
    app, job = await env.service.deployer.deploy(
        DeployRequest("minecraft", "mc", {"eula": True, "version": "1.21.1"})
    )
    assert (await run(env, job)).status is JobStatus.SUCCEEDED
    data = env.settings.volumes_root / "mc" / "data"
    (data / "world").mkdir()
    (data / "world" / "level.dat").write_bytes(b"x" * 10)
    (data / "whitelist.json").write_text("[]")
    async with env.sessions() as session:
        values = (await env.service.planner.current_settings(session, app.id)).values
        same = await env.service.revisions.plan_update(session, app.id, {**values, "motd": "hello"})
        changed = await env.service.revisions.plan_update(
            session, app.id, {**values, "version": "1.20.1"}
        )
    assert not same.reset_fields
    assert changed.reset_fields == ["version"] and changed.reset_size == 12
    assert changed.reset_volumes == {
        str(data): ["whitelist.json", "ops.json", "banned-players.json", "banned-ips.json"]
    }

    # A harmless change never touches the data.
    assert (
        await run(env, await env.service.revisions.update(app.id, {**values, "motd": "hello"}))
    ).status is JobStatus.SUCCEEDED
    assert (data / "world" / "level.dat").exists()

    with pytest.raises(ConflictError) as exc:
        await env.service.revisions.update(app.id, {**values, "version": "1.20.1"})
    assert exc.value.code == "data_reset_required"
    assert (data / "world").exists()

    job = await env.service.revisions.update(
        app.id, {**values, "version": "1.20.1"}, reset_data=True
    )
    done = await run(env, job)
    assert done.status is JobStatus.SUCCEEDED, done.error
    assert sorted(p.name for p in data.iterdir()) == ["whitelist.json"]
    assert "erased 1 entries" in done.log


async def test_deploy_refuses_an_image_without_a_build_for_this_machine(env: Env) -> None:
    from hivora.docker_gateway.fake import FakeDockerGateway
    from hivora.templates.catalog import host_arch

    gw = FakeDockerGateway()
    env.service.gateway = gw
    other = "arm64" if host_arch() == "amd64" else "amd64"
    image = env.service.catalog.get("vaultwarden").template.services["server"].image_ref
    gw.platforms[image] = [other]
    _, job = await env.service.deployer.deploy(DeployRequest("vaultwarden", "vw"))
    done = await run(env, job)
    assert done.status is JobStatus.FAILED
    assert done.error and f"has no {host_arch()} build" in done.error

    gw.platforms[image] = [other, host_arch()]
    _, job = await env.service.deployer.deploy(
        DeployRequest("vaultwarden", "vw2", {"web_port": 8096})
    )
    done = await run(env, job)
    assert done.status is JobStatus.SUCCEEDED, done.error
    assert f"{host_arch()} build available" in done.log


async def test_minecraft_listens_on_the_port_chosen(env: Env) -> None:
    """One port, the same inside and outside: changing it moves both, its LAN exposure too."""
    app, job = await env.service.deployer.deploy(
        DeployRequest("minecraft", "mc", {"eula": True, "version": "1.21.1"}, access="lan")
    )
    assert (await run(env, job)).status is JobStatus.SUCCEEDED
    async with env.sessions() as session:
        values = (await env.service.planner.current_settings(session, app.id)).values
        upd = await env.service.revisions.plan_update(
            session, app.id, {**values, "game_port": 25570}
        )
    svc = upd.plan.compiled.compose["services"]["server"]
    assert svc["environment"]["SERVER_PORT"] == "25570"
    assert svc["ports"] == [
        {"target": 25570, "published": "25570", "protocol": "tcp", "host_ip": "192.168.1.10"}
    ]
    assert upd.plan.overrides.services["server"].publish == {"25570/tcp": "lan"}
