"""Types and writes shared by the app commands (deploy, settings update, hand-written
compose, free images)."""

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hivora.apps.models import (
    Application,
    AppRevision,
    AppSecret,
    DesiredState,
    Service,
)
from hivora.apps.ports import PortConflict
from hivora.core.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from hivora.crypto.cipher import Purpose, Sealed, SecretBox
from hivora.jobs import Job, JobKind, JobQueue

LABEL_COMPOSE_SERVICE = "com.docker.compose.service"


class AppNotFoundError(NotFoundError):
    code = "app_not_found"


class PortConflictError(ConflictError):
    code = "port_conflict"


class UnsupportedArchitectureError(ValidationError):
    code = "unsupported_architecture"


class GamesDisabledError(PermissionDeniedError):
    code = "games_disabled"


class LabsDisabledError(PermissionDeniedError):
    code = "labs_disabled"


class LabsVpnRequiredError(ConflictError):
    code = "labs_vpn_required"


@dataclass(frozen=True, slots=True)
class DeployRequest:
    template: str
    name: str
    inputs: dict[str, Any] = field(default_factory=dict)
    slug: str | None = None
    zone: str | None = None  # zone slug; None: "unclassified"
    access: Literal["public", "lan"] | None = None  # its ports on the Internet or LAN only
    # Files sent with the form (staged: token, file name), placed before the first start.
    uploads: list[tuple[str, str]] = field(default_factory=list)


def slugify(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:50].strip("-") or "app"


async def free_slug(session: AsyncSession, base: str) -> str:
    """``base``, or ``base-2``, ``base-3``… the first one no app uses yet."""
    taken = set(await session.scalars(
        select(Application.slug).where(Application.slug.like(f"{base}%"))
    ))  # fmt: skip
    if base not in taken:
        return base
    return next(f"{base}-{n}" for n in range(2, 10_000) if f"{base}-{n}" not in taken)


def secret_context(app_id: int, key: str) -> str:
    return f"app:{app_id}:{key}"


def conflict_dict(conflict: PortConflict) -> dict[str, Any]:
    return {
        "port": conflict.port,
        "protocol": conflict.protocol,
        "used_by": conflict.used_by,
        "suggestion": conflict.suggestion,
    }


async def get_app(session: AsyncSession, app_id: int) -> Application:
    app = await session.get(Application, app_id)
    if app is None:
        raise AppNotFoundError(str(app_id))
    return app


async def decrypt_secrets(session: AsyncSession, box: SecretBox, app_id: int) -> dict[str, str]:
    rows = await session.scalars(select(AppSecret).where(AppSecret.app_id == app_id))
    return {
        s.key: box.open(
            Purpose.APP_SECRET, Sealed(s.nonce, s.ciphertext), secret_context(app_id, s.key)
        )
        for s in rows
    }


async def latest_revision(session: AsyncSession, app_id: int) -> AppRevision | None:
    latest: AppRevision | None = await session.scalar(
        select(AppRevision).where(AppRevision.app_id == app_id)
        .order_by(AppRevision.number.desc()).limit(1)
    )  # fmt: skip
    return latest


def store_secrets(session: AsyncSession, box: SecretBox, app_id: int,
                  secrets: dict[str, str]) -> None:  # fmt: skip
    """Seal each secret value and add it to the caller's transaction."""
    for key, value in secrets.items():
        sealed = box.seal(Purpose.APP_SECRET, value, secret_context(app_id, key))
        session.add(
            AppSecret(app_id=app_id, key=key, ciphertext=sealed.ciphertext, nonce=sealed.nonce)
        )


async def queue_revision(
    session: AsyncSession, jobs: JobQueue, app: Application, revision: AppRevision,
    services: list[Service], params: dict[str, Any] | None = None,
) -> Job:  # fmt: skip
    """The declared services now describe ``revision``: replace them, add the revision and
    queue the job applying it, all in the caller's transaction."""
    # Delete the old services first (orphan cascade + flush): same names, unique per app.
    app.services.clear()
    await session.flush()
    app.services = services
    session.add(revision)
    await session.flush()
    app.desired_state = DesiredState.RUNNING
    return jobs.add(session, JobKind.UPDATE, app_id=app.id, app_slug=app.slug,
                    params={"revision_id": revision.id} | (params or {}))  # fmt: skip
