"""Pydantic model of the ``hivora/v1`` template format (docs section 8).

Unknown keys are rejected so that typos fail loudly at load time, and every
``{{ }}`` expression is checked against the declared form and services.
"""

import re
from collections.abc import Iterator, Mapping
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from hivora.templates.expressions import find_expressions

SLUG = r"^[a-z0-9][a-z0-9-]{0,62}$"
FIELD_ID = r"^[a-z][a-z0-9_]{0,62}$"
SEMVER = r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$"
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")

FieldType = Literal[
    "string", "text", "integer", "number", "boolean", "select", "secret",
    "port", "path", "email", "url", "domain", "app",
]  # fmt: skip
Exposure = Literal["public", "lan", "vpn", "internal"]
Language = Literal["fr", "en"]
# User-facing text: a plain string, or one per language (the UI falls back to "en").
Localized = str | dict[Language, str]


def iter_strings(value: Any) -> Iterator[str]:
    """Every string nested in dicts/lists (keys excluded)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from iter_strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from iter_strings(v)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class IconSource(_Strict):
    """Where Hivora downloads the icon from (once, then served from its cache)."""

    url: Annotated[str, Field(pattern=r"^https://")] | None = None
    steam_appid: Annotated[int, Field(gt=0)] | None = None

    @model_validator(mode="after")
    def _one_source(self) -> "IconSource":
        if (self.url is None) == (self.steam_appid is None):
            raise ValueError("icon needs exactly one of url or steam_appid")
        return self

    @property
    def download_url(self) -> str:
        if self.steam_appid is not None:
            return (
                f"https://cdn.cloudflare.steamstatic.com/steam/apps/{self.steam_appid}/header.jpg"
            )
        assert self.url is not None
        return self.url


KillChainPhase = Literal[
    "recon", "weaponization", "delivery", "exploitation", "installation", "c2", "actions",
]  # fmt: skip
LabOS = Literal["linux", "windows"]
CVE = re.compile(r"^CVE-\d{4}-\d{4,}$")


class LabInfo(_Strict):
    """A deliberately vulnerable teaching target (category ``security-lab``). Static,
    declarative: where it sits on the kill chain, what it runs, and how to solve it."""

    phase: KillChainPhase
    cves: Annotated[list[Annotated[str, Field(pattern=CVE.pattern)]], Field(default=[])]
    os: list[LabOS] = []
    tech: list[str] = []  # free tags for filtering: web, cms, database, network, auth…
    difficulty: Literal["easy", "medium", "hard"] | None = None  # None: not assessed
    summary: Localized = ""
    solution: Localized = ""  # the teacher's walkthrough; hidden by default in the UI
    needs_vpn: bool = False  # scanned over the network (nmap…): deployed only behind the labs VPN


class Metadata(_Strict):
    slug: Annotated[str, Field(pattern=SLUG)]
    name: str
    version: Annotated[str, Field(pattern=SEMVER)]
    category: Literal[
        "games", "media", "productivity", "services", "network", "development", "security-lab",
        "hivora-addon",
    ]  # fmt: skip
    tags: list[str] = []
    icon: IconSource | None = None
    description: Localized = ""
    links: dict[str, str] = {}
    maintainer: str | None = None
    verified: bool = False  # adapted and tested for Hivora: badge in the catalog
    license: str | None = None
    source: str | None = None
    lab: LabInfo | None = None  # only on "security-lab" templates (checked below)

    @model_validator(mode="after")
    def _lab_matches_category(self) -> "Metadata":
        if (self.category == "security-lab") != (self.lab is not None):
            raise ValueError(
                "a 'security-lab' template needs a 'lab' block, and only it may have one"
            )
        return self


class ResourceReq(_Strict):
    min: str | None = None
    recommended: str | None = None


class Requirements(_Strict):
    arch: list[Literal["amd64", "arm64"]]  # where the template runs (images checked at deploy)
    memory: ResourceReq | None = None
    cpu: ResourceReq | None = None
    disk: ResourceReq | None = None


class SelectOption(_Strict):
    value: str | int
    label: Localized


class Generate(_Strict):
    length: Annotated[int, Field(ge=12, le=128)] = 24


class Suggestion(_Strict):
    value: str
    description: Localized


class Link(_Strict):
    """A field of type "app": one of the deployed apps of these templates (its slug). The
    tool joins that app's network and reads it through ``link.<field>.*`` (its
    ``connection``); its password only when the boolean field ``password_if`` is checked."""

    templates: Annotated[list[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]],
                         Field(min_length=1)]  # fmt: skip
    password_if: Annotated[str, Field(pattern=FIELD_ID)] | None = None


class FormField(_Strict):
    id: Annotated[str, Field(pattern=FIELD_ID)]
    label: Localized
    type: FieldType
    required: bool = False  # for booleans: the box must be checked (e.g. EULA)
    default: Any = None
    pattern: str | None = None
    help: Localized | None = None
    group: Localized | None = None  # section title; consecutive fields share it
    show_if: dict[str, Any] | None = Field(default=None, alias="showIf")
    range: tuple[float, float] | None = None
    options: list[SelectOption] | None = None
    generate: Generate | None = None
    # Secret left empty -> value of this global secret setting (declarative).
    from_setting: Literal["curseforge_api_key"] | None = None
    # Choices fetched by Hivora from a known source (rendered as a list).
    options_from: Literal["minecraft_versions", "steam_branches"] | None = None
    options_param: Annotated[str, Field(pattern=r"^\d{1,10}$")] | None = None  # e.g. Steam app id
    # Text fields: insertable lines shown next to the field (e.g. properties).
    suggestions: list["Suggestion"] = []
    # Changing this value on an existing app wipes its volumes (e.g. a game
    # version whose saves cannot be read by another one). Always confirmed.
    reset_data_on_change: bool = False
    link: Link | None = None  # type "app" only

    @model_validator(mode="after")
    def _check(self) -> "FormField":
        if self.type == "select" and not self.options:
            raise ValueError(f"select field {self.id!r} needs options")
        if (self.type == "app") != (self.link is not None):
            raise ValueError(f"field {self.id!r}: an app field needs a link, and only it has one")
        if (self.options_from == "steam_branches") != bool(self.options_param):
            raise ValueError(f"field {self.id!r}: steam_branches needs options_param (app id)")
        if (self.generate or self.from_setting) and self.type != "secret":
            raise ValueError(
                f"only secret fields can be generated or taken from a setting ({self.id!r})"
            )
        if self.type == "secret" and self.default is not None:
            raise ValueError(f"secret field {self.id!r} cannot have a default")
        return self


class Form(_Strict):
    basic: list[FormField] = []
    advanced: list[FormField] = []

    @property
    def fields(self) -> list[FormField]:
        return [*self.basic, *self.advanced]


PORT_FIELD = re.compile(r"^\{\{ form\.([a-z][a-z0-9_]*) \}\}$")


class PortSpec(_Strict):
    # Or a port field of the form ("{{ form.game_port }}"): the app listens on the port
    # picked there, published at the same number (one port, the same everywhere, VPN too).
    container: (
        Annotated[int, Field(ge=1, le=65535)] | Annotated[str, Field(pattern=PORT_FIELD.pattern)]
    )
    host: int | str | None = None  # None: same as container; may be an expression
    protocol: Literal["tcp", "udp"] = "tcp"
    purpose: Literal["web", "game", "rcon", "query", "other"] = "other"
    exposure: Exposure = "lan"
    # A select field of the form (internal / lan / public) that sets the exposure instead.
    exposure_field: Annotated[str, Field(pattern=FIELD_ID)] | None = None

    def container_in(self, form: Mapping[str, Any]) -> int:
        """The container's port for these form values."""
        if isinstance(self.container, int):
            return self.container
        return int(form[PORT_FIELD.fullmatch(self.container).group(1)])  # type: ignore[union-attr]


