import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from resurgam_api.db import Base
from resurgam_api.models.base import CreatedAtMixin, UUIDPrimaryKeyMixin


class SnapshotRemovalAcceptance(Base, UUIDPrimaryKeyMixin, CreatedAtMixin):
    """A platform admin accepting the suspicious backup deletions of one
    workload (ADR 0040), with a reason: every suspicious removal of the group
    detected up to `removed_through` stops raising an alarm. Append-only:
    migration 0085's trigger rejects UPDATE and DELETE. `backup_group_id` has
    no foreign key on purpose -- the history must outlive the group."""

    __tablename__ = "snapshot_removal_acceptances"

    backup_group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    removed_through: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
