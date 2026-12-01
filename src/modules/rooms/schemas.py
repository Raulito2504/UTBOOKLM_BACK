from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from src.models import RoomRole, RoomVisibility

AssignableRoomRole = Literal[RoomRole.EDITOR, RoomRole.READER]

MAX_STROKE_POINTS = 2000
MAX_STROKE_WIDTH = 20

HexColor = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]
StrokeWidth = Annotated[int, Field(ge=1, le=MAX_STROKE_WIDTH)]
# Coordinates are relative to the board, so any client resolution draws the same stroke.
UnitCoordinate = Annotated[float, Field(ge=0, le=1)]
Point = Annotated[list[UnitCoordinate], Field(min_length=2, max_length=2)]


class RoomCreateRequest(BaseModel):
    model_config = {"str_strip_whitespace": True}

    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    visibility: RoomVisibility = RoomVisibility.PRIVATE
    join_role: AssignableRoomRole = RoomRole.READER


class RoomUpdateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    visibility: RoomVisibility | None = None
    join_role: AssignableRoomRole | None = None

    # Validators run only for provided values, so an omitted field stays allowed.
    @field_validator("name", "join_role")
    @classmethod
    def reject_null_value(cls, value: object, info: ValidationInfo) -> object:
        if value is None:
            raise ValueError(f"{info.field_name} cannot be null")
        return value

    @field_validator("description")
    @classmethod
    def blank_description_becomes_none(cls, description: str | None) -> str | None:
        return description or None


class RoomResponse(BaseModel):
    id: UUID
    name: str
    description: str
    visibility: RoomVisibility
    join_role: RoomRole
    member_count: int
    max_members: int
    role: RoomRole | None
    is_member: bool
    created_at: datetime


class RoomListResponse(BaseModel):
    items: list[RoomResponse]
    total: int


class RoomMemberAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    role: AssignableRoomRole


class RoomMemberUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: AssignableRoomRole


class RoomMemberResponse(BaseModel):
    user_id: UUID
    name: str
    email: str
    role: RoomRole
    joined_at: datetime


class RoomMemberListResponse(BaseModel):
    items: list[RoomMemberResponse]
    total: int


class RoomCandidateResponse(BaseModel):
    user_id: UUID
    name: str
    email: str


class RoomCandidateListResponse(BaseModel):
    items: list[RoomCandidateResponse]
    total: int


class BoardTicketResponse(BaseModel):
    ticket: str
    expires_in: int


class BoardStrokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    color: HexColor
    width: StrokeWidth
    points: list[Point] = Field(min_length=1, max_length=MAX_STROKE_POINTS)