class VolumeSpec(_Strict):
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
    target: str
    backup: bool = True  # false: a re-creatable cache or media, left out of backups
    read_only: bool = False
    reset_keep: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9._*-]+$")]] = []  # top-level globs
    # Fixed UID:GID of an image that cannot follow PUID/PGID (default: PUID/PGID).
    owner: Annotated[str, Field(pattern=r"^\d{1,10}:\d{1,10}$")] | None = None


Arch = Literal["amd64", "arm64"]


class ArchVariant(_Strict):
    """Another image for one CPU architecture (e.g. no ARM build of the default one)."""

    image: str
    tag: str
    env: dict[str, str | int | bool] = {}  # merged over the service env


def version_tuple(value: str) -> tuple[int, ...] | None:
    """ "1.20.4" -> (1, 20, 4); None for anything else (LATEST, snapshots...)."""
    if not re.fullmatch(r"\d+(\.\d+)*", value):
        return None
    return tuple(int(n) for n in value.split("."))


class TagChoice(_Strict):
    """An image tag picked by a form value, exact or as a version range."""

    tag: str
    value: str | None = None  # this exact value
    below: str | None = None  # versions lower than this one (choices go in ascending order)
    frozen: bool = False  # a deliberately old version: skipped by the freshness check

    @model_validator(mode="after")
    def _one_rule(self) -> "TagChoice":
        if (self.value is None) == (self.below is None):
            raise ValueError("a tag choice needs exactly one of value or below")
        if self.below is not None and version_tuple(self.below) is None:
            raise ValueError(f"below: {self.below!r} is not a version number")
        return self


