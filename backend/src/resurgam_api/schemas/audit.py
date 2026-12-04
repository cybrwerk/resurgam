from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class AuditEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(
        description="Audit event ID.",
    )
    occurred_at: datetime = Field(
        description="When the action happened.",
    )
    actor_user_id: UUID | None = Field(
        description="User who performed the action; null for system actions or a deleted user.",
    )
    actor_label: str | None = Field(
        default=None,
        description="Actor's display name and email, snapshotted at write time -- stays correct even after the "
        "user account is deleted (actor_user_id alone would go null). Null only for events recorded before this "
        "field existed, or with no actor at all (a system-initiated event).",
    )
    actor_is_breakglass: bool = Field(
        default=False,
        description="Whether this action was taken via the emergency break-glass credential, snapshotted at write "
        "time for the same reason as actor_label.",
    )
    action: str = Field(
        description="What happened, e.g. `restore_plan_created` or `user_disabled`.",
    )
    target_type: str | None = Field(
        description="Kind of object acted on, e.g. `restore_plan`, `user`, `pbs_instance`.",
    )
    target_id: str | None = Field(
        description="ID of that object, if any.",
    )
    correlation_id: str | None = Field(
        description="Request correlation ID (also in the server logs) to tie related entries together.",
    )
    detail: dict | None = Field(
        description="Action-specific details as JSON (never secrets).",
    )
    customer_id: UUID | None = Field(
        description="Customer the action concerns, if any (used for customer-scoped audit views).",
    )
