import uuid
from dataclasses import dataclass
from datetime import timedelta

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import get_settings
from src.core.exceptions import AppError
from src.core.security import create_access_token
from src.models import RoomMember, RoomRole, RoomVisibility, StudyRoom, User
from src.modules.rooms import repository
from src.modules.rooms.board import WS_TICKET_TYPE
from src.modules.rooms.schemas import (
    BoardTicketResponse,
    RoomCandidateListResponse,
    RoomCandidateResponse,
    RoomCreateRequest,
    RoomListResponse,
    RoomMemberAddRequest,
    RoomMemberListResponse,
    RoomMemberResponse,
    RoomMemberUpdateRequest,
    RoomResponse,
    RoomUpdateRequest,
)

# Provisional global cap. If per-room limits are needed, add a `max_members`
# column to study_rooms (Alembic migration, default 20).
MAX_ROOM_MEMBERS = 20


@dataclass(frozen=True)
class VisibleRoom:
    room: StudyRoom
    membership: RoomMember | None

    @property
    def role(self) -> RoomRole | None:
        return self.membership.role if self.membership else None


async def list_rooms(db: AsyncSession, *, current_user: User) -> RoomListResponse:
    summaries = await repository.list_visible_rooms(
        db,
        organization_id=current_user.organization_id,
        user_id=current_user.id,
    )
    items = [
        build_room_response(
            summary.room,
            member_count=summary.member_count,
            role=summary.role,
        )
        for summary in summaries
    ]
    return RoomListResponse(items=items, total=len(items))


async def create_room(
    db: AsyncSession,
    *,
    current_user: User,
    request: RoomCreateRequest,
) -> RoomResponse:
    room = await repository.create_room(
        db,
        organization_id=current_user.organization_id,
        owner_user_id=current_user.id,
        name=request.name,
        description=request.description,
        visibility=request.visibility,
        join_role=request.join_role,
    )
    await repository.add_member(
        db,
        room_id=room.id,
        user_id=current_user.id,
        role=RoomRole.OWNER,
    )
    member_count = await repository.count_members(db, room_id=room.id)
    await db.commit()
    return build_room_response(room, member_count=member_count, role=RoomRole.OWNER)


async def get_room(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
) -> RoomResponse:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    member_count = await repository.count_members(db, room_id=room_id)
    return build_room_response(visible.room, member_count=member_count, role=visible.role)


async def join_room(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
) -> RoomResponse:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    member_count = await repository.count_members(db, room_id=room_id)
    if visible.membership is not None:
        return build_room_response(visible.room, member_count=member_count, role=visible.role)
    if member_count >= MAX_ROOM_MEMBERS:
        raise room_full()
    joined_role = visible.room.join_role
    await repository.add_member(
        db,
        room_id=room_id,
        user_id=current_user.id,
        role=joined_role,
    )
    await db.commit()
    return build_room_response(
        visible.room,
        member_count=member_count + 1,
        role=joined_role,
    )


async def update_room(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
    request: RoomUpdateRequest,
) -> RoomResponse:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    ensure_owner(visible, current_user, action="update")
    changes = request.model_dump(exclude_unset=True)
    if changes:
        await repository.update_room(db, room=visible.room, changes=changes)
        await db.commit()
    member_count = await repository.count_members(db, room_id=room_id)
    return build_room_response(visible.room, member_count=member_count, role=RoomRole.OWNER)


async def delete_room(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
) -> None:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    ensure_owner(visible, current_user, action="delete")
    await repository.delete_room(db, room=visible.room)
    await db.commit()


async def list_members(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
) -> RoomMemberListResponse:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    if visible.membership is None:
        raise not_room_member()
    details = await repository.list_member_details(db, room_id=room_id)
    items = [build_member_response(detail) for detail in details]
    return RoomMemberListResponse(items=items, total=len(items))


async def list_candidates(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
) -> RoomCandidateListResponse:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    ensure_owner(visible, current_user, action="see candidates for")
    candidates = await repository.list_candidates(
        db,
        room_id=room_id,
        organization_id=current_user.organization_id,
    )
    items = [build_candidate_response(candidate) for candidate in candidates]
    return RoomCandidateListResponse(items=items, total=len(items))


async def add_member(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
    request: RoomMemberAddRequest,
) -> RoomMemberResponse:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    ensure_owner(visible, current_user, action="add members to")
    await ensure_user_can_be_added(
        db,
        current_user=current_user,
        room_id=room_id,
        user_id=request.user_id,
    )
    await repository.add_member(db, room_id=room_id, user_id=request.user_id, role=request.role)
    await db.commit()
    # Read after the commit: joined_at is assigned by the database.
    detail = await repository.get_member_detail(db, room_id=room_id, user_id=request.user_id)
    return build_member_response(detail)


async def update_member_role(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
    user_id: uuid.UUID,
    request: RoomMemberUpdateRequest,
) -> RoomMemberResponse:
    target = await load_manageable_member(
        db,
        current_user=current_user,
        room_id=room_id,
        user_id=user_id,
    )
    if target.membership.role != request.role:
        await repository.update_member_role(db, membership=target.membership, role=request.role)
        await db.commit()
    return build_member_response(target)


