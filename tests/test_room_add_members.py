import asyncio
from types import SimpleNamespace
from typing import NamedTuple
from uuid import uuid4

import pytest
from pydantic import ValidationError
from rooms_support import (
    FakeDb,
    assert_app_error,
    member_detail_factory,
    membership_factory,
    room_factory,
    user_factory,
)
from sqlalchemy.dialects import postgresql

from src.core.exceptions import AppError
from src.main import app
from src.models import RoomRole, RoomVisibility
from src.modules.rooms import repository, router, schemas, service

KNOWN_USER_ID = uuid4()


# --- Factories and fakes ---------------------------------------------------


def candidate_factory(**overrides):
    """Stands in for repository.Candidate (user_id, name, email)."""
    user_id = overrides.pop("user_id", uuid4())
    data = {
        "user_id": user_id,
        "name": f"Candidate {user_id.hex[:6]}",
        "email": f"{user_id.hex[:6]}@example.com",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


class FakeAddMemberRepository:
    """Replaces the repository functions used by the add-people use cases."""

    def __init__(self) -> None:
        self.room = None
        self.memberships = {}
        self.organization_user_ids = set()
        self.member_count = 1
        self.candidates = []
        self.target_detail = None
        self.target_user_id = KNOWN_USER_ID
        self.candidate_lookups = []
        self.organization_user_lookups = []
        self.added_members = []
        self.member_detail_reads = []

    def install(self, monkeypatch) -> None:
        for name in (
            "get_room",
            "get_membership",
            "count_members",
            "add_member",
            "get_member_detail",
        ):
            monkeypatch.setattr(repository, name, getattr(self, name))
        # These two do not exist before R2, so RED needs raising=False.
        for name in ("list_candidates", "get_organization_user"):
            monkeypatch.setattr(repository, name, getattr(self, name), raising=False)

    async def get_room(self, db, *, room_id, organization_id):
        return self.room

    async def get_membership(self, db, *, room_id, user_id):
        return self.memberships.get(user_id)

    async def count_members(self, db, *, room_id):
        return self.member_count

    async def list_candidates(self, db, *, room_id, organization_id):
        self.candidate_lookups.append({"room_id": room_id, "organization_id": organization_id})
        return self.candidates

    async def get_organization_user(self, db, *, user_id, organization_id):
        self.organization_user_lookups.append(
            {"user_id": user_id, "organization_id": organization_id},
        )
        if user_id in self.organization_user_ids:
            return user_factory(id=user_id, organization_id=organization_id)
        return None

    async def add_member(self, db, *, room_id, user_id, role):
        self.added_members.append({"room_id": room_id, "user_id": user_id, "role": role})
        return membership_factory(room_id=room_id, user_id=user_id, role=role, joined_at=None)

    async def get_member_detail(self, db, *, room_id, user_id):
        self.member_detail_reads.append(
            {"room_id": room_id, "user_id": user_id, "commits_before_read": db.commit_count},
        )
        return self.target_detail


@pytest.fixture
def db() -> FakeDb:
    return FakeDb()


@pytest.fixture
def user():
    return user_factory()


@pytest.fixture
def fake_repository(monkeypatch) -> FakeAddMemberRepository:
    fake = FakeAddMemberRepository()
    fake.install(monkeypatch)
    return fake


# --- Arrangements ----------------------------------------------------------


def arrange_missing_room(fake_repository, user) -> None:
    fake_repository.room = None


def arrange_private_room_without_membership(fake_repository, user) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PRIVATE)


def arrange_public_room_without_membership(fake_repository, user) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PUBLIC)


def arrange_caller_with_role(fake_repository, user, role) -> None:
    owner_user_id = user.id if role == RoomRole.OWNER else uuid4()
    fake_repository.room = room_factory(owner_user_id=owner_user_id)
    fake_repository.memberships[user.id] = membership_factory(
        room_id=fake_repository.room.id,
        user_id=user.id,
        role=role,
    )


