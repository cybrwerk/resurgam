from typing import Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: Literal["ok"] = Field(
        default="ok",
        description="Always `ok` while the API answers.",
    )


class ReadinessResponse(BaseModel):
    status: Literal["ready", "degraded"] = Field(
        description="`ready`, or `degraded` when the database is unreachable.",
    )
    database: Literal["ok", "unreachable"] = Field(
        description="`ok` or `unreachable`.",
    )


class VersionResponse(BaseModel):
    version: str = Field(
        description="Running RESURGAM release version (MAJOR.MINOR.PATCH), or `0.0.0-dev` for an unversioned dev checkout.",
        examples=["0.2.0"],
    )
