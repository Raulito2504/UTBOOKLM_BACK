import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.models import RoomMember, RoomRole, RoomVisibility, StudyRoom


@dataclass(frozen=True)
class RoomSummary:
    room: StudyRoom
    member_count: int
    role: RoomRole | None


async def list_visible_rooms(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
) -> list[RoomSummary]:
    my_membership = aliased(RoomMember)
    member_counts = (
        select(RoomMember.room_id, func.count().label("member_count"))
        .group_by(RoomMember.room_id)
        .subquery()
    )
    result = await db.execute(
        select(
            StudyRoom,
            func.coalesce(member_counts.c.member_count, 0),
            my_membership.role,
        )
        .outerjoin(member_counts, member_counts.c.room_id == StudyRoom.id)
        .outerjoin(
            my_membership,
            (my_membership.room_id == StudyRoom.id)
            & (my_membership.user_id == user_id),
        )
        .where(
            StudyRoom.organization_id == organization_id,
            or_(
                StudyRoom.visibility == RoomVisibility.PUBLIC,
                my_membership.id.is_not(None),
            ),
        )
        .order_by(StudyRoom.created_at.desc()),
    )
    return [
        RoomSummary(room=room, member_count=member_count, role=role)
        for room, member_count, role in result.all()
    ]


async def get_room(
    db: AsyncSession,
    *,
    room_id: uuid.UUID,
    organization_id: uuid.UUID,
) -> StudyRoom | None:
    result = await db.execute(
        select(StudyRoom).where(
            StudyRoom.id == room_id,
            StudyRoom.organization_id == organization_id,
        ),
    )
    return result.scalar_one_or_none()


async def get_membership(
    db: AsyncSession,
    *,
    room_id: uuid.UUID,
    user_id: uuid.UUID,
) -> RoomMember | None:
    result = await db.execute(
        select(RoomMember).where(
            RoomMember.room_id == room_id,
            RoomMember.user_id == user_id,
        ),
    )
    return result.scalar_one_or_none()


async def count_members(db: AsyncSession, *, room_id: uuid.UUID) -> int:
    result = await db.execute(
        select(func.count()).select_from(RoomMember).where(RoomMember.room_id == room_id),
    )
    return result.scalar_one()


async def list_room_members(
    db: AsyncSession,
    *,
    room_id: uuid.UUID,
) -> list[RoomMember]:
    result = await db.execute(
        select(RoomMember).where(RoomMember.room_id == room_id),
    )
    return list(result.scalars().all())


async def create_room(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    owner_user_id: uuid.UUID,
    name: str,
    description: str | None,
    visibility: RoomVisibility,
) -> StudyRoom:
    room = StudyRoom(
        organization_id=organization_id,
        owner_user_id=owner_user_id,
        name=name,
        description=description,
        visibility=visibility,
    )
    db.add(room)
    await db.flush()
    await db.refresh(room)
    return room


async def add_member(
    db: AsyncSession,
    *,
    room_id: uuid.UUID,
    user_id: uuid.UUID,
    role: RoomRole,
) -> RoomMember:
    member = RoomMember(room_id=room_id, user_id=user_id, role=role)
    db.add(member)
    await db.flush()
    return member


async def update_room(
    db: AsyncSession,
    *,
    room: StudyRoom,
    changes: dict[str, Any],
) -> StudyRoom:
    for field, value in changes.items():
        setattr(room, field, value)
    await db.flush()
    await db.refresh(room)
    return room


async def delete_room(db: AsyncSession, *, room: StudyRoom) -> None:
    await db.delete(room)
    await db.flush()
