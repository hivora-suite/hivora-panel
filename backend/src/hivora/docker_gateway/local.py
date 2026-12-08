"""DockerGateway over the local Engine API socket, via aiodocker."""

import asyncio
import gzip
import hashlib
import json
import re
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiodocker
import aiohttp

from hivora.docker_gateway.base import (
    ContainerNotFoundError,
    DockerGateway,
    DockerUnavailableError,
    ExecSession,
)
from hivora.docker_gateway.models import (
    ContainerInfo,
    ContainerState,
    DockerEvent,
    Health,
    Mount,
    NetworkInfo,
    PublishedPort,
    StatsSample,
)
from hivora.docker_gateway.self_update import SelfDocker

_EXIT_CODE = re.compile(r"^Exited \((-?\d+)\)")
_HEALTH_IN_STATUS = (
    ("(healthy)", Health.HEALTHY),
    ("(unhealthy)", Health.UNHEALTHY),
    ("(health: starting)", Health.STARTING),
)


def _parse_time(value: str | None) -> datetime | None:
    """Docker timestamps have nanoseconds: keep microseconds for fromisoformat."""
    if not value or value.startswith("0001-"):
        return None
    m = re.match(r"(.+?:\d\d)(\.\d{1,6})?\d*(Z|[+-]\d\d:\d\d)$", value)
    if not m:
        return None
    return datetime.fromisoformat(f"{m[1]}{m[2] or ''}{'+00:00' if m[3] == 'Z' else m[3]}")


def _state(value: str) -> ContainerState:
    try:
        return ContainerState(value)
    except ValueError:
        return ContainerState.DEAD


def _health(value: str | None) -> Health:
    try:
        return Health(value) if value else Health.NONE
    except ValueError:
        return Health.NONE


def _subnets(network: dict[str, Any]) -> tuple[str, ...]:
    configs = (network.get("IPAM") or {}).get("Config") or []
    return tuple(c["Subnet"] for c in configs if c.get("Subnet"))


def _ips(networks: dict[str, Any]) -> tuple[str, ...]:
    return tuple(ip for n in networks.values() if (ip := (n or {}).get("IPAddress")))


def container_from_summary(raw: dict[str, Any]) -> ContainerInfo:
    """Parse an item of ``GET /containers/json``."""
    status: str = raw.get("Status") or ""
    health = _health((raw.get("Health") or {}).get("Status"))
    if health is Health.NONE:  # Engines older than API 1.52 only expose it in Status
        health = next((h for marker, h in _HEALTH_IN_STATUS if marker in status), Health.NONE)
    exit_match = _EXIT_CODE.match(status)
    ports = tuple(
        PublishedPort(
            container_port=p["PrivatePort"],
            protocol=p.get("Type", "tcp"),
            host_ip=p.get("IP"),
            host_port=p.get("PublicPort"),
        )
        for p in raw.get("Ports") or []
    )
    nets = (raw.get("NetworkSettings") or {}).get("Networks") or {}
    return ContainerInfo(
        id=raw["Id"],
        name=(raw.get("Names") or ["/"])[0].lstrip("/"),
        image=raw.get("Image", ""),
        state=_state(raw.get("State", "")),
        health=health,
        exit_code=int(exit_match.group(1)) if exit_match else None,
        labels=raw.get("Labels") or {},
        ports=ports,
        networks=tuple(nets),
        ips=_ips(nets),
        mounts=_mounts(raw),
    )


def _mounts(raw: dict[str, Any]) -> tuple[Mount, ...]:
    return tuple(
        Mount(kind=m.get("Type", ""), target=m.get("Destination", ""), source=m.get("Source", ""),
              name=m.get("Name", ""), rw=bool(m.get("RW", True)))
        for m in raw.get("Mounts") or []
    )  # fmt: skip


def container_from_inspect(raw: dict[str, Any]) -> ContainerInfo:
    """Parse ``GET /containers/{id}/json``."""
    st = raw.get("State") or {}
    state = _state(st.get("Status", ""))
    ports: list[PublishedPort] = []
    for key, bindings in ((raw.get("NetworkSettings") or {}).get("Ports") or {}).items():
        port, _, proto = key.partition("/")
        for b in bindings or [None]:
            ports.append(
                PublishedPort(
                    container_port=int(port),
                    protocol=proto or "tcp",
                    host_ip=b.get("HostIp") if b else None,
                    host_port=int(b["HostPort"]) if b and b.get("HostPort") else None,
                )
            )
    nets = (raw.get("NetworkSettings") or {}).get("Networks") or {}
    return ContainerInfo(
        id=raw["Id"],
        name=raw.get("Name", "").lstrip("/"),
        image=(raw.get("Config") or {}).get("Image", ""),
        state=state,
        health=_health((st.get("Health") or {}).get("Status")),
        exit_code=st.get("ExitCode")
        if state in (ContainerState.EXITED, ContainerState.DEAD)
        else None,
        started_at=_parse_time(st.get("StartedAt")) if state is ContainerState.RUNNING else None,
        labels=(raw.get("Config") or {}).get("Labels") or {},
        ports=tuple(ports),
        networks=tuple(nets),
        ips=_ips(nets),
        mounts=_mounts(raw),
    )