def arrange_reader_caller(fake_repository, user) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.READER)


def arrange_editor_caller(fake_repository, user) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.EDITOR)


def arrange_owner_caller(fake_repository, user) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.OWNER)


def register_target_in_caller_organization(fake_repository) -> None:
    fake_repository.organization_user_ids.add(fake_repository.target_user_id)


def register_target_as_room_member(fake_repository) -> None:
    fake_repository.memberships[fake_repository.target_user_id] = membership_factory(
        room_id=fake_repository.room.id,
        user_id=fake_repository.target_user_id,
    )


def arrange_owner_caller_with_unknown_target(fake_repository, user) -> None:
    arrange_owner_caller(fake_repository, user)


def arrange_owner_caller_with_existing_member(fake_repository, user) -> None:
    arrange_owner_caller(fake_repository, user)
    register_target_in_caller_organization(fake_repository)
    register_target_as_room_member(fake_repository)


def arrange_owner_caller_with_full_room(fake_repository, user) -> None:
    arrange_owner_caller(fake_repository, user)
    register_target_in_caller_organization(fake_repository)
    fake_repository.member_count = service.MAX_ROOM_MEMBERS


def arrange_owner_caller_with_existing_member_in_full_room(fake_repository, user) -> None:
    arrange_owner_caller_with_existing_member(fake_repository, user)
    fake_repository.member_count = service.MAX_ROOM_MEMBERS


def arrange_reader_caller_with_unknown_target(fake_repository, user) -> None:
    arrange_reader_caller(fake_repository, user)


def arrange_unknown_target_who_is_already_a_member(fake_repository, user) -> None:
    arrange_owner_caller(fake_repository, user)
    register_target_as_room_member(fake_repository)


def arrange_owner_caller_adding_with_room_for_one_more(
    fake_repository,
    user,
    *,
    target_role,
    member_count,
) -> None:
    arrange_owner_caller(fake_repository, user)
    register_target_in_caller_organization(fake_repository)
    fake_repository.member_count = member_count
    fake_repository.target_detail = member_detail_factory(
        role=target_role,
        room_id=fake_repository.room.id,
        user_id=fake_repository.target_user_id,
    )


# Failures shared by every owner-only use case of this feature (R2.1 and R2.2).
owner_access_errors = [
    pytest.param(arrange_missing_room, 404, "room_not_found", id="missing_room"),
    pytest.param(
        arrange_private_room_without_membership,
        404,
        "room_not_found",
        id="private_room_non_member",
    ),
    pytest.param(
        arrange_public_room_without_membership,
        403,
        "room_forbidden",
        id="public_room_non_member",
    ),
    pytest.param(arrange_reader_caller, 403, "room_forbidden", id="reader_caller"),
    pytest.param(arrange_editor_caller, 403, "room_forbidden", id="editor_caller"),
]

# Failures that only exist when adding a person, ordered like the service checks them.
add_member_errors = [
    pytest.param(
        arrange_reader_caller_with_unknown_target,
        403,
        "room_forbidden",
        id="owner_check_precedes_user_lookup",
    ),
    pytest.param(
        arrange_owner_caller_with_unknown_target,
        404,
        "user_not_found",
        id="unknown_inactive_or_other_organization_user",
    ),
    pytest.param(
        arrange_unknown_target_who_is_already_a_member,
        404,
        "user_not_found",
        id="user_lookup_precedes_membership_check",
    ),
    pytest.param(
        arrange_owner_caller_with_existing_member,
        409,
        "already_room_member",
        id="target_is_already_a_member",
    ),
    pytest.param(
        arrange_owner_caller_with_full_room,
        409,
        "room_full",
        id="room_is_full",
    ),
    pytest.param(
        arrange_owner_caller_with_existing_member_in_full_room,
        409,
        "already_room_member",
        id="membership_check_precedes_capacity_check",
    ),
]