class TagSelect(_Strict):
    """The image tag follows a form field (e.g. game version -> Java runtime)."""

    field: str
    choices: list[TagChoice]

    def pick(self, value: object) -> str | None:
        text = "" if value is None else str(value)
        version = version_tuple(text)
        for c in self.choices:
            below = version_tuple(c.below) if c.below else None
            if c.value == text or (below and version is not None and version < below):
                return c.tag
        return None


class FileSpec(_Strict):
    """A file placed in the container at start (Compose ``configs``, read-only).

    Its content may use expressions, secrets included (resolved from ``.env``).
    """

    target: Annotated[str, Field(pattern=r"^/[A-Za-z0-9._/ -]+$")]
    content: str

    @model_validator(mode="after")
    def _no_parent(self) -> "FileSpec":
        if ".." in self.target.split("/"):
            raise ValueError(f"{self.target!r}: no '..' in a file target")
        return self


class ServiceSpec(_Strict):
    role: Literal["main", "database", "cache", "sidecar"] = "main"
    image: str
    tag: str
    env: dict[str, str | int | bool] = {}
    # A variable written only when this form field is set (checked, chosen, filled): e.g.
    # an auto-login's user, that would otherwise make the tool try to log in without it.
    env_if: dict[str, Annotated[str, Field(pattern=FIELD_ID)]] = {}
    arch: dict[Arch, ArchVariant] = {}
    tag_select: TagSelect | None = None  # default: ``tag``
    files: list[FileSpec] = []
    # Narrow grants for network tools (WireGuard); never `privileged` (CLAUDE.md).
    cap_add: list[Literal["NET_ADMIN"]] = []
    sysctls: dict[
        Literal["net.ipv4.ip_forward", "net.ipv4.conf.all.src_valid_mark"], Literal[0, 1]
    ] = {}
    shm_size: Annotated[str, Field(pattern=r"^\d{1,5}[mg]b$")] | None = None
    # Freshness check (scripts/check_images.py): "minor" keeps the major version
    # (a database upgrade needs a migration); frozen: pinned by the app's own vendor.
    track: Literal["all", "minor"] = "all"
    frozen: bool = False
    ports: list[PortSpec] = []
    volumes: list[VolumeSpec] = []
    command: str | list[str] | None = None
    healthcheck: dict[str, Any] | None = None
    depends_on: list[str] = []
    user: str | None = None
    stdin_open: bool = False  # needed by the game server console (attach)
    # Time to save and exit on stop before Docker kills the server (e.g. "120s").
    stop_grace_period: Annotated[str, Field(pattern=r"^\d{1,4}s$")] | None = None
    tty: bool = False

    @property
    def image_ref(self) -> str:
        return f"{self.image}:{self.tag}"

    def for_values(self, values: dict[str, Any]) -> "ServiceSpec":
        tag = self.tag_select.pick(values.get(self.tag_select.field)) if self.tag_select else None
        return self.model_copy(update={"tag": tag}) if tag else self

    def for_arch(self, arch: str) -> "ServiceSpec":
        v = self.arch.get(arch)  # type: ignore[call-overload]
        if v is None:
            return self
        return self.model_copy(
            update={"image": v.image, "tag": v.tag, "env": {**self.env, **v.env}}
        )


