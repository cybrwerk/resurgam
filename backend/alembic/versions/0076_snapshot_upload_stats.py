"""Backup snapshots: PBS's per-snapshot upload statistics from the manifest
(`chunk_upload_stats`), the source of the change rate per workload (ADR 0034).

Revision ID: 0076
Revises: 0075
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0076"
down_revision: str | None = "0075"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("upload_chunk_count", "upload_bytes", "upload_compressed_bytes", "upload_duplicate_chunks")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column("backup_snapshots", sa.Column(name, sa.BigInteger(), nullable=True))
    op.add_column("backup_snapshots", sa.Column("upload_stats_state", sa.String(20), nullable=True))


def downgrade() -> None:
    op.drop_column("backup_snapshots", "upload_stats_state")
    for name in reversed(_COLUMNS):
        op.drop_column("backup_snapshots", name)
