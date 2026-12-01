import asyncio
import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import CheckConstraint

from src.core.exceptions import AppError
from src.main import app
from src.models import RoomRole, RoomVisibility, StudyRoom
from src.modules.rooms import repository, router, schemas, service

PROJECT_ROOT = Path(__file__).resolve().parents[1]
JOIN_ROLE_MIGRATION = PROJECT_ROOT / "migrations" / "versions" / "0005_add_room_join_role.py"


# --- Factories and fakes ---------------------------------------------------


def user_factory(**overrides):
    data = {"id": uuid4(), "organization_id": uuid4(), "is_active": True}
    data.update(overrides)
    return SimpleNamespace(**data)


def room_factory(**overrides):
    data = {
        "id": uuid4(),
        "organization_id": uuid4(),
        "owner_user_id": uuid4(),
        "name": "Algebra",
        "description": "Weekly review",
        "visibility": RoomVisibility.PUBLIC,
        "join_role": RoomRole.READER,
        "created_at": datetime.now(UTC),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def membership_factory(**overrides):
    data = {
        "id": uuid4(),
        "room_id": uuid4(),
        "user_id": uuid4(),
        "role": RoomRole.READER,
        "joined_at": datetime.now(UTC),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def member_detail_factory(*, role=RoomRole.READER, **membership_overrides):
    """Stands in for repository.MemberDetail (membership, name, email)."""
    membership = membership_factory(role=role, **membership_overrides)
    return SimpleNamespace(
        membership=membership,
        name=f"Member {membership.user_id.hex[:6]}",
        email=f"{membership.user_id.hex[:6]}@example.com",
    )


class FakeDb:
    def __init__(self) -> None:
        self.commit_count = 0

    async def commit(self) -> None:
        self.commit_count += 1


class FakeMemberRepository:
    """Replaces the repository functions used by the member use cases."""

    def __init__(self) -> None:
        self.room = None
        self.caller_membership = None
        self.target_detail = None
        self.member_details = []
        self.target_lookups = []
        self.updated_roles = []
        self.removed_memberships = []

    def install(self, monkeypatch) -> None:
        for name in (
            "get_room",
            "get_membership",
            "get_member_detail",
            "list_member_details",
            "update_member_role",
            "remove_member",
        ):
            monkeypatch.setattr(repository, name, getattr(self, name))

    async def get_room(self, db, *, room_id, organization_id):
        return self.room

    async def get_membership(self, db, *, room_id, user_id):
        return self.caller_membership

    async def get_member_detail(self, db, *, room_id, user_id):
        self.target_lookups.append({"room_id": room_id, "user_id": user_id})
        return self.target_detail

    async def list_member_details(self, db, *, room_id):
        return self.member_details

    async def update_member_role(self, db, *, membership, role):
        self.updated_roles.append({"membership": membership, "role": role})
        membership.role = role
        return membership

    async def remove_member(self, db, *, membership):
        self.removed_memberships.append(membership)


@pytest.fixture
def db() -> FakeDb:
    return FakeDb()


@pytest.fixture
def user():
    return user_factory()


@pytest.fixture
def fake_repository(monkeypatch) -> FakeMemberRepository:
    fake = FakeMemberRepository()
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
    fake_repository.caller_membership = membership_factory(
        room_id=fake_repository.room.id,
        user_id=user.id,
        role=role,
    )


def arrange_reader_caller(fake_repository, user) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.READER)


def arrange_editor_caller(fake_repository, user) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.EDITOR)


def arrange_owner_caller_without_target(fake_repository, user) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.OWNER)
    fake_repository.target_detail = None


def arrange_owner_caller_targeting_the_owner(fake_repository, user) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.OWNER)
    fake_repository.target_detail = member_detail_factory(role=RoomRole.OWNER)


def arrange_owner_caller_with_target(fake_repository, user, *, target_role) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.OWNER)
    fake_repository.target_detail = member_detail_factory(
        role=target_role,
        room_id=fake_repository.room.id,
    )


# --- Assertion helpers -----------------------------------------------------


def expected_member_response(detail, *, role=None) -> schemas.RoomMemberResponse:
    membership = detail.membership
    return schemas.RoomMemberResponse(
        user_id=membership.user_id,
        name=detail.name,
        email=detail.email,
        role=role or membership.role,
        joined_at=membership.joined_at,
    )


def assert_nothing_written(fake_repository, db) -> None:
    assert fake_repository.updated_roles == []
    assert fake_repository.removed_memberships == []
    assert db.commit_count == 0


def assert_app_error(error, *, status_code, error_code) -> None:
    assert error.value.status_code == status_code
    assert error.value.error_code == error_code


# --- M1: model and migration -----------------------------------------------


def test_m1_study_rooms_has_a_required_join_role_column() -> None:
    column = StudyRoom.__table__.c.join_role

    assert column.nullable is False