class Access(_Strict):
    web: str | None = None
    game: str | None = None
    credentials: dict[str, str] = {}


class Backup(_Strict):
    volumes: list[str] = []
    pause: bool = False


class Update(_Strict):
    strategy: Literal["manual", "auto-patch", "auto-minor"] = "manual"


class Logs(_Strict):
    # Regular expressions: matching lines are hidden from the live logs (noise the
    # panel itself causes, e.g. RCON polling). The download keeps everything.
    hide: list[str] = []

    @field_validator("hide")
    @classmethod
    def _compiles(cls, v: list[str]) -> list[str]:
        for pattern in v:
            re.compile(pattern)
        return v


class GameCommand(_Strict):
    command: str
    description: Localized


def _relative(path: str) -> str:
    """A path inside a volume: relative, no `..`, plain characters."""
    if (
        path.startswith("/")
        or ".." in path.split("/")
        or not re.fullmatch(r"[A-Za-z0-9._/-]*", path)
    ):
        raise ValueError(f"{path!r}: expected a relative path inside the volume")
    return path


RelPath = Annotated[str, AfterValidator(_relative)]


class GamePlayers(_Strict):
    """Who is online: a command run in the main service, or a Steam A2S query."""

    command: list[str] | None = None  # e.g. ["rcon-cli", "list"]
    # Parser of the command output: Minecraft's `list`, or CSV (header, then one row per player);
    # teamspeak: no command, the clients come from the server's ServerQuery (hivora.teamspeak).
    format: Literal["minecraft", "csv", "teamspeak"] | None = None
    a2s_port: int | None = None  # container port answering A2S (must be published)

    @model_validator(mode="after")
    def _check(self) -> "GamePlayers":
        if self.format == "teamspeak":
            if self.command or self.a2s_port:
                raise ValueError("players: format teamspeak takes no command nor a2s_port")
            return self
        if bool(self.command) == bool(self.a2s_port) or bool(self.command) != bool(self.format):
            raise ValueError("players: either command + format, or a2s_port")
        return self


class GameList(_Strict):
    """A player list (whitelist, admins, bans) stored in a file of the saves volume."""

    id: Annotated[str, Field(pattern=FIELD_ID)]
    label: Localized
    file: RelPath
    format: Literal["json_names", "lines"] = "lines"  # [{"name": ...}] or one entry per line
    # Commands run in the running server ("{name}" is replaced); none: the file is edited.
    add: list[str] = []
    remove: list[str] = []
    enabled_field: str | None = None  # boolean form field that turns the list on
    extra_key: str | None = None  # json_names: shown next to the name (e.g. "level")
    name_pattern: str = r"^[A-Za-z0-9_]{3,16}$"


class GameSaves(_Strict):
    """Worlds/saves: folders holding ``marker``, or files grouped by name (``*.ext``)."""

    volume: str = "data"
    path: RelPath = ""
    marker: str = "level.dat"
    siblings: list[str] = []  # suffixed folders belonging to a world (e.g. "_nether")
    active_field: str | None = None  # form field naming the active world
    flush: list[str] = []  # command saving the running world before a download

    @property
    def by_file(self) -> bool:
        return self.marker.startswith("*.")


class Vpn(_Strict):
    """A WireGuard server Hivora manages itself: it writes the config and applies it by exec."""

    provider: Literal["wireguard"]
    volume: str  # main-service volume holding the config
    config: str = "wg_confs/wg0.conf"  # path of the server config inside that volume
    interface: str = "wg0"
    port: int = 51820  # UDP port WireGuard listens on in the container
    subnet: str = "10.8.0.0/24"
    endpoint_field: str  # form field: public address clients connect to
    port_field: str | None = None  # form field: published UDP port (default: `port`)
    subnet_field: str | None = None  # form field: VPN network (default: `subnet`)
    server_ip_field: str | None = None  # form field: server address (default: first host)
    dns_field: str | None = None  # form field: DNS given to clients
    allowed_ips_field: str | None = None  # form field: default traffic sent through the VPN
    zones_field: str | None = None  # form field: zone slugs whose networks the VPN joins


