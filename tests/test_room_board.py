"""Room whiteboard (W1-W10): ticket, WebSocket protocol and atomic persistence.

Reading order: scenario tables, the tests grouped by spec, then the helpers and
fakes they rely on. The WebSocket module `src.modules.rooms.board` does not
exist before the feature, so it is imported lazily inside the fakes.
"""

import asyncio
import importlib
import json
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import NamedTuple, Self
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from rooms_support import (
    FakeDb,
    assert_app_error,
    membership_factory,
    room_factory,
    user_factory,
)
from sqlalchemy.dialects import postgresql
from starlette.websockets import WebSocketDisconnect

from src.api.v1.dependencies import get_current_user
from src.core.config import get_settings
from src.core.database import get_db
from src.core.exceptions import AppError
from src.core.security import create_access_token, decode_token
from src.main import app
from src.models import RoomRole, RoomVisibility
from src.modules.auth import repository as auth_repository
from src.modules.rooms import repository, schemas, service
from src.modules.rooms.ws import RoomConnectionManager

UNAUTHORIZED_CLOSE_CODE = 4401
FORBIDDEN_CLOSE_CODE = 4403
NOT_FOUND_CLOSE_CODE = 4404

READ_ONLY_ERROR = "board_read_only"
FORBIDDEN_ERROR = "board_forbidden"
FULL_ERROR = "board_full"
INVALID_MESSAGE_ERROR = "invalid_message"

CLEAR_MESSAGE = {"type": "clear"}
TICKET_CLOCK_TOLERANCE_SECONDS = 10
MAX_STROKE_POINTS = 2000

WRITER_ROLES = [RoomRole.OWNER, RoomRole.EDITOR]
ALL_ROLES = [RoomRole.OWNER, RoomRole.EDITOR, RoomRole.READER]


# --- Scenario tables --------------------------------------------------------

# A ticket that is unusable even though its owner is a member of the room.
unusable_tickets = [
    pytest.param(lambda user, room_id: None, id="missing_ticket"),
    pytest.param(lambda user, room_id: "not-a-jwt", id="malformed_ticket"),
    pytest.param(
        lambda user, room_id: issue_ticket(user, room_id, lifetime=timedelta(minutes=-1)),
        id="expired_ticket",
    ),
    pytest.param(
        lambda user, room_id: issue_access_token(user),
        id="ordinary_access_token",
    ),
    pytest.param(
        lambda user, room_id: issue_ticket(user, uuid4()),
        id="ticket_issued_for_another_room",
    ),
]

# Overrides that make an otherwise valid stroke invalid (schema and socket).
invalid_stroke_overrides = [
    pytest.param({"color": "red"}, id="color_is_a_name"),
    pytest.param({"color": "#12345"}, id="color_is_too_short"),
    pytest.param({"color": "#12345g"}, id="color_is_not_hexadecimal"),
    pytest.param({"width": 0}, id="width_below_minimum"),
    pytest.param({"width": 21}, id="width_above_maximum"),
    pytest.param({"points": []}, id="no_points"),
    pytest.param({"points": [[0.5, 0.5]] * (MAX_STROKE_POINTS + 1)}, id="too_many_points"),
    pytest.param({"points": [[-0.1, 0.5]]}, id="x_below_range"),
    pytest.param({"points": [[0.5, 1.1]]}, id="y_above_range"),
    pytest.param({"points": [[0.1, 0.2, 0.3]]}, id="point_with_three_coordinates"),
    pytest.param({"id": "client-chosen"}, id="extra_field"),
]

# Messages that change the board, built lazily because the builders live below.
write_messages = [
    pytest.param(lambda: stroke_message(), id="stroke"),
    pytest.param(lambda: CLEAR_MESSAGE, id="clear"),
]

