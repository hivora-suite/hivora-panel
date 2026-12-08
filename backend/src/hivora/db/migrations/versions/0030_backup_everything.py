"""Backups hold every writable mount unless excluded: volume_mount.backup now means
"backed up by default" (re-creatable caches stay out), and an app's own choices.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-08 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Template volumes marked `backup: false`: caches, media, re-downloadable game files, and
# configuration Hivora writes again itself (web servers' sites, the proxy's routes).
CACHES = (("7-days-to-die", "serverfiles"), ("7-days-to-die", "backups"),
          ("ark-survival-ascended", "server"), ("core-keeper", "files"), ("v-rising", "server"),
          ("immich", "model-cache"), ("stirling-pdf", "tessdata"), ("jellyfin", "cache"),
          ("jellyfin", "media"), ("caddy", "conf"), ("caddy", "config"), ("nginx", "conf"),
          ("httpd", "conf"))  # fmt: skip


def upgrade() -> None:
    with op.batch_alter_table("backup_schedule") as batch:
        batch.add_column(sa.Column("choices", sa.JSON(), nullable=True))
    cache = " OR ".join(
        f"(t.slug = '{slug}' AND volume_mount.source LIKE '%/{name}')" for slug, name in CACHES
    )
    op.execute(f"""
        UPDATE volume_mount SET backup = 1 WHERE backup = 0 AND NOT EXISTS (
            SELECT 1 FROM service s JOIN application a ON a.id = s.app_id
            JOIN template_version t ON t.id = a.template_version_id
            WHERE s.id = volume_mount.service_id AND ({cache}))
    """)  # noqa: S608 (fixed values)


def downgrade() -> None:
    with op.batch_alter_table("backup_schedule") as batch:
        batch.drop_column("choices")