class Proxy(_Strict):
    """A Caddy Hivora drives: it writes the sites file and reloads it by exec. Caddy gets
    and renews the certificates itself (Let's Encrypt, HTTP challenge on ports 80/443)."""

    provider: Literal["caddy"]
    volume: str  # main-service volume where Hivora writes the sites file
    sites: str = "sites.caddy"  # its name in that volume (imported by the main config)
    config: str = "/etc/caddy/Caddyfile"  # main config inside the container (reloaded)
    data_volume: str  # main-service volume holding Caddy's data (the certificates)
    zones_field: str  # form field: zone slugs whose networks the proxy joins


class GameUpload(_Strict):
    """Files the deploy form takes before the first start (e.g. a modded server's mods):
    offered while the form matches ``when``, placed in ``<volume>/<path>`` before ``up``.
    ``loader``: the .jar loader they must be for (a .jar for another one is refused)."""

    when: dict[str, str] = {}  # form field -> value, all equal
    label: Localized
    volume: str = "data"
    path: Annotated[RelPath, Field(min_length=1)]
    accept: list[Annotated[str, Field(pattern=r"^\.[a-z0-9]{1,10}$")]] = [".jar"]
    loader: Literal["fabric", "quilt", "forge", "neoforge", "plugin"] | None = None

    def matches(self, values: Mapping[str, Any]) -> bool:
        return all(str(values.get(k)) == v for k, v in self.when.items())


class Game(_Strict):
    # Server console: command run (with a TTY) in the main service, e.g. ["rcon-cli"].
    console: list[str] | None = None
    commands: list[GameCommand] = []  # the console's command guide
    # Who runs players/lists/saves commands: the container's user, or PUID:PGID
    # (a server dropped to PUID cannot be reached from root without ptrace).
    run_as: Literal["container", "app"] = "container"
    players: GamePlayers | None = None
    lists: list[GameList] = []
    saves: GameSaves | None = None
    uploads: list[GameUpload] = []  # first one matching the form wins
    max_players: int | str | None = None
    stop_command: str | None = None  # graceful stop through the console
    # The DNS SRV prefix the game's client looks up: a VPN name gives it the game port.
    srv: Annotated[str, Field(pattern=r"^_[a-z0-9-]+\._(tcp|udp)$")] | None = None


class Defaults(_Strict):
    zone: str | None = None
    restart: Literal["no", "always", "unless-stopped", "on-failure"] = "unless-stopped"


class Connection(_Strict):
    """How a tool reaches this app through a link field (``link.<field>.*``): its service
    (default: the main one) and port; the database, user and password as this app's own
    form knows them (``database``, ``user``: expressions; ``password``: a secret field)."""

    service: str | None = None
    port: Annotated[int, Field(ge=1, le=65535)]
    database: str | None = None
    user: str | None = None
    password: Annotated[str, Field(pattern=FIELD_ID)] | None = None