async def remove_member(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    target = await load_manageable_member(
        db,
        current_user=current_user,
        room_id=room_id,
        user_id=user_id,
    )
    await repository.remove_member(db, membership=target.membership)
    await db.commit()


async def leave_room(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
) -> None:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    if visible.membership is None:
        raise member_not_found()
    if is_owner(visible, current_user):
        raise owner_cannot_leave()
    await repository.remove_member(db, membership=visible.membership)
    await db.commit()


async def create_board_ticket(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
) -> BoardTicketResponse:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    if visible.membership is None:
        raise not_room_member()
    lifetime = timedelta(minutes=get_settings().websocket_token_expire_minutes)
    ticket = create_access_token(
        str(current_user.id),
        expires_delta=lifetime,
        extra_claims={"typ": WS_TICKET_TYPE, "room_id": str(room_id)},
    )
    return BoardTicketResponse(ticket=ticket, expires_in=int(lifetime.total_seconds()))


async def ensure_user_can_be_added(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    organization_user = await repository.get_organization_user(
        db,
        user_id=user_id,
        organization_id=current_user.organization_id,
    )
    if organization_user is None:
        raise user_not_found()
    if await repository.get_membership(db, room_id=room_id, user_id=user_id) is not None:
        raise already_room_member()
    if await repository.count_members(db, room_id=room_id) >= MAX_ROOM_MEMBERS:
        raise room_full()


async def load_manageable_member(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
    user_id: uuid.UUID,
) -> repository.MemberDetail:
    visible = await load_visible_room(db, current_user=current_user, room_id=room_id)
    ensure_owner(visible, current_user, action="manage members of")
    target = await repository.get_member_detail(db, room_id=room_id, user_id=user_id)
    if target is None:
        raise member_not_found()
    if target.membership.role == RoomRole.OWNER:
        raise owner_role_locked()
    return target


async def load_visible_room(
    db: AsyncSession,
    *,
    current_user: User,
    room_id: uuid.UUID,
) -> VisibleRoom:
    room = await repository.get_room(
        db,
        room_id=room_id,
        organization_id=current_user.organization_id,
    )
    if room is None:
        raise room_not_found()
    membership = await repository.get_membership(
        db,
        room_id=room_id,
        user_id=current_user.id,
    )
    if room.visibility == RoomVisibility.PRIVATE and membership is None:
        raise room_not_found()
    return VisibleRoom(room=room, membership=membership)


def ensure_owner(visible: VisibleRoom, current_user: User, *, action: str) -> None:
    if not is_owner(visible, current_user):
        raise AppError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="room_forbidden",
            message=f"Only the room owner can {action} it",
        )


def is_owner(visible: VisibleRoom, current_user: User) -> bool:
    return visible.role == RoomRole.OWNER or visible.room.owner_user_id == current_user.id


def build_room_response(
    room: StudyRoom,
    *,
    member_count: int,
    role: RoomRole | None,
) -> RoomResponse:
    return RoomResponse(
        id=room.id,
        name=room.name,
        description=room.description or "",
        visibility=room.visibility,
        join_role=room.join_role,
        member_count=member_count,
        max_members=MAX_ROOM_MEMBERS,
        role=role,
        is_member=role is not None,
        created_at=room.created_at,
    )


def build_member_response(detail: repository.MemberDetail) -> RoomMemberResponse:
    membership = detail.membership
    return RoomMemberResponse(
        user_id=membership.user_id,
        name=detail.name,
        email=detail.email,
        role=membership.role,
        joined_at=membership.joined_at,
    )


def build_candidate_response(candidate: repository.Candidate) -> RoomCandidateResponse:
    return RoomCandidateResponse(
        user_id=candidate.user_id,
        name=candidate.name,
        email=candidate.email,
    )


def room_not_found() -> AppError:
    return AppError(
        status_code=status.HTTP_404_NOT_FOUND,
        error_code="room_not_found",
        message="Room not found",
    )


def room_full() -> AppError:
    return AppError(
        status_code=status.HTTP_409_CONFLICT,
        error_code="room_full",
        message="Room has reached its member limit",
    )


def user_not_found() -> AppError:
    return AppError(
        status_code=status.HTTP_404_NOT_FOUND,
        error_code="user_not_found",
        message="User not found",
    )


def already_room_member() -> AppError:
    return AppError(
        status_code=status.HTTP_409_CONFLICT,
        error_code="already_room_member",
        message="User is already a member of the room",
    )


def not_room_member() -> AppError:
    return AppError(
        status_code=status.HTTP_403_FORBIDDEN,
        error_code="not_room_member",
        message="Only room members can see its members",
    )


def member_not_found() -> AppError:
    return AppError(
        status_code=status.HTTP_404_NOT_FOUND,
        error_code="member_not_found",
        message="Member not found",
    )


def owner_role_locked() -> AppError:
    return AppError(
        status_code=status.HTTP_409_CONFLICT,
        error_code="owner_role_locked",
        message="The room owner cannot be changed or removed",
    )


def owner_cannot_leave() -> AppError:
    return AppError(
        status_code=status.HTTP_409_CONFLICT,
        error_code="owner_cannot_leave",
        message="The room owner cannot leave the room",
    )