# Raw frames that are not a well-formed board message.
malformed_frames = [
    pytest.param("not json", id="not_json"),
    pytest.param("[1, 2]", id="json_array"),
    pytest.param('"stroke"', id="json_string"),
    pytest.param('{"type": "teleport"}', id="unknown_type"),
    pytest.param('{"type": "stroke"}', id="stroke_without_payload"),
    pytest.param('{"type": "stroke", "stroke": "scribble"}', id="stroke_is_not_an_object"),
    pytest.param('{"stroke": {"color": "#000000"}}', id="missing_type"),
]


# --- W1: ticket -------------------------------------------------------------


def test_w1_ticket_response_exposes_ticket_and_expiry() -> None:
    assert set(schemas.BoardTicketResponse.model_fields) == {"ticket", "expires_in"}


@pytest.mark.parametrize("role", ALL_ROLES)
def test_w1_member_receives_a_ws_ticket_bound_to_user_and_room(role, board_repository) -> None:
    room = board_repository.add_room()
    user = user_factory(organization_id=room.organization_id)
    board_repository.set_role(room, user, role)

    response = request_ticket(user, room.id)

    assert isinstance(response, schemas.BoardTicketResponse)
    assert_ticket_claims(response.ticket, user, room.id)


def test_w1_ticket_lives_for_the_configured_minutes(board_repository) -> None:
    room = board_repository.add_room()
    user = user_factory(organization_id=room.organization_id)
    board_repository.set_role(room, user, RoomRole.READER)
    configured_seconds = get_settings().websocket_token_expire_minutes * 60

    response = request_ticket(user, room.id)

    claims = decode_token(response.ticket)
    seconds_left = claims["exp"] - datetime.now(UTC).timestamp()
    assert response.expires_in == configured_seconds
    assert abs(seconds_left - configured_seconds) <= TICKET_CLOCK_TOLERANCE_SECONDS


def test_w1_unknown_room_is_not_found(board_repository) -> None:
    user = user_factory()

    with pytest.raises(AppError) as error:
        request_ticket(user, uuid4())

    assert_app_error(error, status_code=404, error_code="room_not_found")


def test_w1_private_room_stays_hidden_from_non_members(board_repository) -> None:
    room = board_repository.add_room(visibility=RoomVisibility.PRIVATE)
    user = user_factory(organization_id=room.organization_id)

    with pytest.raises(AppError) as error:
        request_ticket(user, room.id)

    assert_app_error(error, status_code=404, error_code="room_not_found")


def test_w1_public_room_requires_membership_for_a_ticket(board_repository) -> None:
    room = board_repository.add_room(visibility=RoomVisibility.PUBLIC)
    user = user_factory(organization_id=room.organization_id)

    with pytest.raises(AppError) as error:
        request_ticket(user, room.id)

    assert_app_error(error, status_code=403, error_code="not_room_member")


def test_w1_ticket_route_is_mounted_and_returns_the_ticket_schema() -> None:
    path = "/api/v1/rooms/{room_id}/board/ticket"

    operation = app.openapi()["paths"][path]["post"]

    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema["$ref"].endswith("/BoardTicketResponse")


def test_w1_ticket_endpoint_serves_a_member_over_http(board_repository, monkeypatch) -> None:
    room = board_repository.add_room()
    user = user_factory(organization_id=room.organization_id)
    board_repository.set_role(room, user, RoomRole.EDITOR)

    response = post_ticket_over_http(monkeypatch, user, room.id)

    body = response.json()
    assert response.status_code == 200
    assert set(body) == {"ticket", "expires_in"}
    assert_ticket_claims(body["ticket"], user, room.id)


def test_w1_ticket_endpoint_rejects_a_non_member_over_http(board_repository, monkeypatch) -> None:
    room = board_repository.add_room(visibility=RoomVisibility.PUBLIC)
    user = user_factory(organization_id=room.organization_id)

    response = post_ticket_over_http(monkeypatch, user, room.id)

    assert response.status_code == 403
    assert response.json()["error_code"] == "not_room_member"


# --- W2: connection is authenticated and authorised --------------------------


