"""Transport-agnostic Docker interface.

V1 talks to the local socket; V4 will add a remote-agent implementation
without touching the other modules.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from hivora.core.errors import HivoraError, NotFoundError
from hivora.docker_gateway.models import ContainerInfo, DockerEvent, NetworkInfo, StatsSample

if TYPE_CHECKING:
    from hivora.docker_gateway.self_update import SelfDocker  # aiodocker: lazy


class DockerUnavailableError(HivoraError):
    code = "docker_unavailable"


class ContainerNotFoundError(NotFoundError):
    code = "container_not_found"


class ExecSession(ABC):
    """An interactive process in a container (TTY): the console's transport."""

    @abstractmethod
    async def read(self) -> bytes | None:
        """Next output chunk; None when the process has exited."""

    @abstractmethod
    async def write(self, data: bytes) -> None: ...

    @abstractmethod
    async def resize(self, rows: int, cols: int) -> None: ...

    def self_docker(self) -> "SelfDocker | None":
        """The Docker calls of the self-update (Hivora's own container), None without them."""
        return None

    @abstractmethod
    async def close(self) -> None: ...


class DockerGateway(ABC):
    @abstractmethod
    async def ping(self) -> str:
        """Return the Engine version; raise DockerUnavailableError if unreachable."""

    @abstractmethod
    async def list_containers(self, labels: dict[str, str] | None = None) -> list[ContainerInfo]:
        """All containers (running or not), optionally filtered by label equality."""

    @abstractmethod
    async def get_container(self, container_id: str) -> ContainerInfo:
        """Raise ContainerNotFoundError when absent."""

    @abstractmethod
    def events(self, since: datetime | None = None) -> AsyncGenerator[DockerEvent, None]:
        """Live event stream, replaying events from ``since`` first when given.

        Ends (or raises) when the connection drops.
        """

    @abstractmethod
    async def stats_once(self, container_id: str) -> StatsSample:
        """A single stats sample: never keep permanent stats streams open."""

    @abstractmethod
    def logs(
        self, container_id: str, *, follow: bool = False, tail: int | str = 200,
        since: int | None = None, timestamps: bool = False,
    ) -> AsyncIterator[str]:  # fmt: skip
        """Container output lines (stdout and stderr).

        ``tail``: last lines ("all": everything); ``since``: Unix time of the first line;
        ``timestamps``: each line starts with its RFC 3339 time and a space.
        """

    @abstractmethod
    async def open_exec(self, container_id: str, cmd: list[str]) -> ExecSession:
        """Start ``cmd`` with a TTY and stdin attached (never on the host itself)."""

    @abstractmethod
    async def exec_run(
        self, container_id: str, cmd: list[str], user: str | None = None,
        stdin: bytes | None = None,
    ) -> tuple[int, str]:  # fmt: skip
        """Run ``cmd`` (no TTY, no shell), as ``user`` ("uid:gid") if given, fed ``stdin``
        (data that must not show in the command line, so not in Docker's events).

        Returns (exit code, stdout+stderr).
        """

    @abstractmethod
    async def list_networks(self) -> list[NetworkInfo]: ...

    @abstractmethod
    async def ensure_network(
        self, name: str, labels: dict[str, str], subnet: str | None = None
    ) -> bool:
        """Create a bridge network if missing. True if created.

        ``subnet``: the network must have it; one with another subnet is recreated (its
        containers disconnected first: each app's next ``up`` joins the new one)."""

    @abstractmethod
    async def remove_network(self, name: str) -> bool:
        """Remove a network if it exists and nothing uses it. True if removed."""

    @abstractmethod
    async def clear_network(self, name: str, keep_subnet: str | None = None) -> bool:
        """Remove a network, its containers disconnected first, unless it already has
        ``keep_subnet``. True if removed (a network left on an old subnet: Compose or
        ``ensure_network`` then creates it on the planned one)."""

    @abstractmethod
    async def ensure_agent(self, name: str, image: str, labels: dict[str, str]) -> str:
        """Start (or reuse) the host agent: a sleeping container sharing the host's PID
        and network namespaces, privileged so that ``nsenter`` reaches the host. Only
        fixed commands run in it (host firewall). Returns its id."""

    @abstractmethod
    async def remove_agent(self, name: str) -> bool:
        """Stop and delete the host agent; False when there was none."""

    @abstractmethod
    async def ensure_sidecar(self, name: str, image: str, labels: dict[str, str],
                             binds: list[str], networks: dict[str, str]) -> str:  # fmt: skip
        """Start (or reuse) one of Hivora's own containers that is not an app (the VPN's
        web proxy): never privileged, no published port, ``binds`` (``host:container:ro``)
        and one fixed address per network (``networks``: name -> IP). Recreated when any of
        it changed. Returns its id; removed with ``remove_agent``."""

    @abstractmethod
    async def architecture(self) -> str:
        """The Engine's CPU architecture as reported by Docker (e.g. ``x86_64``)."""

    @abstractmethod
    async def image_platforms(self, ref: str) -> list[str] | None:
        """Architectures the registry offers for ``ref`` (e.g. ``["amd64"]``), None if unknown."""

    # --- backups: any mount or file of a container, stopped or not ----------
    @abstractmethod
    async def changes(self, container_id: str) -> list[tuple[str, int]]:
        """Paths changed in the container's own layer: (path, kind), 0 changed, 1 added,
        2 deleted."""

    @abstractmethod
    async def get_archive(self, container_id: str, path: str, dest: Path) -> int:
        """Write ``path`` of the container (its volumes included) to ``dest`` as a tar.gz,
        owners kept; returns its size."""

    @abstractmethod
    async def put_archive(self, container_id: str, directory: str, src: Path) -> None:
        """Extract the tar(.gz) ``src`` into ``directory`` of the container, owners kept."""

    @abstractmethod
    async def remove_volume(self, name: str) -> bool:
        """Delete a Docker volume; False when there was none."""

    def self_docker(self) -> "SelfDocker | None":
        """The Docker calls of the self-update (Hivora's own container), None without them."""
        return None

    @abstractmethod
    async def close(self) -> None: ...
