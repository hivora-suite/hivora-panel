"""An app's files: everything under its folder ``<volumes_root>/<slug>/`` (its bind volumes).

Browse folders, read and edit text files, upload, create folders, rename, delete and
download. Reads go straight to disk (Hivora mounts that folder at the host's path); every
change is an ``app_files`` job in the app's lane, so it never races a deploy.

Paths are relative to the app folder. No symbolic link is followed or accepted on the way.
The top-level folders are the volumes, bind-mounted in the containers: they are never
renamed or removed, and nothing is created next to them. A new file or folder takes the
owner of the folder it lands in (the app's user: PUID:PGID, or e.g. 999 for a database),
a replaced file keeps its owner and mode, so the app can still read what it finds. Files
land in place with one ``os.replace``: the app sees the old file or the new one.
"""

import asyncio
import hashlib
import os
import re
import secrets
import shutil
import stat
import time
import zipfile
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from hivora.core import fs
from hivora.core.archive import DEFAULT_LIMITS, zip_stream
from hivora.core.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from hivora.jobs import Job, JobContext, JobKind
from hivora.templates.schema import GameUpload, Template

if TYPE_CHECKING:
    from hivora.apps.service import AppService

MAX_TEXT = 1024**2  # bytes, read or written by the editor
MAX_LISTED = 2000  # entries of one folder
STAGED = ".hivora-"  # work files in the app folder, never listed
MOD_FOLDERS = {"mods", "plugins"}  # where a .jar's loader is worth reading
# Files sent with a deploy form, waiting for their app: next to the apps' folders (same
# filesystem: moved in with one rename), never inside one. Swept after a day.
STAGING = ".hivora-staging"
STAGING_TTL_S = 24 * 3600
MAX_DEPLOY_UPLOADS = 500
_TOKEN = re.compile(r"^[0-9a-f]{32}$")
LOADERS = {"fabric", "quilt", "forge", "neoforge", "plugin"}

Kind = Literal["dir", "file", "link", "other"]
Op = Literal["write", "upload", "mkdir", "move", "delete"]


class InvalidPathError(ValidationError):
    code = "invalid_path"


class ProtectedPathError(PermissionDeniedError):
    code = "protected_path"


class NotTextError(ValidationError):
    code = "not_text"


class FileTooLargeError(ValidationError):
    code = "file_too_large"


class InvalidJarError(ValidationError):
    code = "invalid_jar"


class FileChangedError(ConflictError):
    code = "file_changed"


class PathExistsError(ConflictError):
    code = "file_exists"


class AppFileNotFoundError(NotFoundError):
    code = "app_file_not_found"


class WrongLoaderError(ValidationError):
    code = "wrong_loader"


class UploadNotAcceptedError(ValidationError):
    code = "upload_not_accepted"


@dataclass(frozen=True, slots=True)
class Staged:
    token: str
    name: str
    size: int
    loader: str | None  # a .jar's loader (see jar_loader)


@dataclass(frozen=True, slots=True)
class Entry:
    name: str
    kind: Kind
    size: int
    modified: float  # POSIX timestamp
    loader: str | None = None  # a .jar in mods/ or plugins/: fabric, forge... or "invalid"


@dataclass(frozen=True, slots=True)
class TextFile:
    path: str
    content: str
    sha256: str
    size: int


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- paths -------------------------------------------------------------------
def check_path(rel: str) -> PurePosixPath:
    """A relative POSIX path, with the archives' size rules. ``""`` is the app folder."""
    if rel == "":
        return PurePosixPath()
    limits = DEFAULT_LIMITS
    parts = rel.split("/")
    if (
        "\x00" in rel or "\\" in rel or rel.startswith("/")
        or any(p in ("", ".", "..") for p in parts)
        or len(parts) > limits.depth
        or len(rel.encode()) > limits.path
        or any(len(p.encode()) > limits.name for p in parts)
        or parts[0].startswith(STAGED)
    ):  # fmt: skip
        raise InvalidPathError("invalid path", path=rel[:200])
    return PurePosixPath(rel)


def resolve(root: Path, rel: str) -> Path:
    """The absolute path; refused if any existing part of it is a symbolic link."""
    path = check_path(rel)
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise PermissionDeniedError("symbolic link in the path", path=rel)
    return current


def inside_volume(rel: str) -> PurePosixPath:
    """A path that may change: inside a volume, never a volume itself."""
    path = check_path(rel)
    if len(path.parts) < 2:
        raise ProtectedPathError("the volumes themselves cannot change", path=rel)
    return path