def test_w2_close_codes_are_exposed_by_the_board_module() -> None:
    board = board_module()

    assert board.CLOSE_UNAUTHORIZED == UNAUTHORIZED_CLOSE_CODE
    assert board.CLOSE_FORBIDDEN == FORBIDDEN_CLOSE_CODE
    assert board.CLOSE_NOT_FOUND == NOT_FOUND_CLOSE_CODE


@pytest.mark.parametrize("build_ticket", unusable_tickets)
def test_w2_unusable_ticket_closes_as_unauthorized(world, build_ticket) -> None:
    owner = world.add_member(RoomRole.OWNER)
    ticket = build_ticket(owner.user, world.room.id)

    code = world.close_code_after_connect(ticket)

    assert code == UNAUTHORIZED_CLOSE_CODE
    assert_no_board_activity(world)


def test_w2_ticket_of_an_unknown_user_closes_as_unauthorized(world) -> None:
    stranger = user_factory(organization_id=world.room.organization_id)

    code = world.close_code_after_connect(issue_ticket(stranger, world.room.id))

    assert code == UNAUTHORIZED_CLOSE_CODE
    assert_no_board_activity(world)


def test_w2_inactive_user_closes_as_unauthorized(world) -> None:
    inactive_owner = world.add_member(RoomRole.OWNER, is_active=False)

    code = world.close_code_after_connect(inactive_owner.ticket)

    assert code == UNAUTHORIZED_CLOSE_CODE
    assert_no_board_activity(world)


def test_w2_unknown_room_closes_as_not_found(world) -> None:
    owner = world.add_member(RoomRole.OWNER)
    missing_room_id = uuid4()

    code = world.close_code_after_connect(
        issue_ticket(owner.user, missing_room_id),
        room_id=missing_room_id,
    )

    assert code == NOT_FOUND_CLOSE_CODE
    assert_no_board_activity(world)


def test_w2_room_of_another_organization_closes_as_not_found(world) -> None:
    outsider = world.add_member(RoomRole.EDITOR, organization_id=uuid4())

    code = world.close_code_after_connect(outsider.ticket)

    assert code == NOT_FOUND_CLOSE_CODE
    assert_no_board_activity(world)


@pytest.mark.parametrize("visibility", [RoomVisibility.PUBLIC, RoomVisibility.PRIVATE])
def test_w2_non_member_closes_as_forbidden(world, visibility) -> None:
    world.room.visibility = visibility
    non_member = world.add_member(None)

    code = world.close_code_after_connect(non_member.ticket)

    assert code == FORBIDDEN_CLOSE_CODE
    assert_no_board_activity(world)


# --- W3: snapshot on connect -------------------------------------------------


@pytest.mark.parametrize("role", ALL_ROLES)
def test_w3_member_receives_the_stored_strokes_and_their_role(world, role) -> None:
    strokes = [stored_stroke(), stored_stroke()]
    world.room.board_state = {"strokes": strokes}
    member = world.add_member(role)

    with world.join(member) as socket:
        snapshot = socket.snapshot

    assert snapshot == {"type": "snapshot", "strokes": strokes, "role": role.value}


@pytest.mark.parametrize("board_state", [None, {"strokes": []}], ids=["null_state", "no_strokes"])
def test_w3_empty_board_sends_an_empty_snapshot(world, board_state) -> None:
    world.room.board_state = board_state
    member = world.add_member(RoomRole.READER)

    with world.join(member) as socket:
        snapshot = socket.snapshot

    assert snapshot == {"type": "snapshot", "strokes": [], "role": "reader"}


def test_w3_joining_does_not_notify_members_already_connected(world) -> None:
    veteran = world.add_member(RoomRole.OWNER)
    newcomer = world.add_member(RoomRole.READER)

    with world.join(veteran) as veteran_socket, world.join(newcomer):
        assert_idle(veteran_socket)


# --- W4: strokes are persisted and broadcast ---------------------------------


