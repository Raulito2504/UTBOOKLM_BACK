import uuid

from fastapi import APIRouter, WebSocket, status

from src.api.v1.dependencies import CurrentUser, DatabaseSession
from src.modules.rooms import board, service
from src.modules.rooms.schemas import (
    BoardTicketResponse,
    RoomCandidateListResponse,
    RoomCreateRequest,
    RoomListResponse,
    RoomMemberAddRequest,
    RoomMemberListResponse,
    RoomMemberResponse,
    RoomMemberUpdateRequest,
    RoomResponse,
    RoomUpdateRequest,
)

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    return {"module": "rooms", "status": "ready"}


@router.get("", response_model=RoomListResponse)
async def list_rooms(
    db: DatabaseSession,
    current_user: CurrentUser,
) -> RoomListResponse:
    return await service.list_rooms(db, current_user=current_user)


@router.post(
    "",
    response_model=RoomResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_room(
    db: DatabaseSession,
    current_user: CurrentUser,
    request: RoomCreateRequest,
) -> RoomResponse:
    return await service.create_room(db, current_user=current_user, request=request)


@router.get("/{room_id}", response_model=RoomResponse)
async def get_room(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
) -> RoomResponse:
    return await service.get_room(db, current_user=current_user, room_id=room_id)


@router.post("/{room_id}/join", response_model=RoomResponse)
async def join_room(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
) -> RoomResponse:
    return await service.join_room(db, current_user=current_user, room_id=room_id)


@router.patch("/{room_id}", response_model=RoomResponse)
async def update_room(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
    request: RoomUpdateRequest,
) -> RoomResponse:
    return await service.update_room(
        db,
        current_user=current_user,
        room_id=room_id,
        request=request,
    )


@router.delete("/{room_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_room(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
) -> None:
    await service.delete_room(db, current_user=current_user, room_id=room_id)


@router.get("/{room_id}/members", response_model=RoomMemberListResponse)
async def list_members(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
) -> RoomMemberListResponse:
    return await service.list_members(db, current_user=current_user, room_id=room_id)


@router.get("/{room_id}/candidates", response_model=RoomCandidateListResponse)
async def list_candidates(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
) -> RoomCandidateListResponse:
    return await service.list_candidates(db, current_user=current_user, room_id=room_id)


@router.post(
    "/{room_id}/members",
    response_model=RoomMemberResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_member(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
    request: RoomMemberAddRequest,
) -> RoomMemberResponse:
    return await service.add_member(
        db,
        current_user=current_user,
        room_id=room_id,
        request=request,
    )


# Declared before "/members/{user_id}" so "me" is not parsed as a user id.
@router.delete("/{room_id}/members/me", status_code=status.HTTP_204_NO_CONTENT)
async def leave_room(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
) -> None:
    return await service.leave_room(db, current_user=current_user, room_id=room_id)


@router.patch("/{room_id}/members/{user_id}", response_model=RoomMemberResponse)
async def update_member_role(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
    user_id: uuid.UUID,
    request: RoomMemberUpdateRequest,
) -> RoomMemberResponse:
    return await service.update_member_role(
        db,
        current_user=current_user,
        room_id=room_id,
        user_id=user_id,
        request=request,
    )


@router.delete("/{room_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    return await service.remove_member(
        db,
        current_user=current_user,
        room_id=room_id,
        user_id=user_id,
    )


@router.post("/{room_id}/board/ticket", response_model=BoardTicketResponse)
async def create_board_ticket(
    db: DatabaseSession,
    current_user: CurrentUser,
    room_id: uuid.UUID,
) -> BoardTicketResponse:
    return await service.create_board_ticket(db, current_user=current_user, room_id=room_id)


@router.websocket("/{room_id}/ws")
async def board_socket(
    websocket: WebSocket,
    room_id: uuid.UUID,
    ticket: str | None = None,
) -> None:
    await board.handle_board_connection(websocket, room_id, ticket)