def _existing(root: Path, rel: str) -> tuple[Path, os.stat_result]:
    target = resolve(root, rel)
    try:
        return target, target.lstat()
    except FileNotFoundError:
        raise AppFileNotFoundError("no such file", path=rel) from None


def _folder(root: Path, rel: str) -> Path:
    target, st = _existing(root, rel)
    if not stat.S_ISDIR(st.st_mode):
        raise InvalidPathError("not a folder", path=rel)
    return target


def _owner_of(folder: Path) -> tuple[int, int]:
    st = folder.stat()
    return st.st_uid, st.st_gid


def _chown(path: Path, uid: int, gid: int) -> None:
    if os.geteuid() == 0:
        os.chown(path, uid, gid, follow_symlinks=False)


def _fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# --- reads -------------------------------------------------------------------
def jar_loader(path: Path) -> str:
    """Which loader a .jar is for, from the files it carries; "invalid" if not a zip."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
    except (zipfile.BadZipFile, OSError):
        return "invalid"
    for marker, loader in (
        ("fabric.mod.json", "fabric"), ("quilt.mod.json", "quilt"),
        ("META-INF/neoforge.mods.toml", "neoforge"), ("META-INF/mods.toml", "forge"),
        ("mcmod.info", "forge"), ("paper-plugin.yml", "plugin"), ("plugin.yml", "plugin"),
    ):  # fmt: skip
        if marker in names:
            return loader
    return "unknown"


def _kind(mode: int) -> Kind:
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    return "link" if stat.S_ISLNK(mode) else "other"


def list_dir(root: Path, rel: str, limit: int = MAX_LISTED) -> tuple[list[Entry], bool]:
    """A folder's entries, folders first; True if the list was cut at ``limit``."""
    if rel == "" and not root.is_dir():
        return [], False  # nothing stored yet (or an adopted app's data lives elsewhere)
    folder = _folder(root, rel)
    mods = folder.name in MOD_FOLDERS and rel != ""
    found: list[Entry] = []
    with os.scandir(folder) as it:
        for e in it:
            if rel == "" and e.name.startswith(STAGED):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            kind = _kind(st.st_mode)
            loader = None
            if mods and kind == "file" and e.name.lower().endswith(".jar"):
                loader = jar_loader(Path(e.path))
            found.append(Entry(e.name, kind, st.st_size, st.st_mtime, loader))
    found.sort(key=lambda x: (x.kind != "dir", x.name.lower()))
    return found[:limit], len(found) > limit


def _read_bytes(target: Path, rel: str, max_size: int) -> bytes:
    try:
        st = target.lstat()
    except FileNotFoundError:
        raise AppFileNotFoundError("no such file", path=rel) from None
    if not stat.S_ISREG(st.st_mode):
        raise NotTextError("not a regular file", path=rel)
    if st.st_size > max_size:
        raise FileTooLargeError("file too large", path=rel, limit=max_size)
    # ponytail: O_NOFOLLOW guards the file itself; a folder swapped for a link between
    # the check and the open is not caught. Open each folder with openat if it matters.
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        data = f.read(max_size + 1)
    if len(data) > max_size:
        raise FileTooLargeError("file too large", path=rel, limit=max_size)
    return data


def read_text(root: Path, rel: str) -> TextFile:
    data = _read_bytes(resolve(root, rel), rel, MAX_TEXT)
    if b"\x00" in data:
        raise NotTextError("not a text file", path=rel)
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        raise NotTextError("not UTF-8 text", path=rel) from None
    return TextFile(rel, content, sha256(data), len(data))


def download_target(root: Path, rel: str) -> tuple[Path, Kind]:
    target, st = _existing(root, rel)
    kind = _kind(st.st_mode)
    if kind not in ("dir", "file") or rel == "":
        raise InvalidPathError("only a file or a folder can be downloaded", path=rel)
    return target, kind


# --- changes (the job) -------------------------------------------------------
def _check_new(root: Path, rel: str, *, overwrite: bool) -> Path:
    """Where a new file goes: its folder exists, the file does not (or may be replaced)."""
    path = inside_volume(rel)
    _folder(root, str(path.parent))
    target = resolve(root, rel)
    if os.path.lexists(target):
        if not overwrite:
            raise PathExistsError("a file with this name already exists", path=rel)
        if not stat.S_ISREG(target.lstat().st_mode):
            raise PathExistsError("a folder with this name already exists", path=rel)
    return target


