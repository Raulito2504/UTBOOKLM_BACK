"""Real-time room whiteboard over WebSocket.

JSON text frames:
  server -> client  {"type": "snapshot", "strokes": [...], "role": "..."}  once, on connect
  client -> server  {"type": "stroke", "stroke": {color, width, points}} | {"type": "clear"}
  server -> room    {"type": "stroke", "stroke": {...}} | {"type": "clear"}  (sender included)
  server -> sender  {"type": "error", "error_code": "..."}  (the connection stays open)

The client authenticates with a short-lived ticket (see `service.create_board_ticket`)
sent as the `ticket` query parameter, because browsers cannot set headers on a WebSocket.
"""

import json
import uuid
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_sessionmaker
from src.core.security import TokenExpiredError, TokenInvalidError, decode_token
from src.models import RoomRole, StudyRoom, User
from src.modules.auth import repository as auth_repository
from src.modules.rooms import repository
from src.modules.rooms.schemas import MAX_STROKE_POINTS, BoardStrokeRequest
from src.modules.rooms.ws import manager

__all__ = [
    "CLOSE_FORBIDDEN",
    "CLOSE_NOT_FOUND",
    "CLOSE_UNAUTHORIZED",
    "MAX_BOARD_STROKES",
    "MAX_STROKE_POINTS",
    "WS_TICKET_TYPE",
    "handle_board_connection",
]

MAX_BOARD_STROKES = 2000
WS_TICKET_TYPE = "ws"

CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_NOT_FOUND = 4404

INVALID_MESSAGE = "invalid_message"
BOARD_READ_ONLY = "board_read_only"
BOARD_FORBIDDEN = "board_forbidden"
BOARD_FULL = "board_full"


class MessageType(StrEnum):
    SNAPSHOT = "snapshot"
    STROKE = "stroke"
    CLEAR = "clear"
    ERROR = "error"


@dataclass(frozen=True)
class BoardEntry:
    user: User
    role: RoomRole
    strokes: list[dict[str, Any]]


class BoardRejected(Exception):
    """The connection must end with this WebSocket close code."""

    def __init__(self, close_code: int) -> None:
        super().__init__(close_code)
        self.close_code = close_code


class BoardMessageError(Exception):
    """The message is refused; the sender is told why and stays connected."""

    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


async def handle_board_connection(
    websocket: WebSocket,
    room_id: uuid.UUID,
    ticket: str | None,
) -> None:
    # Accept before validating: a socket refused before the handshake reaches the
    # browser as a plain HTTP 403, which hides the 44xx close code.
    await websocket.accept()
    try:
        entry = await authorize_connection(room_id, ticket)
        await serve_board(websocket, room_id, entry)
    except BoardRejected as rejection:
        await websocket.close(code=rejection.close_code)


async def authorize_connection(room_id: uuid.UUID, ticket: str | None) -> BoardEntry:
    user_id = read_ticket_user_id(ticket, room_id)
    # One short session per operation: the socket lives for hours, so it must
    # never hold a pooled database connection while it waits for the client.
    async with get_sessionmaker()() as db:
        user = await load_active_user(db, user_id)
        room = await load_room(db, room_id, user)
        role = await load_member_role(db, room_id, user.id)
    return BoardEntry(user=user, role=role, strokes=(room.board_state or {}).get("strokes", []))


def read_ticket_user_id(ticket: str | None, room_id: uuid.UUID) -> uuid.UUID:
    if ticket is None:
        raise unauthorized()
    try:
        claims = decode_token(ticket)
    except (TokenExpiredError, TokenInvalidError):
        raise unauthorized() from None
    # An ordinary access token carries no `typ`, so it cannot open a board.
    if claims.get("typ") != WS_TICKET_TYPE or claims.get("room_id") != str(room_id):
        raise unauthorized()
    try:
        return uuid.UUID(claims["sub"])
    except (KeyError, ValueError, TypeError):
        raise unauthorized() from None


async def load_active_user(db: AsyncSession, user_id: uuid.UUID) -> User:
    user = await auth_repository.get_user_by_id(db, user_id=user_id)
    if user is None or not user.is_active:
        raise unauthorized()
    return user


