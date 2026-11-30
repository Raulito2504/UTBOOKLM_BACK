from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from src.models import RoomRole, RoomVisibility


class RoomCreateRequest(BaseModel):
    model_config = {"str_strip_whitespace": True}

    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    visibility: RoomVisibility = RoomVisibility.PRIVATE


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
