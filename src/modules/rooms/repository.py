import uuid
from dataclasses import dataclass
from typing import Any, NamedTuple

from sqlalchemy import Select, case, func, literal, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.models import RoomMember, RoomRole, RoomVisibility, StudyRoom, User


@dataclass(frozen=True)
class RoomSummary:
    room: StudyRoom
    member_count: int
    role: RoomRole | None


class MemberDetail(NamedTuple):
    membership: RoomMember
    name: str
    email: str


class Candidate(NamedTuple):
    user_id: uuid.UUID
    name: str
    email: str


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


async def get_member_detail(
    db: AsyncSession,
    *,
    room_id: uuid.UUID,
    user_id: uuid.UUID,
) -> MemberDetail | None:
    result = await db.execute(
        select_member_details().where(
            RoomMember.room_id == room_id,
            RoomMember.user_id == user_id,
        ),
    )
    row = result.first()
    return MemberDetail(*row) if row else None


async def list_member_details(
    db: AsyncSession,
    *,
    room_id: uuid.UUID,
) -> list[MemberDetail]:
    owner_first = case((RoomMember.role == RoomRole.OWNER, 0), else_=1)
    result = await db.execute(
        select_member_details()
        .where(RoomMember.room_id == room_id)
        .order_by(owner_first, RoomMember.joined_at),
    )
    return [MemberDetail(*row) for row in result.all()]


def select_member_details() -> Select[tuple[RoomMember, str, str]]:
    return select(RoomMember, User.name, User.email).join(
        User,
        User.id == RoomMember.user_id,
    )


async def list_candidates(
    db: AsyncSession,
    *,
    room_id: uuid.UUID,
    organization_id: uuid.UUID,
) -> list[Candidate]:
    is_room_member = (
        select(RoomMember.id)
        .where(RoomMember.room_id == room_id, RoomMember.user_id == User.id)
        .exists()
    )
    result = await db.execute(
        select(User.id, User.name, User.email)
        .where(
            User.organization_id == organization_id,
            User.is_active.is_(True),
            ~is_room_member,
        )
        .order_by(User.name),
    )
    return [Candidate(*row) for row in result.all()]


async def get_organization_user(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    organization_id: uuid.UUID,
) -> User | None:
    result = await db.execute(
        select(User).where(
            User.id == user_id,
            User.organization_id == organization_id,
            User.is_active.is_(True),
        ),
    )
    return result.scalar_one_or_none()


async def create_room(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    owner_user_id: uuid.UUID,
    name: str,
    description: str | None,
    visibility: RoomVisibility,
    join_role: RoomRole,
) -> StudyRoom:
    room = StudyRoom(
        organization_id=organization_id,
        owner_user_id=owner_user_id,
        name=name,
        description=description,
        visibility=visibility,
        join_role=join_role,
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


async def update_member_role(
    db: AsyncSession,
    *,
    membership: RoomMember,
    role: RoomRole,
) -> RoomMember:
    membership.role = role
    await db.flush()
    return membership


async def remove_member(db: AsyncSession, *, membership: RoomMember) -> None:
    await db.delete(membership)
    await db.flush()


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


async def append_board_stroke(
    db: AsyncSession,
    *,
    room_id: uuid.UUID,
    stroke: dict[str, Any],
    max_strokes: int,
) -> bool:
    """Appends the stroke in one atomic UPDATE; False when the board is already full.

    The capacity check lives in the WHERE clause, so two concurrent writers
    cannot both pass it (there is no read-modify-write in Python).
    """
    strokes_key = literal_column("'strokes'")
    current_strokes = func.coalesce(
        StudyRoom.board_state.op("->")(strokes_key),
        literal([], JSONB),
    )
    result = await db.execute(
        update(StudyRoom)
        .where(
            StudyRoom.id == room_id,
            func.jsonb_array_length(current_strokes) < max_strokes,
        )
        .values(
            board_state=func.jsonb_build_object(
                strokes_key,
                current_strokes.op("||")(literal([stroke], JSONB)),
            ),
        )
        .execution_options(synchronize_session=False),
    )
    return result.rowcount == 1


async def clear_board(db: AsyncSession, *, room_id: uuid.UUID) -> None:
    await db.execute(
        update(StudyRoom)
        .where(StudyRoom.id == room_id)
        .values(board_state={"strokes": []})
        .execution_options(synchronize_session=False),
    )