def test_m1_join_role_defaults_to_reader_in_the_database() -> None:
    default = StudyRoom.__table__.c.join_role.server_default

    assert default is not None
    assert str(getattr(default.arg, "text", default.arg)).strip("'") == "reader"


def test_m1_study_rooms_forbids_owner_as_join_role() -> None:
    check_names = {
        constraint.name
        for constraint in StudyRoom.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }

    assert "ck_study_rooms_join_role_not_owner" in check_names


def load_join_role_migration():
    spec = importlib.util.spec_from_file_location("migration_0005", JOIN_ROLE_MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_m1_migration_0005_follows_0004() -> None:
    assert JOIN_ROLE_MIGRATION.is_file()

    migration = load_join_role_migration()

    assert migration.revision == "0005_add_room_join_role"
    assert migration.down_revision == "0004_add_study_practice_scope"


# --- R1.3: list members ----------------------------------------------------


@pytest.mark.parametrize(
    "caller_role",
    [RoomRole.OWNER, RoomRole.EDITOR, RoomRole.READER],
)
def test_r1_3_any_member_lists_members_in_repository_order(
    caller_role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_caller_with_role(fake_repository, user, caller_role)
    fake_repository.member_details = [
        member_detail_factory(role=RoomRole.READER),
        member_detail_factory(role=RoomRole.OWNER),
        member_detail_factory(role=RoomRole.EDITOR),
    ]

    response = asyncio.run(
        service.list_members(
            db,
            current_user=user,
            room_id=fake_repository.room.id,
        ),
    )

    assert isinstance(response, schemas.RoomMemberListResponse)
    assert response.items == [
        expected_member_response(detail) for detail in fake_repository.member_details
    ]
    assert response.total == 3
    assert_nothing_written(fake_repository, db)


def test_r1_3_listing_a_room_without_members_is_empty(db, user, fake_repository) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.OWNER)

    response = asyncio.run(
        service.list_members(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert response.items == []
    assert response.total == 0


@pytest.mark.parametrize(
    "arrange_hidden_room",
    [arrange_missing_room, arrange_private_room_without_membership],
    ids=["missing_or_other_organization", "private_non_member"],
)
def test_r1_3_hidden_room_reports_room_not_found(
    arrange_hidden_room,
    db,
    user,
    fake_repository,
) -> None:
    arrange_hidden_room(fake_repository, user)

    with pytest.raises(AppError) as error:
        asyncio.run(service.list_members(db, current_user=user, room_id=uuid4()))

    assert_app_error(error, status_code=404, error_code="room_not_found")


def test_r1_3_public_room_non_member_cannot_list_members(db, user, fake_repository) -> None:
    arrange_public_room_without_membership(fake_repository, user)
    fake_repository.member_details = [member_detail_factory()]

    with pytest.raises(AppError) as error:
        asyncio.run(
            service.list_members(db, current_user=user, room_id=fake_repository.room.id),
        )

    assert_app_error(error, status_code=403, error_code="not_room_member")


# --- R1.4 and R1.5: owner-only member management ---------------------------


member_management_errors = pytest.mark.parametrize(
    ("arrange_scenario", "status_code", "error_code"),
    [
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
        pytest.param(
            arrange_owner_caller_without_target,
            404,
            "member_not_found",
            id="target_is_not_a_member",
        ),
        pytest.param(
            arrange_owner_caller_targeting_the_owner,
            409,
            "owner_role_locked",
            id="target_is_the_owner",
        ),
    ],
)

member_management_operations = pytest.mark.parametrize(
    "operation_name",
    ["update_member_role", "remove_member"],
)


def run_member_management(operation_name, db, user, *, room_id, target_user_id):
    keywords = {"current_user": user, "room_id": room_id, "user_id": target_user_id}
    if operation_name == "update_member_role":
        keywords["request"] = schemas.RoomMemberUpdateRequest(role=RoomRole.EDITOR)
    return asyncio.run(getattr(service, operation_name)(db, **keywords))


@member_management_operations
@member_management_errors
def test_r1_4_r1_5_rejected_management_writes_nothing(
    operation_name,
    arrange_scenario,
    status_code,
    error_code,
    db,
    user,
    fake_repository,
) -> None:
    arrange_scenario(fake_repository, user)

    with pytest.raises(AppError) as error:
        run_member_management(
            operation_name,
            db,
            user,
            room_id=uuid4(),
            target_user_id=uuid4(),
        )

    assert_app_error(error, status_code=status_code, error_code=error_code)
    assert_nothing_written(fake_repository, db)


@member_management_operations
def test_r1_4_r1_5_target_is_looked_up_in_the_requested_room(
    operation_name,
    db,
    user,
    fake_repository,
) -> None:
    arrange_owner_caller_with_target(fake_repository, user, target_role=RoomRole.READER)
    target_user_id = fake_repository.target_detail.membership.user_id

    run_member_management(
        operation_name,
        db,
        user,
        room_id=fake_repository.room.id,
        target_user_id=target_user_id,
    )

    assert fake_repository.target_lookups == [
        {"room_id": fake_repository.room.id, "user_id": target_user_id},
    ]


# --- R1.4: update a member role --------------------------------------------


def test_r1_4_update_request_accepts_editor_and_reader() -> None:
    roles = [
        schemas.RoomMemberUpdateRequest(role=role).role
        for role in (RoomRole.EDITOR, RoomRole.READER)
    ]

    assert roles == [RoomRole.EDITOR, RoomRole.READER]


@pytest.mark.parametrize(
    "payload",
    [{"role": "owner"}, {"role": None}, {}, {"role": "editor", "name": "Ana"}],
    ids=["owner", "null", "missing", "extra_field"],
)
def test_r1_4_update_request_rejects_invalid_payloads(payload) -> None:
    with pytest.raises(ValidationError):
        schemas.RoomMemberUpdateRequest(**payload)


@pytest.mark.parametrize(
    ("current_role", "new_role"),
    [(RoomRole.READER, RoomRole.EDITOR), (RoomRole.EDITOR, RoomRole.READER)],
    ids=["promote_to_editor", "demote_to_reader"],
)
def test_r1_4_owner_changes_a_member_role_and_commits_once(
    current_role,
    new_role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_owner_caller_with_target(fake_repository, user, target_role=current_role)
    target = fake_repository.target_detail

    response = asyncio.run(
        service.update_member_role(
            db,
            current_user=user,
            room_id=fake_repository.room.id,
            user_id=target.membership.user_id,
            request=schemas.RoomMemberUpdateRequest(role=new_role),
        ),
    )

    assert fake_repository.updated_roles == [
        {"membership": target.membership, "role": new_role},
    ]
    assert db.commit_count == 1
    assert response == expected_member_response(target, role=new_role)


@pytest.mark.parametrize("role", [RoomRole.EDITOR, RoomRole.READER])
def test_r1_4_same_role_is_returned_without_writing(
    role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_owner_caller_with_target(fake_repository, user, target_role=role)
    target = fake_repository.target_detail

    response = asyncio.run(
        service.update_member_role(
            db,
            current_user=user,
            room_id=fake_repository.room.id,
            user_id=target.membership.user_id,
            request=schemas.RoomMemberUpdateRequest(role=role),
        ),
    )

    assert response == expected_member_response(target)
    assert_nothing_written(fake_repository, db)


# --- R1.5: remove a member -------------------------------------------------


@pytest.mark.parametrize("target_role", [RoomRole.EDITOR, RoomRole.READER])
def test_r1_5_owner_removes_a_member_and_commits_once(
    target_role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_owner_caller_with_target(fake_repository, user, target_role=target_role)
    target = fake_repository.target_detail

    result = asyncio.run(
        service.remove_member(
            db,
            current_user=user,
            room_id=fake_repository.room.id,
            user_id=target.membership.user_id,
        ),
    )

    assert result is None
    assert fake_repository.removed_memberships == [target.membership]
    assert db.commit_count == 1


# --- R1.6: leave a room ----------------------------------------------------


@pytest.mark.parametrize(
    "arrange_hidden_room",
    [arrange_missing_room, arrange_private_room_without_membership],
    ids=["missing_or_other_organization", "private_non_member"],
)
def test_r1_6_leaving_a_hidden_room_reports_room_not_found(
    arrange_hidden_room,
    db,
    user,
    fake_repository,
) -> None:
    arrange_hidden_room(fake_repository, user)

    with pytest.raises(AppError) as error:
        asyncio.run(service.leave_room(db, current_user=user, room_id=uuid4()))

    assert_app_error(error, status_code=404, error_code="room_not_found")
    assert_nothing_written(fake_repository, db)


def test_r1_6_public_room_non_member_has_nothing_to_leave(db, user, fake_repository) -> None:
    arrange_public_room_without_membership(fake_repository, user)

    with pytest.raises(AppError) as error:
        asyncio.run(
            service.leave_room(db, current_user=user, room_id=fake_repository.room.id),
        )

    assert_app_error(error, status_code=404, error_code="member_not_found")
    assert_nothing_written(fake_repository, db)


def test_r1_6_owner_cannot_leave_the_room(db, user, fake_repository) -> None:
    arrange_caller_with_role(fake_repository, user, RoomRole.OWNER)

    with pytest.raises(AppError) as error:
        asyncio.run(
            service.leave_room(db, current_user=user, room_id=fake_repository.room.id),
        )

    assert_app_error(error, status_code=409, error_code="owner_cannot_leave")
    assert_nothing_written(fake_repository, db)


@pytest.mark.parametrize("role", [RoomRole.EDITOR, RoomRole.READER])
def test_r1_6_member_leaves_the_room_and_commits_once(
    role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_caller_with_role(fake_repository, user, role)

    result = asyncio.run(
        service.leave_room(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert result is None
    assert fake_repository.removed_memberships == [fake_repository.caller_membership]
    assert db.commit_count == 1


# --- Router: member endpoints ----------------------------------------------


class EndpointRun(NamedTuple):
    db: FakeDb
    user: SimpleNamespace
    arguments: dict
    service_calls: list
    service_result: object
    returned: object


def run_member_endpoint(monkeypatch, endpoint_name, extra_argument_names) -> EndpointRun:
    service_calls = []
    service_result = object()

    async def service_spy(db, **keyword_arguments):
        service_calls.append((db, keyword_arguments))
        return service_result

    monkeypatch.setattr(service, endpoint_name, service_spy, raising=False)
    db = FakeDb()
    user = user_factory()
    available_arguments = {
        "room_id": uuid4(),
        "user_id": uuid4(),
        "request": schemas.RoomMemberUpdateRequest(role=RoomRole.EDITOR)
        if "request" in extra_argument_names
        else None,
    }
    arguments = {
        name: available_arguments[name] for name in ("room_id", *extra_argument_names)
    }

    endpoint = getattr(router, endpoint_name)
    returned = asyncio.run(endpoint(db=db, current_user=user, **arguments))

    return EndpointRun(db, user, arguments, service_calls, service_result, returned)


@pytest.mark.parametrize(
    ("endpoint_name", "extra_argument_names"),
    [
        ("list_members", ()),
        ("update_member_role", ("user_id", "request")),
        ("leave_room", ()),
        ("remove_member", ("user_id",)),
    ],
)
def test_r1_router_member_endpoints_delegate_and_return_service_result(
    monkeypatch,
    endpoint_name,
    extra_argument_names,
) -> None:
    run = run_member_endpoint(monkeypatch, endpoint_name, extra_argument_names)

    expected_keywords = {"current_user": run.user, **run.arguments}
    assert run.service_calls == [(run.db, expected_keywords)]
    assert run.returned is run.service_result


def registered_routes_by_endpoint_name() -> dict:
    return {
        route.endpoint.__name__: route
        for route in router.router.routes
        if hasattr(route, "endpoint")
    }


@pytest.mark.parametrize(
    ("endpoint_name", "method", "path_suffix"),
    [
        ("list_members", "GET", "/{room_id}/members"),
        ("update_member_role", "PATCH", "/{room_id}/members/{user_id}"),
        ("leave_room", "DELETE", "/{room_id}/members/me"),
        ("remove_member", "DELETE", "/{room_id}/members/{user_id}"),
    ],
)
def test_r1_router_exposes_member_endpoints(endpoint_name, method, path_suffix) -> None:
    route = registered_routes_by_endpoint_name()[endpoint_name]

    assert route.methods == {method}
    assert route.path.endswith(path_suffix)


@pytest.mark.parametrize("endpoint_name", ["leave_room", "remove_member"])
def test_r1_router_member_removals_respond_no_content(endpoint_name) -> None:
    route = registered_routes_by_endpoint_name()[endpoint_name]

    assert route.status_code == 204


@pytest.mark.parametrize(
    ("endpoint_name", "response_model_name"),
    [
        ("list_members", "RoomMemberListResponse"),
        ("update_member_role", "RoomMemberResponse"),
    ],
)
def test_r1_router_member_reads_declare_their_response_model(
    endpoint_name,
    response_model_name,
) -> None:
    route = registered_routes_by_endpoint_name()[endpoint_name]

    assert route.status_code in (None, 200)
    assert route.response_model is getattr(schemas, response_model_name)


def test_r1_router_registers_members_me_before_members_user_id() -> None:
    endpoint_names = [
        route.endpoint.__name__
        for route in router.router.routes
        if hasattr(route, "endpoint")
    ]

    assert endpoint_names.index("leave_room") < endpoint_names.index("remove_member")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/v1/rooms/{room_id}/members"),
        ("patch", "/api/v1/rooms/{room_id}/members/{user_id}"),
        ("delete", "/api/v1/rooms/{room_id}/members/me"),
        ("delete", "/api/v1/rooms/{room_id}/members/{user_id}"),
    ],
)
def test_r1_member_routes_are_mounted_under_rooms(method, path) -> None:
    # FastAPI 0.165 keeps included routers lazy, so the OpenAPI schema is the
    # stable view of the mounted paths.
    mounted_paths = app.openapi()["paths"]

    assert method in mounted_paths.get(path, {})