@pytest.mark.parametrize("role", WRITER_ROLES)
def test_w4_stroke_is_stored_with_server_side_identity_and_committed(world, role) -> None:
    writer = world.add_member(role)

    with world.join(writer) as socket:
        broadcast = socket.request(stroke_message())

    append = world.only_append()
    stored = append["stroke"]
    assert append["room_id"] == world.room.id
    assert append["max_strokes"] == board_module().MAX_BOARD_STROKES
    assert set(stored) == {"id", "author_id", "color", "width", "points"}
    assert UUID(stored["id"])
    assert stored["author_id"] == str(writer.user.id)
    assert without_server_fields(stored) == stroke_payload()
    assert broadcast == {"type": "stroke", "stroke": stored}
    assert world.commit_count == 1


def test_w4_every_stroke_gets_its_own_id(world) -> None:
    owner = world.add_member(RoomRole.OWNER)

    with world.join(owner) as socket:
        socket.request(stroke_message())
        socket.request(stroke_message())

    first, second = [append["stroke"]["id"] for append in world.appends]
    assert first != second


def test_w4_stroke_reaches_every_member_of_the_room_including_the_sender(world) -> None:
    owner = world.add_member(RoomRole.OWNER)
    reader = world.add_member(RoomRole.READER)

    with world.join(owner) as owner_socket, world.join(reader) as reader_socket:
        echoed = owner_socket.request(stroke_message())
        received = reader_socket.receive()

    assert received == echoed
    assert received["type"] == "stroke"


def test_w4_stroke_does_not_reach_members_of_another_room(world) -> None:
    owner = world.add_member(RoomRole.OWNER)
    other_room = world.add_room()
    bystander = world.add_member(RoomRole.OWNER, room=other_room)

    with world.join(owner) as owner_socket, world.join(bystander) as bystander_socket:
        owner_socket.request(stroke_message())
        assert_idle(bystander_socket)


# --- W5: readers cannot write ------------------------------------------------


@pytest.mark.parametrize("build_message", write_messages)
def test_w5_reader_write_is_refused_and_nothing_persists(world, build_message) -> None:
    reader = world.add_member(RoomRole.READER)

    with world.join(reader) as socket:
        reply = socket.request(build_message())
        assert_idle(socket)

    assert_error(reply, READ_ONLY_ERROR)
    assert_nothing_persisted(world)


# --- W6: clearing the board --------------------------------------------------


def test_w6_owner_clears_the_board_and_everyone_is_told(world) -> None:
    owner = world.add_member(RoomRole.OWNER)
    editor = world.add_member(RoomRole.EDITOR)

    with world.join(owner) as owner_socket, world.join(editor) as editor_socket:
        reply = owner_socket.request(CLEAR_MESSAGE)
        notice = editor_socket.receive()

    assert reply == CLEAR_MESSAGE
    assert notice == CLEAR_MESSAGE
    assert world.cleared_room_ids == [world.room.id]
    assert world.commit_count == 1


def test_w6_editor_cannot_clear_the_board(world) -> None:
    editor = world.add_member(RoomRole.EDITOR)

    with world.join(editor) as socket:
        reply = socket.request(CLEAR_MESSAGE)
        assert_idle(socket)

    assert_error(reply, FORBIDDEN_ERROR)
    assert_nothing_persisted(world)


def test_w6_clear_is_one_update_that_empties_the_strokes() -> None:
    db = RecordingDb()
    room_id = uuid4()

    asyncio.run(repository.clear_board(db, room_id=room_id))

    compiled = compile_only_statement(db)
    assert "update study_rooms" in compiled.sql
    assert "board_state" in compiled.sql
    assert "strokes" in compiled.sql + str(list(compiled.params.values()))
    assert room_id in compiled.params.values()


# --- W7: invalid messages ----------------------------------------------------


@pytest.mark.parametrize("frame", malformed_frames)
def test_w7_malformed_frame_is_answered_with_invalid_message(world, frame) -> None:
    owner = world.add_member(RoomRole.OWNER)

    with world.join(owner) as socket:
        reply = socket.request_text(frame)
        assert_still_usable(socket)

    assert_error(reply, INVALID_MESSAGE_ERROR)
    assert len(world.appends) == 1  # only the follow-up stroke
    assert_nothing_cleared(world)


