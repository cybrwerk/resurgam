from pydantic import BaseModel, Field


class ErrorResponse(BaseModel):
    """The body of every error RESURGAM answers with (4xx and 5xx)."""

    code: str = Field(
        description="Stable machine-readable error code, e.g. `validation_error`, `not_found`, "
        "`restore_plan_checks_failed`, `http_401`, `internal_error`."
    )
    message: str = Field(description="Human-readable explanation, safe to show to the user.")
    correlation_id: str = Field(
        description="ID of this request in RESURGAM's logs and audit trail (also sent as the `X-Request-ID` "
        "response header); quote it when reporting a problem."
    )
    details: dict | None = Field(
        default=None,
        description="Extra structured information, depending on `code`. For `validation_error` (HTTP 422): "
        '`{"errors": [{"field": "...", "message": "...", "type": "..."}]}` -- one entry per invalid field; '
        "the submitted value is never echoed back. Null when there is nothing to add.",
    )


VALIDATION_ERROR_EXAMPLE = {
    "code": "validation_error",
    "message": "email: value is not a valid email address",
    "correlation_id": "6f1c2d9e-4b7a-4c3e-9a51-2f0e8b7d1c44",
    "details": {"errors": [{"field": "email", "message": "value is not a valid email address", "type": "value_error"}]},
}