def stats_from_raw(raw: dict[str, Any]) -> StatsSample:
    cpu, pre = raw.get("cpu_stats") or {}, raw.get("precpu_stats") or {}
    cpu_delta = (cpu.get("cpu_usage") or {}).get("total_usage", 0) - (
        pre.get("cpu_usage") or {}
    ).get("total_usage", 0)
    sys_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
    online = cpu.get("online_cpus") or 1
    cpu_percent = (cpu_delta / sys_delta) * online * 100 if sys_delta > 0 and cpu_delta > 0 else 0.0
    mem = raw.get("memory_stats") or {}
    # Match `docker stats`: exclude reclaimable page cache.
    usage = mem.get("usage", 0) - (mem.get("stats") or {}).get("inactive_file", 0)
    nets = (raw.get("networks") or {}).values()
    return StatsSample(
        cpu_percent=round(cpu_percent, 2),
        mem_bytes=max(usage, 0),
        mem_limit=mem.get("limit", 0),
        net_rx=sum(n.get("rx_bytes", 0) for n in nets),
        net_tx=sum(n.get("tx_bytes", 0) for n in nets),
        online_cpus=int(online),
    )


def event_from_raw(raw: dict[str, Any]) -> DockerEvent:
    actor = raw.get("Actor") or {}
    ts = raw.get("timeNano")
    return DockerEvent(
        type=raw.get("Type", ""),
        # health events look like "health_status: healthy"
        action=raw.get("Action", ""),
        actor_id=actor.get("ID", ""),
        attributes=actor.get("Attributes") or {},
        time=datetime.fromtimestamp(ts / 1e9, UTC) if ts else None,
    )


class LocalExecSession(ExecSession):
    def __init__(self, exec_: Any, stream: Any) -> None:
        self._exec = exec_
        self._stream = stream

    async def read(self) -> bytes | None:
        message = await self._stream.read_out()
        return None if message is None else bytes(message.data)

    async def write(self, data: bytes) -> None:
        await self._stream.write_in(data)

    async def resize(self, rows: int, cols: int) -> None:
        await self._exec.resize(h=rows, w=cols)

    async def close(self) -> None:
        await self._stream.close()


SPEC_LABEL = "io.hivora.spec"  # a sidecar's wanted configuration, hashed