@pytest.mark.parametrize("overrides", invalid_stroke_overrides)
def test_w7_invalid_stroke_is_answered_with_invalid_message(world, overrides) -> None:
    owner = world.add_member(RoomRole.OWNER)

    with world.join(owner) as socket:
        reply = socket.request_text(json.dumps(stroke_message(**overrides)))
        assert_still_usable(socket)

    assert_error(reply, INVALID_MESSAGE_ERROR)
    assert len(world.appends) == 1  # only the follow-up stroke
    assert world.commit_count == 1


@pytest.mark.parametrize("overrides", invalid_stroke_overrides)
def test_w7_stroke_schema_rejects_invalid_strokes(overrides) -> None:
    with pytest.raises(ValidationError):
        schemas.BoardStrokeRequest(**stroke_payload(**overrides))


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"width": 1}, id="minimum_width"),
        pytest.param({"width": 20}, id="maximum_width"),
        pytest.param({"color": "#AABBCC"}, id="uppercase_color"),
        pytest.param({"points": [[0, 0], [1, 1]]}, id="coordinates_on_the_edges"),
        pytest.param({"points": [[0.5, 0.5]]}, id="single_point"),
        pytest.param({"points": [[0.5, 0.5]] * MAX_STROKE_POINTS}, id="maximum_points"),
    ],
)
def test_w7_stroke_schema_accepts_boundary_values(overrides) -> None:
    payload = stroke_payload(**overrides)

    request = schemas.BoardStrokeRequest(**payload)

    assert (request.color, request.width) == (payload["color"], payload["width"])
    assert len(request.points) == len(payload["points"])


# --- W8: board capacity ------------------------------------------------------


def test_w8_capacity_constants_match_the_contract() -> None:
    board = board_module()

    assert board.MAX_BOARD_STROKES == 2000
    assert board.MAX_STROKE_POINTS == MAX_STROKE_POINTS


def test_w8_full_board_refuses_the_stroke_and_does_not_broadcast(world) -> None:
    world.append_succeeds = False
    owner = world.add_member(RoomRole.OWNER)
    reader = world.add_member(RoomRole.READER)

    with world.join(owner) as owner_socket, world.join(reader) as reader_socket:
        reply = owner_socket.request(stroke_message())
        assert_idle(reader_socket)
        assert_idle(owner_socket)

    assert_error(reply, FULL_ERROR)


@pytest.mark.parametrize(("rowcount", "expected"), [(1, True), (0, False)])
def test_w8_append_reports_whether_the_board_had_room(rowcount, expected) -> None:
    db = RecordingDb(rowcount=rowcount)

    appended = asyncio.run(
        repository.append_board_stroke(db, room_id=uuid4(), stroke=stored_stroke(), max_strokes=5),
    )

    assert appended is expected


def test_w8_append_is_one_conditional_update_of_the_room() -> None:
    db = RecordingDb()
    room_id = uuid4()
    max_strokes = 7

    asyncio.run(
        repository.append_board_stroke(
            db,
            room_id=room_id,
            stroke=stored_stroke(),
            max_strokes=max_strokes,
        ),
    )

    compiled = compile_only_statement(db)
    assert "update study_rooms" in compiled.sql
    assert "board_state" in compiled.sql
    assert "||" in compiled.sql
    assert "jsonb_array_length" in compiled.sql
    assert room_id in compiled.params.values()
    assert max_strokes in compiled.params.values()


# --- W9: membership is re-read on every write --------------------------------


def test_w9_demoted_editor_is_refused_on_the_next_stroke(world) -> None:
    editor = world.add_member(RoomRole.EDITOR)

    with world.join(editor) as socket:
        world.set_role(world.room, editor.user, RoomRole.READER)
        reply = socket.request(stroke_message())
        assert_idle(socket)

    assert_error(reply, READ_ONLY_ERROR)
    assert_nothing_persisted(world)


