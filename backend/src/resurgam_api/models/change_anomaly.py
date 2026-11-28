import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from resurgam_api.db import Base
from resurgam_api.models.base import CreatedAtMixin, UUIDPrimaryKeyMixin


class ChangeAnomalyAcceptance(Base, UUIDPrimaryKeyMixin, CreatedAtMixin):
    """A platform admin accepting a suspicious backup as a normal change
    (ADR 0035), with a reason. Append-only: migration 0077's trigger rejects
    UPDATE and DELETE. `backup_group_id` has no foreign key on purpose -- the
    history must outlive a removed datastore and its groups."""

    __tablename__ = "change_anomaly_acceptances"

    backup_group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    snapshot_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