# --- Assertion helpers -----------------------------------------------------


def expected_member_response(detail) -> schemas.RoomMemberResponse:
    membership = detail.membership
    return schemas.RoomMemberResponse(
        user_id=membership.user_id,
        name=detail.name,
        email=detail.email,
        role=membership.role,
        joined_at=membership.joined_at,
    )


def expected_candidate_response(candidate):
    return schemas.RoomCandidateResponse(
        user_id=candidate.user_id,
        name=candidate.name,
        email=candidate.email,
    )


def assert_nothing_written(fake_repository, db) -> None:
    assert fake_repository.added_members == []
    assert db.commit_count == 0


# --- R2 schemas ------------------------------------------------------------


@pytest.mark.parametrize("role", [RoomRole.EDITOR, RoomRole.READER])
def test_r2_2_add_request_accepts_editor_and_reader(role) -> None:
    request = schemas.RoomMemberAddRequest(user_id=KNOWN_USER_ID, role=role)

    assert request.user_id == KNOWN_USER_ID
    assert request.role == role


@pytest.mark.parametrize(
    "payload",
    [
        {"user_id": KNOWN_USER_ID, "role": "owner"},
        {"user_id": KNOWN_USER_ID, "role": None},
        {"user_id": KNOWN_USER_ID},
        {"role": "editor"},
        {"user_id": None, "role": "editor"},
        {"user_id": "not-a-uuid", "role": "editor"},
        {"user_id": KNOWN_USER_ID, "role": "editor", "name": "Ana"},
    ],
    ids=["owner", "null_role", "missing_role", "missing_user", "null_user", "bad_user", "extra"],
)
def test_r2_2_add_request_rejects_invalid_payloads(payload) -> None:
    with pytest.raises(ValidationError):
        schemas.RoomMemberAddRequest(**payload)


def test_r2_1_candidate_responses_expose_identity_fields_and_total() -> None:
    assert set(schemas.RoomCandidateResponse.model_fields) == {"user_id", "name", "email"}
    assert set(schemas.RoomCandidateListResponse.model_fields) == {"items", "total"}


# --- R2.1: list candidates -------------------------------------------------


