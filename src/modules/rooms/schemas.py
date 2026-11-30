from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.models import RoomRole, RoomVisibility


class RoomCreateRequest(BaseModel):
    model_config = {"str_strip_whitespace": True}

    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    visibility: RoomVisibility = RoomVisibility.PRIVATE


class RoomUpdateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    visibility: RoomVisibility | None = None

    # Validators run only for provided values, so an omitted name stays allowed.
    @field_validator("name")
    @classmethod
    def reject_null_name(cls, name: str | None) -> str:
        if name is None:
            raise ValueError("name cannot be null")
        return name

    @field_validator("description")
    @classmethod
    def blank_description_becomes_none(cls, description: str | None) -> str | None:
        return description or None


class RoomResponse(BaseModel):
    id: UUID
    name: str
    description: str
    visibility: RoomVisibility
    member_count: int
    max_members: int
    role: RoomRole | None
    is_member: bool
    created_at: datetime


class RoomListResponse(BaseModel):
    items: list[RoomResponse]
    total: int


class RoomEvent(BaseModel):
    type: str
    payload: dict


class RoomMemberResponse(BaseModel):
    user_id: UUID
    role: RoomRole