def _place(staged: Path, target: Path) -> None:
    """Move a staged file into place: the old file's owner and mode, or its folder's owner."""
    if os.path.lexists(target):
        old = target.lstat()
        os.chmod(staged, stat.S_IMODE(old.st_mode))
        _chown(staged, old.st_uid, old.st_gid)
    else:
        os.chmod(staged, 0o644)
        _chown(staged, *_owner_of(target.parent))
    os.replace(staged, target)
    _fsync_dir(target.parent)


def stage_text(root: Path, rel: str, content: str, base_sha256: str | None, staged: Path) -> int:
    """Check an edit, then write its content to ``staged`` (created here). Returns bytes."""
    if "\x00" in content:
        raise NotTextError("not a text file", path=rel)
    data = content.encode("utf-8")
    if len(data) > MAX_TEXT:
        raise FileTooLargeError("file too large", path=rel, limit=MAX_TEXT)
    check_base(root, rel, base_sha256)
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return len(data)


def check_base(root: Path, rel: str, base_sha256: str | None) -> Path:
    """The target, if it is still what the editor read (``None``: it must not exist)."""
    if base_sha256 is None:
        return _check_new(root, rel, overwrite=False)
    inside_volume(rel)
    target = resolve(root, rel)
    if sha256(_read_bytes(target, rel, MAX_TEXT)) != base_sha256:
        raise FileChangedError("the file was changed since it was read", path=rel)
    return target


def apply_text(root: Path, rel: str, staged: Path, base_sha256: str | None) -> bool:
    """Move a staged edit into place if the file is unchanged. True if created."""
    _place(staged, check_base(root, rel, base_sha256))
    return base_sha256 is None


def apply_upload(root: Path, rel: str, staged: Path, *, overwrite: bool) -> bool:
    """Move an uploaded file into place. True if it replaced a file."""
    target = _check_new(root, rel, overwrite=overwrite)
    # A broken .jar stops a modded server at boot: refused here, the old one kept.
    if rel.lower().endswith(".jar") and not zipfile.is_zipfile(staged):
        raise InvalidJarError("not a valid .jar (zip) file", path=rel)
    replaced = os.path.lexists(target)
    _place(staged, target)
    return replaced


def make_dir(root: Path, rel: str) -> None:
    target = _check_new(root, rel, overwrite=False)
    target.mkdir(mode=0o755)
    _chown(target, *_owner_of(target.parent))


def move(root: Path, rel: str, to: str) -> None:
    """Rename or move inside the app folder; never over an existing entry."""
    inside_volume(rel)
    source, _ = _existing(root, rel)
    target = _check_new(root, to, overwrite=False)
    if PurePosixPath(to).is_relative_to(PurePosixPath(rel)):
        raise InvalidPathError("a folder cannot move into itself", path=to)
    os.rename(source, target)


def remove(root: Path, rel: str) -> Kind:
    inside_volume(rel)
    target, st = _existing(root, rel)
    kind = _kind(st.st_mode)
    if kind == "dir":
        shutil.rmtree(target)  # links inside are removed, never followed
    else:
        target.unlink()
    return kind


# --- files sent with a deploy form ---------------------------------------------
def check_name(name: str) -> str:
    """A plain file name (no folder)."""
    if "/" in name or len(check_path(name).parts) != 1:
        raise InvalidPathError("invalid file name", path=name[:200])
    return name


def staged_path(volumes_root: Path, token: str) -> Path:
    if not _TOKEN.match(token):
        raise InvalidPathError("invalid upload token")
    return volumes_root / STAGING / token


def sweep_staging(volumes_root: Path, now: float) -> None:
    folder = volumes_root / STAGING
    if not folder.is_dir():
        return
    for p in folder.iterdir():
        try:
            if now - p.lstat().st_mtime > STAGING_TTL_S:
                p.unlink()
        except FileNotFoundError:
            pass


def check_upload(upload: GameUpload, name: str, path: Path) -> str | None:
    """A file sent for ``upload``: its type, and a .jar's loader. Returns that loader."""
    if not any(name.lower().endswith(ext) for ext in upload.accept):
        raise UploadNotAcceptedError("file type not accepted", name=name, accept=upload.accept)
    if not name.lower().endswith(".jar"):
        return None
    loader = jar_loader(path)
    if loader == "invalid":
        raise InvalidJarError("not a valid .jar (zip) file", path=name)
    if upload.loader and loader in LOADERS and loader != upload.loader:
        raise WrongLoaderError("made for another loader", name=name, loader=loader,
                               expected=upload.loader)  # fmt: skip
    return loader