def test_w9_promoted_reader_can_write_without_reconnecting(world) -> None:
    reader = world.add_member(RoomRole.READER)

    with world.join(reader) as socket:
        world.set_role(world.room, reader.user, RoomRole.EDITOR)
        reply = socket.request(stroke_message())

    assert reply["type"] == "stroke"
    assert len(world.appends) == 1


def test_w9_removed_member_is_disconnected_on_the_next_write(world) -> None:
    editor = world.add_member(RoomRole.EDITOR)

    with world.join(editor) as socket:
        world.set_role(world.room, editor.user, None)
        socket.send(stroke_message())
        code = socket.expect_close()

    assert code == FORBIDDEN_CLOSE_CODE
    assert_nothing_persisted(world)


@pytest.mark.parametrize("build_message", write_messages)
def test_w9_every_write_reads_the_membership_again(world, build_message) -> None:
    owner = world.add_member(RoomRole.OWNER)
    message = build_message()

    with world.join(owner) as socket:
        reads_after_join = world.membership_reads_of(owner.user)
        socket.request(message)
        reads_after_first_write = world.membership_reads_of(owner.user)
        socket.request(message)
        reads_after_second_write = world.membership_reads_of(owner.user)

    assert reads_after_join < reads_after_first_write < reads_after_second_write


# --- W10: connection lifecycle and short sessions ----------------------------


def test_w10_socket_is_registered_while_open_and_removed_on_disconnect(world) -> None:
    owner = world.add_member(RoomRole.OWNER)

    with world.join(owner):
        assert world.connection_count() == 1

    assert world.manager.active_connections == {}


def test_w10_only_the_disconnected_socket_is_removed(world) -> None:
    owner = world.add_member(RoomRole.OWNER)
    reader = world.add_member(RoomRole.READER)

    with world.join(owner):
        with world.join(reader):
            assert world.connection_count() == 2
        assert world.connection_count() == 1


def test_w10_each_operation_opens_and_closes_its_own_session(world) -> None:
    owner = world.add_member(RoomRole.OWNER)

    with world.join(owner) as socket:
        assert_idle(socket)
        sessions_after_connect = world.sessions_entered
        socket.request(stroke_message())
        assert_idle(socket)
        sessions_after_write = world.sessions_entered
        open_sessions_while_waiting = world.open_sessions

    assert sessions_after_connect >= 1
    assert sessions_after_write > sessions_after_connect
    assert open_sessions_while_waiting == 0
    assert world.max_open_sessions == 1


def test_w10_commits_happen_only_on_writes(world) -> None:
    owner = world.add_member(RoomRole.OWNER)

    with world.join(owner) as socket:
        assert_idle(socket)
        commits_after_connect = world.commit_count
        socket.request(stroke_message())
        commits_after_stroke = world.commit_count
        socket.request(CLEAR_MESSAGE)
        commits_after_clear = world.commit_count

    assert (commits_after_connect, commits_after_stroke, commits_after_clear) == (0, 1, 2)


# --- Payload builders --------------------------------------------------------


def stroke_payload(**overrides) -> dict:
    payload = {"color": "#1a2b3c", "width": 4, "points": [[0.1, 0.2], [0.3, 0.4]]}
    return {**payload, **overrides}


def stroke_message(**overrides) -> dict:
    return {"type": "stroke", "stroke": stroke_payload(**overrides)}


def stored_stroke() -> dict:
    return {"id": str(uuid4()), "author_id": str(uuid4()), **stroke_payload()}


def without_server_fields(stroke: dict) -> dict:
    return {key: value for key, value in stroke.items() if key not in {"id", "author_id"}}


def issue_ticket(user, room_id, *, lifetime: timedelta = timedelta(minutes=5)) -> str:
    return create_access_token(
        str(user.id),
        expires_delta=lifetime,
        extra_claims={"typ": "ws", "room_id": str(room_id)},
    )


def issue_access_token(user) -> str:
    return create_access_token(str(user.id), extra_claims={"org": str(user.organization_id)})


# --- Assertion helpers -------------------------------------------------------