class LocalDockerGateway(DockerGateway):
    """Talks to the Engine API through aiodocker's low-level ``_query`` helpers.

    aiodocker's high-level wrappers either hide the raw JSON we normalize
    ourselves or share one events channel between all callers; the raw
    endpoints keep this module independent from those choices.
    """

    def __init__(self, url: str | None = None) -> None:
        # None lets aiodocker honour DOCKER_HOST, then the default unix socket.
        self._docker = aiodocker.Docker(url=url)
        self._networks_lock = asyncio.Lock()

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            return await self._docker._query_json(path, params=params)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise ContainerNotFoundError(path) from exc
            raise
        except (OSError, aiohttp.ClientError) as exc:
            raise DockerUnavailableError(str(exc)) from exc

    async def ping(self) -> str:
        info = await self._get_json("version")
        return str(info.get("Version", "unknown"))

    async def ensure_network(
        self, name: str, labels: dict[str, str], subnet: str | None = None
    ) -> bool:
        # One at a time: the zone's apps redeploy in parallel, only the first recreates it.
        async with self._networks_lock:
            current = next((n for n in await self.list_networks() if n.name == name), None)
            if current and (subnet is None or subnet in current.subnets):
                return False
            if current:  # another subnet: its containers leave it, then it is recreated
                await self._drop_network(name)
            config: dict[str, Any] = {"Name": name, "Driver": "bridge", "Labels": labels}
            if subnet:
                config["IPAM"] = {"Config": [{"Subnet": subnet}]}
            await self._docker.networks.create(config)
            return True

    async def _drop_network(self, name: str) -> None:
        network = await self._docker.networks.get(name)
        for cid in (await network.show()).get("Containers") or {}:
            await network.disconnect({"Container": cid, "Force": True})
        await network.delete()

    async def clear_network(self, name: str, keep_subnet: str | None = None) -> bool:
        async with self._networks_lock:
            current = next((n for n in await self.list_networks() if n.name == name), None)
            if current is None or (keep_subnet is not None and keep_subnet in current.subnets):
                return False
            await self._drop_network(name)
            return True

    async def remove_network(self, name: str) -> bool:
        try:
            await self._docker.networks.get(name)
        except aiodocker.DockerError:
            return False
        try:
            await (await self._docker.networks.get(name)).delete()
        except aiodocker.DockerError:  # still in use: keep it
            return False
        return True

    async def ensure_agent(self, name: str, image: str, labels: dict[str, str]) -> str:
        try:
            existing = await self._docker.containers.get(name)
            if not existing._container.get("State", {}).get("Running"):
                await existing.start()
            return str(existing.id)
        except aiodocker.exceptions.DockerError as exc:
            if exc.status != 404:
                raise
        try:
            await self._docker.images.inspect(image)
        except aiodocker.exceptions.DockerError:
            await self._docker.images.pull(image)
        container = await self._docker.containers.create(
            {
                "Image": image,
                "Cmd": ["sleep", "infinity"],
                "Labels": labels,
                "HostConfig": {
                    "Privileged": True,
                    "PidMode": "host",
                    "NetworkMode": "host",
                    "RestartPolicy": {"Name": "unless-stopped"},
                },
            },
            name=name,
        )
        await container.start()
        return str(container.id)

    async def ensure_sidecar(self, name: str, image: str, labels: dict[str, str],
                             binds: list[str], networks: dict[str, str]) -> str:  # fmt: skip
        spec = json.dumps([image, labels, binds, networks], sort_keys=True)
        digest = hashlib.sha256(spec.encode()).hexdigest()[:16]
        try:
            existing = await self._docker.containers.get(name)
        except aiodocker.exceptions.DockerError as exc:
            if exc.status != 404:
                raise
            existing = None
        if existing is not None:
            if existing._container.get("Config", {}).get("Labels", {}).get(SPEC_LABEL) == digest:
                if not existing._container.get("State", {}).get("Running"):
                    await existing.start()
                return str(existing.id)
            await existing.delete(force=True)  # changed: recreated as now wanted
        try:
            await self._docker.images.inspect(image)
        except aiodocker.exceptions.DockerError:
            await self._docker.images.pull(image)
        nets = list(networks.items())
        first = {nets[0][0]: {"IPAMConfig": {"IPv4Address": nets[0][1]}}} if nets else {}
        container = await self._docker.containers.create(
            {
                "Image": image,
                "Labels": {**labels, SPEC_LABEL: digest},
                "HostConfig": {
                    "Binds": binds,
                    "NetworkMode": nets[0][0] if nets else "none",
                    "RestartPolicy": {"Name": "unless-stopped"},
                },
                "NetworkingConfig": {"EndpointsConfig": first},
            },
            name=name,
        )
        for network, ip in nets[1:]:  # one network at create (Docker < 25), the others after
            await (await self._docker.networks.get(network)).connect(
                {"Container": container.id, "EndpointConfig": {"IPAMConfig": {"IPv4Address": ip}}}
            )
        await container.start()
        return str(container.id)

    async def remove_agent(self, name: str) -> bool:
        try:
            container = await self._docker.containers.get(name)
        except aiodocker.exceptions.DockerError:
            return False
        await container.delete(force=True)
        return True

    def self_docker(self) -> SelfDocker:
        return SelfDocker(self._docker)

    async def architecture(self) -> str:
        return str((await self._get_json("info")).get("Architecture", ""))

    async def image_platforms(self, ref: str) -> list[str] | None:
        try:
            data = await self._get_json(f"distribution/{ref}/json")
        except (ContainerNotFoundError, aiodocker.DockerError, DockerUnavailableError):
            return None  # offline, private registry...: let the pull decide
        platforms = [p.get("architecture", "") for p in data.get("Platforms") or []]
        return [p for p in platforms if p and p != "unknown"] or None

    async def list_containers(self, labels: dict[str, str] | None = None) -> list[ContainerInfo]:
        params: dict[str, Any] = {"all": "true"}
        if labels:
            params["filters"] = json.dumps({"label": [f"{k}={v}" for k, v in labels.items()]})
        return [container_from_summary(c) for c in await self._get_json("containers/json", params)]

    async def get_container(self, container_id: str) -> ContainerInfo:
        return container_from_inspect(await self._get_json(f"containers/{container_id}/json"))

    async def events(self, since: datetime | None = None) -> AsyncGenerator[DockerEvent, None]:
        params = {"since": f"{since.timestamp():.9f}"} if since else None
        try:
            async with self._docker._query("events", params=params, timeout=None) as response:
                async for line in response.content:
                    if line.strip():
                        yield event_from_raw(json.loads(line))
        except (OSError, aiohttp.ClientError) as exc:
            raise DockerUnavailableError(str(exc)) from exc

    async def changes(self, container_id: str) -> list[tuple[str, int]]:
        raw = await self._get_json(f"containers/{container_id}/changes")
        return [(c["Path"], int(c["Kind"])) for c in raw or []]

    async def get_archive(self, container_id: str, path: str, dest: Path) -> int:
        """Streamed to disk (never held in memory), gzipped on the way."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            url = f"containers/{container_id}/archive"
            async with self._docker._query(url, params={"path": path}, timeout=None) as response:
                with gzip.open(dest, "wb", compresslevel=6) as out:
                    async for chunk in response.content.iter_chunked(1 << 16):
                        await asyncio.to_thread(out.write, chunk)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise ContainerNotFoundError(f"{container_id}:{path}") from exc
            raise
        except (OSError, aiohttp.ClientError) as exc:
            raise DockerUnavailableError(str(exc)) from exc
        return (await asyncio.to_thread(dest.stat)).st_size

    async def put_archive(self, container_id: str, directory: str, src: Path) -> None:
        # Without copyUIDGID, Docker keeps the owners written in the archive.
        try:
            with src.open("rb") as body:
                async with self._docker._query(
                    f"containers/{container_id}/archive", method="PUT",
                    params={"path": directory}, data=body,
                    headers={"Content-Type": "application/x-tar"}, timeout=None,
                ):  # fmt: skip
                    pass
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise ContainerNotFoundError(f"{container_id}:{directory}") from exc
            raise
        except (OSError, aiohttp.ClientError) as exc:
            raise DockerUnavailableError(str(exc)) from exc

    async def remove_volume(self, name: str) -> bool:
        try:
            async with self._docker._query(f"volumes/{name}", method="DELETE"):
                pass
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    async def stats_once(self, container_id: str) -> StatsSample:
        raw = await self._get_json(f"containers/{container_id}/stats", {"stream": "false"})
        return stats_from_raw(raw)

    async def logs(
        self, container_id: str, *, follow: bool = False, tail: int | str = 200,
        since: int | None = None, timestamps: bool = False,
    ) -> AsyncIterator[str]:  # fmt: skip
        container = self._docker.containers.container(container_id)
        opts: dict[str, Any] = {"stdout": True, "stderr": True, "tail": tail,
                                "timestamps": timestamps}  # fmt: skip
        if since is not None:
            opts["since"] = since
        if follow:
            async for line in container.log(follow=True, **opts):
                yield line.rstrip("\n")
        else:
            for line in await container.log(**opts):
                yield line.rstrip("\n")

    async def open_exec(self, container_id: str, cmd: list[str]) -> ExecSession:
        container = self._docker.containers.container(container_id)
        try:
            exec_ = await container.exec(cmd, stdin=True, tty=True)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise ContainerNotFoundError(container_id) from exc
            raise
        stream = exec_.start(timeout=None, detach=False)
        # aiodocker starts the exec lazily on the first read *or* write, with a
        # check-then-await race: concurrent input and output start it twice
        # ("exec ... is already running"). Start it once, here.
        await stream._init()
        return LocalExecSession(exec_, stream)

    async def exec_run(
        self, container_id: str, cmd: list[str], user: str | None = None,
        stdin: bytes | None = None,
    ) -> tuple[int, str]:  # fmt: skip
        container = self._docker.containers.container(container_id)
        try:
            exec_ = await container.exec(cmd, stdout=True, stderr=True, tty=False, user=user or "",
                                         stdin=stdin is not None)  # fmt: skip
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise ContainerNotFoundError(container_id) from exc
            raise
        stream = exec_.start(timeout=None, detach=False)
        await stream._init()  # see open_exec: start once, explicitly
        if stdin is not None:
            await stream.write_in(stdin)  # the command reads up to its own end line: no EOF needed
        chunks: list[bytes] = []
        try:  # callers bound the duration with asyncio.timeout
            while (message := await stream.read_out()) is not None:
                chunks.append(bytes(message.data))
        finally:
            await stream.close()
        info = await exec_.inspect()
        return int(info.get("ExitCode") or 0), b"".join(chunks).decode(errors="replace")

    async def list_networks(self) -> list[NetworkInfo]:
        return [
            NetworkInfo(
                id=n["Id"],
                name=n["Name"],
                driver=n.get("Driver", ""),
                internal=bool(n.get("Internal")),
                labels=n.get("Labels") or {},
                options=n.get("Options") or {},
                subnets=_subnets(n),
            )
            for n in await self._docker.networks.list()
        ]

    async def close(self) -> None:
        await self._docker.close()
