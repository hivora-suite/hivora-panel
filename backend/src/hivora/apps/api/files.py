"""File manager routes (/api/v1/apps/{id}/files): an app's folder, its bind volumes.

Reads answer at once; every change is an ``app_files`` job (202 + job reference).
"""

from dataclasses import asdict
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from hivora.apps.api.common import JobRef, job_ref
from hivora.apps.files import AppFiles, Kind
from hivora.web.deps import Operator, RuntimeDep

router = APIRouter(tags=["files"])

RelPath = Annotated[str, Query(max_length=1024)]  # relative to the app folder; "": itself


class EntryOut(BaseModel):
    name: str
    kind: Kind
    size: int
    modified: float
    loader: str | None


class FolderOut(BaseModel):
    path: str
    entries: list[EntryOut]
    truncated: bool


class TextFileOut(BaseModel):
    path: str
    content: str
    sha256: str
    size: int


class TextFileIn(BaseModel):
    path: str = Field(max_length=1024)
    content: str = Field(max_length=1024**2)
    base_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class PathIn(BaseModel):
    path: str = Field(max_length=1024)


class MoveIn(BaseModel):
    path: str = Field(max_length=1024)
    to: str = Field(max_length=1024)


def files(rt: RuntimeDep) -> AppFiles:
    return AppFiles(rt.apps)


class StagedOut(BaseModel):
    token: str
    name: str
    size: int
    loader: str | None


@router.post("/uploads", status_code=201)
async def stage_upload(
    request: Request, _: Operator, rt: RuntimeDep, name: str = Query(max_length=255)
) -> StagedOut:
    """A file for a deploy form (raw body), kept until that deploy: a day at most."""
    length = request.headers.get("content-length", "")
    size = int(length) if length.isdigit() else None
    return StagedOut(**asdict(await files(rt).stage(name, request.stream(), size)))


@router.get("/{app_id}/files")
async def list_folder(app_id: int, _: Operator, rt: RuntimeDep, path: RelPath = "") -> FolderOut:
    entries, truncated = await files(rt).list(app_id, path)
    return FolderOut(path=path, entries=[EntryOut(**asdict(e)) for e in entries],
                     truncated=truncated)  # fmt: skip


@router.get("/{app_id}/files/content")
async def read_file(app_id: int, _: Operator, rt: RuntimeDep, path: RelPath = "") -> TextFileOut:
    return TextFileOut(**asdict(await files(rt).read(app_id, path)))


@router.put("/{app_id}/files/content", status_code=202)
async def write_file(app_id: int, body: TextFileIn, _: Operator, rt: RuntimeDep) -> JobRef:
    """``base_sha256``: the file as read (refused if it changed since); null creates it."""
    return job_ref(await files(rt).write(app_id, body.path, body.content, body.base_sha256))


@router.post("/{app_id}/files/upload", status_code=202)
async def upload_file(
    app_id: int, request: Request, _: Operator, rt: RuntimeDep,
    folder: RelPath = "", name: str = Query(max_length=255), overwrite: bool = False,
) -> JobRef:  # fmt: skip
    """Raw file body, streamed to disk (10 GB max), moved into place by the job."""
    length = request.headers.get("content-length", "")
    size = int(length) if length.isdigit() else None
    return job_ref(await files(rt).upload(app_id, folder, name, overwrite, request.stream(), size))


@router.post("/{app_id}/files/folder", status_code=202)
async def make_folder(app_id: int, body: PathIn, _: Operator, rt: RuntimeDep) -> JobRef:
    return job_ref(await files(rt).make_dir(app_id, body.path))


@router.post("/{app_id}/files/move", status_code=202)
async def move(app_id: int, body: MoveIn, _: Operator, rt: RuntimeDep) -> JobRef:
    return job_ref(await files(rt).move(app_id, body.path, body.to))


@router.delete("/{app_id}/files", status_code=202)
async def remove(app_id: int, _: Operator, rt: RuntimeDep, path: RelPath = "") -> JobRef:
    return job_ref(await files(rt).remove(app_id, path))


@router.get("/{app_id}/files/download", response_model=None)
async def download(
    app_id: int, _: Operator, rt: RuntimeDep, path: RelPath = ""
) -> FileResponse | StreamingResponse:
    """A file as is, a folder as a .zip streamed on the fly."""
    target, kind, stream = await files(rt).download(app_id, path)
    name = target.name + (".zip" if kind == "dir" else "")
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if stream is not None:
        return StreamingResponse(stream, media_type="application/zip", headers=headers)
    return FileResponse(target, media_type="application/octet-stream", headers=headers)