def test_r2_1_owner_lists_candidates_in_repository_order(db, user, fake_repository) -> None:
    arrange_owner_caller(fake_repository, user)
    fake_repository.candidates = [candidate_factory(), candidate_factory(), candidate_factory()]

    response = asyncio.run(
        service.list_candidates(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert isinstance(response, schemas.RoomCandidateListResponse)
    assert response.items == [
        expected_candidate_response(candidate) for candidate in fake_repository.candidates
    ]
    assert response.total == 3
    assert_nothing_written(fake_repository, db)


def test_r2_1_owner_without_candidates_gets_an_empty_list(db, user, fake_repository) -> None:
    arrange_owner_caller(fake_repository, user)

    response = asyncio.run(
        service.list_candidates(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert response.items == []
    assert response.total == 0


def test_r2_1_candidates_are_looked_up_in_the_callers_organization(
    db,
    user,
    fake_repository,
) -> None:
    arrange_owner_caller(fake_repository, user)

    asyncio.run(
        service.list_candidates(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert fake_repository.candidate_lookups == [
        {"room_id": fake_repository.room.id, "organization_id": user.organization_id},
    ]


@pytest.mark.parametrize(("arrange_scenario", "status_code", "error_code"), owner_access_errors)
def test_r2_1_rejected_listing_reveals_no_candidates(
    arrange_scenario,
    status_code,
    error_code,
    db,
    user,
    fake_repository,
) -> None:
    arrange_scenario(fake_repository, user)
    fake_repository.candidates = [candidate_factory()]

    with pytest.raises(AppError) as error:
        asyncio.run(service.list_candidates(db, current_user=user, room_id=uuid4()))

    assert_app_error(error, status_code=status_code, error_code=error_code)
    assert fake_repository.candidate_lookups == []
    assert_nothing_written(fake_repository, db)


# --- R2.2: add a person to a room ------------------------------------------


def run_add_member(db, user, fake_repository, *, role=RoomRole.EDITOR, room_id=None):
    request = schemas.RoomMemberAddRequest(user_id=fake_repository.target_user_id, role=role)
    return asyncio.run(
        service.add_member(
            db,
            current_user=user,
            room_id=room_id or fake_repository.room.id,
            request=request,
        ),
    )


@pytest.mark.parametrize(
    ("arrange_scenario", "status_code", "error_code"),
    [*owner_access_errors, *add_member_errors],
)
def test_r2_2_rejected_add_writes_nothing(
    arrange_scenario,
    status_code,
    error_code,
    db,
    user,
    fake_repository,
) -> None:
    arrange_scenario(fake_repository, user)

    with pytest.raises(AppError) as error:
        run_add_member(db, user, fake_repository, room_id=uuid4())

    assert_app_error(error, status_code=status_code, error_code=error_code)
    assert_nothing_written(fake_repository, db)


@pytest.mark.parametrize("target_role", [RoomRole.EDITOR, RoomRole.READER])
def test_r2_2_owner_adds_a_person_and_commits_once(
    target_role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_owner_caller_adding_with_room_for_one_more(
        fake_repository,
        user,
        target_role=target_role,
        member_count=1,
    )

    response = run_add_member(db, user, fake_repository, role=target_role)

    assert fake_repository.added_members == [
        {
            "room_id": fake_repository.room.id,
            "user_id": fake_repository.target_user_id,
            "role": target_role,
        },
    ]
    assert db.commit_count == 1
    assert response == expected_member_response(fake_repository.target_detail)


def test_r2_2_response_is_read_after_the_commit(db, user, fake_repository) -> None:
    arrange_owner_caller_adding_with_room_for_one_more(
        fake_repository,
        user,
        target_role=RoomRole.EDITOR,
        member_count=1,
    )

    run_add_member(db, user, fake_repository)

    assert fake_repository.member_detail_reads == [
        {
            "room_id": fake_repository.room.id,
            "user_id": fake_repository.target_user_id,
            "commits_before_read": 1,
        },
    ]


def test_r2_2_target_is_looked_up_in_the_callers_organization(
    db,
    user,
    fake_repository,
) -> None:
    arrange_owner_caller_adding_with_room_for_one_more(
        fake_repository,
        user,
        target_role=RoomRole.EDITOR,
        member_count=1,
    )

    run_add_member(db, user, fake_repository)

    assert fake_repository.organization_user_lookups == [
        {
            "user_id": fake_repository.target_user_id,
            "organization_id": user.organization_id,
        },
    ]


def test_r2_2_last_free_seat_can_still_be_taken(db, user, fake_repository) -> None:
    arrange_owner_caller_adding_with_room_for_one_more(
        fake_repository,
        user,
        target_role=RoomRole.READER,
        member_count=service.MAX_ROOM_MEMBERS - 1,
    )

    run_add_member(db, user, fake_repository, role=RoomRole.READER)

    assert len(fake_repository.added_members) == 1
    assert db.commit_count == 1


# --- R2.3: the added person sees a private room ----------------------------


class EmptyResult:
    def all(self) -> list:
        return []


class StatementCapturingDb:
    def __init__(self) -> None:
        self.statements = []

    async def execute(self, statement) -> EmptyResult:
        self.statements.append(statement)
        return EmptyResult()


def compile_room_listing_for(user_id):
    capturing_db = StatementCapturingDb()
    asyncio.run(
        repository.list_visible_rooms(
            capturing_db,
            organization_id=uuid4(),
            user_id=user_id,
        ),
    )
    return capturing_db.statements[0].compile(dialect=postgresql.dialect())


def test_r2_3_listing_includes_private_rooms_where_the_user_has_a_membership() -> None:
    user_id = uuid4()

    compiled = compile_room_listing_for(user_id)

    sql = str(compiled)
    assert "study_rooms.visibility" in sql
    assert " OR " in sql
    assert ".id IS NOT NULL" in sql


def test_r2_3_membership_match_is_scoped_to_the_listing_user() -> None:
    user_id = uuid4()

    compiled = compile_room_listing_for(user_id)

    assert user_id in compiled.params.values()


# --- Router: add-people endpoints ------------------------------------------


class EndpointRun(NamedTuple):
    db: FakeDb
    user: SimpleNamespace
    arguments: dict
    service_calls: list
    service_result: object
    returned: object


endpoint_argument_factories = {
    "room_id": uuid4,
    "request": lambda: schemas.RoomMemberAddRequest(user_id=uuid4(), role=RoomRole.EDITOR),
}


def run_endpoint(monkeypatch, endpoint_name, argument_names) -> EndpointRun:
    service_calls = []
    service_result = object()

    async def service_spy(db, **keyword_arguments):
        service_calls.append((db, keyword_arguments))
        return service_result

    monkeypatch.setattr(service, endpoint_name, service_spy, raising=False)
    db = FakeDb()
    user = user_factory()
    arguments = {name: endpoint_argument_factories[name]() for name in argument_names}

    endpoint = getattr(router, endpoint_name)
    returned = asyncio.run(endpoint(db=db, current_user=user, **arguments))

    return EndpointRun(db, user, arguments, service_calls, service_result, returned)


def registered_routes_by_endpoint_name() -> dict:
    return {
        route.endpoint.__name__: route
        for route in router.router.routes
        if hasattr(route, "endpoint")
    }


@pytest.mark.parametrize(
    ("endpoint_name", "argument_names"),
    [
        ("list_candidates", ("room_id",)),
        ("add_member", ("room_id", "request")),
    ],
)
def test_r2_router_endpoints_delegate_and_return_service_result(
    monkeypatch,
    endpoint_name,
    argument_names,
) -> None:
    run = run_endpoint(monkeypatch, endpoint_name, argument_names)

    expected_keywords = {"current_user": run.user, **run.arguments}
    assert run.service_calls == [(run.db, expected_keywords)]
    assert run.returned is run.service_result


@pytest.mark.parametrize(
    ("endpoint_name", "method", "path_suffix"),
    [
        ("list_candidates", "GET", "/{room_id}/candidates"),
        ("add_member", "POST", "/{room_id}/members"),
    ],
)
def test_r2_router_exposes_add_people_endpoints(endpoint_name, method, path_suffix) -> None:
    route = registered_routes_by_endpoint_name()[endpoint_name]

    assert route.methods == {method}
    assert route.path.endswith(path_suffix)


@pytest.mark.parametrize(
    ("endpoint_name", "response_model_name", "accepted_status_codes"),
    [
        ("list_candidates", "RoomCandidateListResponse", (None, 200)),
        ("add_member", "RoomMemberResponse", (201,)),
    ],
)
def test_r2_router_declares_response_model_and_status_code(
    endpoint_name,
    response_model_name,
    accepted_status_codes,
) -> None:
    route = registered_routes_by_endpoint_name()[endpoint_name]

    assert route.response_model is getattr(schemas, response_model_name)
    assert route.status_code in accepted_status_codes


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/v1/rooms/{room_id}/candidates"),
        ("post", "/api/v1/rooms/{room_id}/members"),
    ],
)
def test_r2_add_people_routes_are_mounted_under_rooms(method, path) -> None:
    # FastAPI keeps included routers lazy, so the OpenAPI schema is the
    # stable view of the mounted paths.
    mounted_paths = app.openapi()["paths"]

    assert method in mounted_paths.get(path, {})