async def load_room(db: AsyncSession, room_id: uuid.UUID, user: User) -> StudyRoom:
    room = await repository.get_room(
        db,
        room_id=room_id,
        organization_id=user.organization_id,
    )
    if room is None:
        raise BoardRejected(CLOSE_NOT_FOUND)
    return room


async def load_member_role(db: AsyncSession, room_id: uuid.UUID, user_id: uuid.UUID) -> RoomRole:
    membership = await repository.get_membership(db, room_id=room_id, user_id=user_id)
    if membership is None:
        raise BoardRejected(CLOSE_FORBIDDEN)
    return membership.role


async def serve_board(websocket: WebSocket, room_id: uuid.UUID, entry: BoardEntry) -> None:
    room_key = str(room_id)
    manager.register(room_key, websocket)
    try:
        with suppress(WebSocketDisconnect):
            await websocket.send_json(snapshot_message(entry))
            await receive_messages(websocket, room_id, entry.user)
    finally:
        manager.disconnect(room_key, websocket)


async def receive_messages(websocket: WebSocket, room_id: uuid.UUID, user: User) -> None:
    while True:
        frame = await websocket.receive_text()
        try:
            await handle_frame(room_id, user, frame)
        except BoardMessageError as error:
            await websocket.send_json(error_message(error.error_code))


async def handle_frame(room_id: uuid.UUID, user: User, frame: str) -> None:
    message = parse_message(frame)
    match message.get("type"):
        case MessageType.STROKE:
            await apply_stroke(room_id, user, parse_stroke(message))
        case MessageType.CLEAR:
            await apply_clear(room_id, user)
        case _:
            raise BoardMessageError(INVALID_MESSAGE)


async def apply_stroke(room_id: uuid.UUID, user: User, request: BoardStrokeRequest) -> None:
    stroke = {"id": str(uuid.uuid4()), "author_id": str(user.id), **request.model_dump()}
    async with get_sessionmaker()() as db:
        await require_writer(db, room_id, user)
        was_appended = await repository.append_board_stroke(
            db,
            room_id=room_id,
            stroke=stroke,
            max_strokes=MAX_BOARD_STROKES,
        )
        if not was_appended:
            raise BoardMessageError(BOARD_FULL)
        await db.commit()
    # Broadcast only after the commit and outside the session: peers must never
    # see a stroke that is not persisted, nor wait on an open transaction.
    await manager.broadcast(str(room_id), {"type": MessageType.STROKE, "stroke": stroke})


async def apply_clear(room_id: uuid.UUID, user: User) -> None:
    async with get_sessionmaker()() as db:
        role = await require_writer(db, room_id, user)
        if role != RoomRole.OWNER:
            raise BoardMessageError(BOARD_FORBIDDEN)
        await repository.clear_board(db, room_id=room_id)
        await db.commit()
    await manager.broadcast(str(room_id), {"type": MessageType.CLEAR})


async def require_writer(db: AsyncSession, room_id: uuid.UUID, user: User) -> RoomRole:
    # The role is read again on every write: the owner may have changed or
    # removed this member since the socket was opened.
    role = await load_member_role(db, room_id, user.id)
    if role == RoomRole.READER:
        raise BoardMessageError(BOARD_READ_ONLY)
    return role


def parse_message(frame: str) -> dict[str, Any]:
    try:
        message = json.loads(frame)
    except json.JSONDecodeError:
        raise BoardMessageError(INVALID_MESSAGE) from None
    if not isinstance(message, dict):
        raise BoardMessageError(INVALID_MESSAGE)
    return message


def parse_stroke(message: dict[str, Any]) -> BoardStrokeRequest:
    try:
        return BoardStrokeRequest.model_validate(message.get("stroke"))
    except ValidationError:
        raise BoardMessageError(INVALID_MESSAGE) from None


def snapshot_message(entry: BoardEntry) -> dict[str, Any]:
    return {"type": MessageType.SNAPSHOT, "strokes": entry.strokes, "role": entry.role.value}


def error_message(error_code: str) -> dict[str, str]:
    return {"type": MessageType.ERROR, "error_code": error_code}


def unauthorized() -> BoardRejected:
    return BoardRejected(CLOSE_UNAUTHORIZED)