def deploy_uploads(
    template: Template, values: Mapping[str, Any], files: Sequence[tuple[str, str]],
    volumes_root: Path,
) -> list[dict[str, str]]:  # fmt: skip
    """The deploy job's ``uploads``: each staged file checked, with its path in the app folder."""
    if not files:
        return []
    if len(files) > MAX_DEPLOY_UPLOADS:
        raise UploadNotAcceptedError("too many files", limit=MAX_DEPLOY_UPLOADS)
    game = template.game
    upload = next((u for u in (game.uploads if game else []) if u.matches(values)), None)
    if upload is None:
        raise UploadNotAcceptedError("this form takes no files")
    out, names = [], set()
    for token, name in files:
        staged = staged_path(volumes_root, token)
        if not staged.is_file() or staged.is_symlink():
            raise AppFileNotFoundError("a file sent with the form is gone", path=name)
        check_upload(upload, check_name(name), staged)
        if name in names:
            raise PathExistsError("the same file twice", path=name)
        names.add(name)
        out.append({"token": token, "path": f"{upload.volume}/{upload.path}/{name}"})
    return out


def place_uploads(volumes_root: Path, slug: str, uploads: Sequence[Mapping[str, str]]) -> int:
    """Move a deploy's staged files into its volumes (folders created as their volume's
    owner), before the first start. Returns how many."""
    root = volumes_root / slug
    for u in uploads:
        staged = staged_path(volumes_root, u["token"])
        if not staged.is_file():
            raise AppFileNotFoundError("a file sent with the form is gone", path=u["path"])
        rel = inside_volume(u["path"])
        current = resolve(root, rel.parts[0])
        owner = _owner_of(current)
        for part in rel.parts[1:-1]:
            current = current / part
            if current.is_symlink():
                raise PermissionDeniedError("symbolic link in the path", path=u["path"])
            if not current.exists():
                current.mkdir(mode=0o755)
                _chown(current, *owner)
        _place(staged, resolve(root, str(rel)))
    return len(uploads)