def assert_ticket_claims(ticket: str, user, room_id) -> None:
    claims = decode_token(ticket)
    assert claims["sub"] == str(user.id)
    assert claims["typ"] == "ws"
    assert claims["room_id"] == str(room_id)


def assert_error(message: dict, error_code: str) -> None:
    assert (message["type"], message["error_code"]) == ("error", error_code)


def assert_idle(socket) -> None:
    """The next frame the server sends is the answer to this probe, nothing queued before."""
    assert_error(socket.request_text("not json"), INVALID_MESSAGE_ERROR)


def assert_still_usable(socket) -> None:
    assert socket.request(stroke_message())["type"] == "stroke"


def assert_nothing_cleared(world) -> None:
    assert world.cleared_room_ids == []


def assert_nothing_persisted(world) -> None:
    assert world.appends == []
    assert_nothing_cleared(world)
    assert world.commit_count == 0


def assert_no_board_activity(world) -> None:
    assert world.manager.active_connections == {}
    assert_nothing_persisted(world)


def request_ticket(user, room_id):
    return asyncio.run(
        service.create_board_ticket(FakeDb(), current_user=user, room_id=room_id),
    )


def post_ticket_over_http(monkeypatch, user, room_id):
    async def fake_database_session():
        yield FakeDb()

    monkeypatch.setitem(app.dependency_overrides, get_db, fake_database_session)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    return TestClient(app).post(f"/api/v1/rooms/{room_id}/board/ticket")


def board_module():
    return importlib.import_module("src.modules.rooms.board")


# --- SQL capture for the repository tests ------------------------------------


class RecordingDb:
    """Records executed statements and answers with a fixed rowcount."""

    def __init__(self, rowcount: int = 1) -> None:
        self.rowcount = rowcount
        self.executed = []

    async def execute(self, statement, parameters=None):
        self.executed.append((statement, parameters))
        return SimpleNamespace(rowcount=self.rowcount)


class CompiledStatement(NamedTuple):
    sql: str
    params: dict