class Template(_Strict):
    api_version: Literal["hivora/v1"] = Field(alias="apiVersion")
    kind: Literal["Template"]
    metadata: Metadata
    requirements: Requirements
    form: Form = Form()
    services: Annotated[dict[str, ServiceSpec], Field(min_length=1)]
    access: Access | None = None
    backup: Backup | None = None
    update: Update | None = None
    game: Game | None = None
    vpn: Vpn | None = None
    proxy: Proxy | None = None
    logs: Logs = Logs()
    defaults: Defaults = Defaults()
    # Form fields highlighted on the app page (e.g. server type, version, memory).
    summary: list[str] = []
    connection: Connection | None = None  # how a linked tool reaches this app

    def with_defaults(self, inputs: Mapping[str, Any]) -> dict[str, Any]:
        """The form's values with the fields' defaults for those not given."""
        return {**{f.id: f.default for f in self.form.fields}, **inputs}

    @property
    def main_service(self) -> str:
        return next(
            (n for n, s in self.services.items() if s.role == "main"), next(iter(self.services))
        )

    @model_validator(mode="after")
    def _check_references(self) -> "Template":
        fields = {f.id: f for f in self.form.fields}
        if len(fields) != len(self.form.fields):
            raise ValueError("duplicate form field ids")
        if unknown := set(self.summary) - set(fields):
            raise ValueError(f"summary lists unknown fields {sorted(unknown)}")
        for f in fields.values():
            flag = f.link.password_if if f.link else None
            if flag and (flag not in fields or fields[flag].type != "boolean"):
                raise ValueError(f"field {f.id!r}: password_if must name a boolean field")
        if c := self.connection:
            if c.service is not None and c.service not in self.services:
                raise ValueError(f"connection: unknown service {c.service!r}")
            if c.password and (c.password not in fields or fields[c.password].type != "secret"):
                raise ValueError("connection.password must name a secret field")
        if self.vpn:
            v = self.vpn
            refs = (v.endpoint_field, v.dns_field, v.allowed_ips_field, v.zones_field,
                    v.port_field, v.subnet_field, v.server_ip_field)  # fmt: skip
            if missing := [r for r in refs if r and r not in fields]:
                raise ValueError(f"vpn: unknown form fields {missing}")
            vols = {vol.name for vol in self.services[self.main_service].volumes}
            if self.vpn.volume not in vols:
                raise ValueError("vpn.volume: not a volume of the main service")
        if self.game:
            for ref in (
                *(gl.enabled_field for gl in self.game.lists),
                self.game.saves.active_field if self.game.saves else None,
            ):
                if ref and ref not in fields:
                    raise ValueError(f"game: unknown form field {ref!r}")
            main = self.services.get(self.main_service)
            if (
                self.game.saves
                and main
                and self.game.saves.volume not in {v.name for v in main.volumes}
            ):
                raise ValueError("game.saves: unknown volume of the main service")
        names = set(self.services)
        for name, svc in self.services.items():
            if svc.tag_select and (svc.arch or svc.tag_select.field not in fields):
                raise ValueError(f"service {name!r}: tag_select needs a form field and no arch")
            if extra := set(svc.arch) - set(self.requirements.arch):
                raise ValueError(f"service {name!r}: image for unsupported arch {sorted(extra)}")
            if unknown := set(svc.depends_on) - names:
                raise ValueError(f"service {name!r} depends on unknown {sorted(unknown)}")
            if undeclared := set(svc.env_if) - set(svc.env):
                raise ValueError(f"service {name!r}: env_if: unknown env {sorted(undeclared)}")
            if unknown := set(svc.env_if.values()) - set(fields):
                raise ValueError(f"service {name!r}: env_if: unknown fields {sorted(unknown)}")
            for port in svc.ports:
                if isinstance(port.container, str):
                    m = PORT_FIELD.fullmatch(port.container)
                    field = fields.get(m.group(1)) if m else None
                    if field is None or field.type != "port" or port.host is not None:
                        raise ValueError(f"service {name!r}: container port from a form field "
                                         "needs a port field and no host")  # fmt: skip
                if (ref := port.exposure_field) is None:
                    continue
                field = fields.get(ref)
                choices = {o.value for o in (field.options or [])} if field else set()
                if not field or field.type != "select" or choices - {"internal", "lan", "public"}:
                    raise ValueError(f"service {name!r}: exposure_field needs a select field "
                                     "of internal, lan, public")  # fmt: skip
        exprs = (e for text in iter_strings(self.model_dump()) for e in find_expressions(text))
        for expr in exprs:
            ns, rest = expr.namespace, expr.path[1:]
            if ns in ("form", "secret"):
                field = fields.get(rest[0])
                if field is None or len(rest) != 1:
                    raise ValueError(f"{expr.source!r}: unknown form field")
                if (ns == "secret") != (field.type == "secret"):
                    raise ValueError(f"{expr.source!r}: use secret.* for secret fields only")
            elif ns == "service" and (rest[0] not in names or rest[1:] != ("host",)):
                raise ValueError(f"{expr.source!r}: expected service.<name>.host")
            elif ns == "link" and (rest[0] not in fields or fields[rest[0]].type != "app"):
                raise ValueError(f"{expr.source!r}: link.<field> needs an app field")
        return self

    def check_pinned(self) -> None:
        """Official templates must pin every image by digest."""
        for name, svc in self.services.items():
            choices = svc.tag_select.choices if svc.tag_select else []
            for tag in (svc.tag, *(v.tag for v in svc.arch.values()), *(c.tag for c in choices)):
                if not DIGEST.search(tag):
                    raise ValueError(f"service {name!r}: tag must be pinned by digest")