# --- service -----------------------------------------------------------------
class AppFiles:
    """Reads at once; changes queued as ``app_files`` jobs in the app's lane."""

    def __init__(self, apps: "AppService") -> None:
        self.apps = apps

    def register(self) -> None:
        self.apps.jobs.register(JobKind.APP_FILES, self.job)

    async def _root(self, app_id: int) -> tuple[str, Path]:
        async with self.apps.sessions() as session:
            app = await self.apps.get(session, app_id)
        return app.slug, self.apps.volumes_dir(app.slug)

    async def _enqueue(self, app_id: int, slug: str, **params: object) -> Job:
        async with self.apps.sessions() as session, session.begin():
            job = self.apps.jobs.add(session, JobKind.APP_FILES, app_id=app_id, app_slug=slug,
                                     params=params)  # fmt: skip
        self.apps.jobs.wake()
        return job

    async def list(self, app_id: int, rel: str) -> tuple[list[Entry], bool]:
        _, root = await self._root(app_id)
        return await asyncio.to_thread(list_dir, root, rel)

    async def read(self, app_id: int, rel: str) -> TextFile:
        _, root = await self._root(app_id)
        return await asyncio.to_thread(read_text, root, rel)

    async def download(
        self, app_id: int, rel: str
    ) -> tuple[Path, Kind, AsyncIterator[bytes] | None]:
        slug, root = await self._root(app_id)
        target, kind = await asyncio.to_thread(download_target, root, rel)
        self.apps.bus.publish("app.file_downloaded", app=slug, path=rel)
        return target, kind, zip_stream([target], target.parent) if kind == "dir" else None

    async def write(self, app_id: int, rel: str, content: str, base_sha256: str | None) -> Job:
        """Checked and staged here (nothing queued if wrong); checked again by the job."""
        slug, root = await self._root(app_id)
        staged = root / f"{STAGED}edit-{secrets.token_hex(8)}"
        try:
            size = await asyncio.to_thread(stage_text, root, rel, content, base_sha256, staged)
            return await self._enqueue(app_id, slug, op="write", path=rel, staged=staged.name,
                                       base_sha256=base_sha256, bytes=size)  # fmt: skip
        except BaseException:
            staged.unlink(missing_ok=True)
            raise

    async def upload(self, app_id: int, folder: str, name: str, overwrite: bool,
                     body: AsyncIterator[bytes], length: int | None) -> Job:  # fmt: skip
        slug, root = await self._root(app_id)
        if not name or "/" in name:
            raise InvalidPathError("invalid file name", path=name[:200])
        rel = f"{folder}/{name}" if folder else name
        await asyncio.to_thread(_check_new, root, rel, overwrite=overwrite)
        if length is not None:
            free = (await asyncio.to_thread(shutil.disk_usage, root)).free
            if free < length + DEFAULT_LIMITS.free_margin:
                raise fs.NotEnoughSpaceError("not enough disk space", needed=length, free=free)
        staged = root / f"{STAGED}upload-{secrets.token_hex(8)}"
        size = await fs.receive_upload(body, staged)  # removed by itself on error
        try:
            return await self._enqueue(app_id, slug, op="upload", path=rel, staged=staged.name,
                                       overwrite=overwrite, bytes=size)  # fmt: skip
        except BaseException:
            staged.unlink(missing_ok=True)
            raise

    async def stage(self, name: str, body: AsyncIterator[bytes], length: int | None) -> Staged:
        """A file sent with a deploy form, kept until that deploy (a day at most)."""
        check_name(name)
        root = self.apps.settings.volumes_root
        folder = root / STAGING
        await asyncio.to_thread(sweep_staging, root, time.time())
        await asyncio.to_thread(folder.mkdir, 0o700, True, True)
        if length is not None:
            free = (await asyncio.to_thread(shutil.disk_usage, folder)).free
            if free < length + DEFAULT_LIMITS.free_margin:
                raise fs.NotEnoughSpaceError("not enough disk space", needed=length, free=free)
        token = secrets.token_hex(16)
        staged = folder / token
        size = await fs.receive_upload(body, staged)
        loader = None
        if name.lower().endswith(".jar"):
            loader = await asyncio.to_thread(jar_loader, staged)
        return Staged(token, name, size, loader)

    async def make_dir(self, app_id: int, rel: str) -> Job:
        slug, root = await self._root(app_id)
        await asyncio.to_thread(_check_new, root, rel, overwrite=False)
        return await self._enqueue(app_id, slug, op="mkdir", path=rel)

    async def move(self, app_id: int, rel: str, to: str) -> Job:
        slug, root = await self._root(app_id)
        inside_volume(rel)
        await asyncio.to_thread(_existing, root, rel)
        await asyncio.to_thread(_check_new, root, to, overwrite=False)
        return await self._enqueue(app_id, slug, op="move", path=rel, to=to)

    async def remove(self, app_id: int, rel: str) -> Job:
        slug, root = await self._root(app_id)
        inside_volume(rel)
        await asyncio.to_thread(_existing, root, rel)
        return await self._enqueue(app_id, slug, op="delete", path=rel)

    async def job(self, ctx: JobContext) -> None:
        """The app_files job: one change, checked again against the disk as it is now."""
        p = ctx.params
        op: Op = p["op"]
        rel: str = p["path"]
        root = self.apps.volumes_dir(ctx.app_slug or "")
        name: str = p.get("staged") or ""
        if name and (not name.startswith(STAGED) or "/" in name):
            raise InvalidPathError("invalid staged file")
        staged = root / name if name else None
        try:
            match op:
                case "write":
                    assert staged is not None
                    created = await asyncio.to_thread(
                        apply_text, root, rel, staged, p["base_sha256"]
                    )
                    await ctx.log(f"{'created' if created else 'saved'} {rel} ({p['bytes']} bytes)")
                case "upload":
                    assert staged is not None
                    replaced = await asyncio.to_thread(apply_upload, root, rel, staged,
                                                       overwrite=p["overwrite"])  # fmt: skip
                    await ctx.log(
                        f"{'replaced' if replaced else 'added'} {rel} ({p['bytes']} bytes)"
                    )
                case "mkdir":
                    await asyncio.to_thread(make_dir, root, rel)
                    await ctx.log(f"created folder {rel}")
                case "move":
                    await asyncio.to_thread(move, root, rel, p["to"])
                    await ctx.log(f"moved {rel} to {p['to']}")
                case "delete":
                    kind = await asyncio.to_thread(remove, root, rel)
                    await ctx.log(f"removed {'folder ' if kind == 'dir' else ''}{rel}")
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        extra = {"to": p["to"]} if op == "move" else {}
        self.apps.bus.publish("app.file_changed", app=ctx.app_slug, op=op, path=rel, **extra)