def compile_only_statement(db: RecordingDb) -> CompiledStatement:
    assert len(db.executed) == 1
    statement, parameters = db.executed[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    return CompiledStatement(
        sql=str(compiled).lower(),
        params={**compiled.params, **(parameters or {})},
    )


# --- Fakes: repository, sessions and the running application -----------------


class FakeBoardRepository:
    """Replaces the repository functions the board use cases rely on."""

    def __init__(self, monkeypatch) -> None:
        self.rooms = {}
        self.memberships = {}
        self.membership_reads = []
        self.appends = []
        self.cleared_room_ids = []
        self.append_succeeds = True
        for name in (
            "get_room",
            "get_membership",
            "append_board_stroke",
            "clear_board",
        ):
            monkeypatch.setattr(repository, name, getattr(self, name), raising=False)

    def add_room(self, **overrides):
        room = room_factory(**{"board_state": None, **overrides})
        self.rooms[room.id] = room
        return room

    def set_role(self, room, user, role) -> None:
        """Gives the user that role in the room; None removes the membership."""
        key = (room.id, user.id)
        if role is None:
            self.memberships.pop(key, None)
        else:
            self.memberships[key] = membership_factory(room_id=room.id, user_id=user.id, role=role)

    def membership_reads_of(self, user) -> int:
        return self.membership_reads.count(user.id)

    def only_append(self) -> dict:
        assert len(self.appends) == 1
        return self.appends[0]

    async def get_room(self, db, *, room_id, organization_id):
        room = self.rooms.get(room_id)
        return room if room and room.organization_id == organization_id else None

    async def get_membership(self, db, *, room_id, user_id):
        self.membership_reads.append(user_id)
        return self.memberships.get((room_id, user_id))

    async def append_board_stroke(self, db, *, room_id, stroke, max_strokes):
        self.appends.append({"room_id": room_id, "stroke": stroke, "max_strokes": max_strokes})
        return self.append_succeeds

    async def clear_board(self, db, *, room_id) -> None:
        self.cleared_room_ids.append(room_id)


class Participant(NamedTuple):
    user: SimpleNamespace
    room: SimpleNamespace
    ticket: str


class FakeBoardSession:
    """Async-context-manager stand-in for an AsyncSession, counted by its world."""

    def __init__(self, world: "BoardWorld") -> None:
        self.world = world

    async def __aenter__(self) -> Self:
        self.world.session_opened()
        return self

    async def __aexit__(self, *exception_info) -> None:
        self.world.session_closed()

    async def commit(self) -> None:
        self.world.commit_count += 1


class BoardSocket:
    """A connected client that already consumed the snapshot sent on connect."""

    def __init__(self, session) -> None:
        self.session = session
        self.snapshot = session.receive_json()

    def send(self, message: dict) -> None:
        self.session.send_json(message)

    def receive(self) -> dict:
        return self.session.receive_json()

    def request(self, message: dict) -> dict:
        self.send(message)
        return self.receive()

    def request_text(self, text: str) -> dict:
        self.session.send_text(text)
        return self.receive()

    def expect_close(self) -> int:
        with pytest.raises(WebSocketDisconnect) as closed:
            self.receive()
        return closed.value.code


class BoardWorld(FakeBoardRepository):
    """The whole fake backend of one test: rooms, users, sessions and a TestClient."""

    def __init__(self, monkeypatch) -> None:
        super().__init__(monkeypatch)
        self._monkeypatch = monkeypatch
        self._exit_stack = ExitStack()
        self._client = None
        self.users = {}
        self.manager = RoomConnectionManager()
        self.commit_count = 0
        self.sessions_entered = 0
        self.open_sessions = 0
        self.max_open_sessions = 0
        self.room = self.add_room()
        monkeypatch.setattr(auth_repository, "get_user_by_id", self.get_user_by_id)

    async def get_user_by_id(self, db, *, user_id):
        return self.users.get(user_id)

    def add_member(self, role, *, room=None, **user_overrides) -> Participant:
        """Registers a user holding `role` in the room (None: user without membership)."""
        room = room or self.room
        user = user_factory(**{"organization_id": room.organization_id, **user_overrides})
        self.users[user.id] = user
        self.set_role(room, user, role)
        return Participant(user=user, room=room, ticket=issue_ticket(user, room.id))

    @contextmanager
    def join(self, participant: Participant):
        with self.connect(participant.ticket, participant.room.id) as session:
            yield BoardSocket(session)

    def close_code_after_connect(self, ticket, *, room_id=None) -> int:
        with (
            self.connect(ticket, room_id or self.room.id) as session,
            pytest.raises(WebSocketDisconnect) as closed,
        ):
            session.receive_json()
        return closed.value.code

    def connect(self, ticket, room_id):
        query = "" if ticket is None else f"?ticket={ticket}"
        return self.client.websocket_connect(f"/api/v1/rooms/{room_id}/ws{query}")

    @property
    def client(self) -> TestClient:
        if self._client is None:
            self._patch_board_module()
            self._client = self._exit_stack.enter_context(TestClient(app))
        return self._client

    def connection_count(self) -> int:
        return sum(len(sockets) for sockets in self.manager.active_connections.values())

    def new_session(self) -> FakeBoardSession:
        return FakeBoardSession(self)

    def session_opened(self) -> None:
        self.sessions_entered += 1
        self.open_sessions += 1
        self.max_open_sessions = max(self.max_open_sessions, self.open_sessions)

    def session_closed(self) -> None:
        self.open_sessions -= 1

    def close(self) -> None:
        self._exit_stack.close()

    def _patch_board_module(self) -> None:
        board = board_module()
        self._monkeypatch.setattr(board, "get_sessionmaker", lambda: self.new_session)
        self._monkeypatch.setattr(board, "manager", self.manager)


@pytest.fixture
def board_repository(monkeypatch) -> FakeBoardRepository:
    return FakeBoardRepository(monkeypatch)


@pytest.fixture
def world(monkeypatch):
    board_world = BoardWorld(monkeypatch)
    yield board_world
    board_world.close()
