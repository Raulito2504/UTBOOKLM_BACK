import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import NamedTuple
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.core.exceptions import AppError
from src.models import RoomRole, RoomVisibility
from src.modules.rooms import repository, router, schemas, service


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
    data = {"id": uuid4(), "room_id": uuid4(), "user_id": uuid4(), "role": RoomRole.READER}
    data.update(overrides)
    return SimpleNamespace(**data)


def summary_factory(room, *, member_count, role):
    return SimpleNamespace(room=room, member_count=member_count, role=role)


class FakeDb:
    def __init__(self) -> None:
        self.commit_count = 0

    async def commit(self) -> None:
        self.commit_count += 1


class FakeRoomRepository:
    """Replaces the repository functions and records every write."""

    def __init__(self) -> None:
        self.summaries = []
        self.room = None
        self.membership = None
        self.member_count = 0
        self.list_calls = []
        self.lookup_calls = []
        self.created_rooms = []
        self.added_members = []
        self.deleted_rooms = []
        self.updated_rooms = []

    def install(self, monkeypatch) -> None:
        for name in (
            "list_visible_rooms",
            "get_room",
            "get_membership",
            "count_members",
            "create_room",
            "add_member",
            "update_room",
            "delete_room",
        ):
            monkeypatch.setattr(repository, name, getattr(self, name))

    async def list_visible_rooms(self, db, *, organization_id, user_id):
        self.list_calls.append({"organization_id": organization_id, "user_id": user_id})
        return self.summaries

    async def get_room(self, db, *, room_id, organization_id):
        self.lookup_calls.append({"room_id": room_id, "organization_id": organization_id})
        return self.room

    async def get_membership(self, db, *, room_id, user_id):
        return self.membership

    async def count_members(self, db, *, room_id):
        return self.member_count

    async def create_room(self, db, **fields):
        self.created_rooms.append(fields)
        return room_factory(**fields)

    async def add_member(self, db, **fields):
        self.added_members.append(fields)
        self.member_count += 1
        return membership_factory(**fields)

    async def delete_room(self, db, *, room):
        self.deleted_rooms.append(room)

    async def update_room(self, db, *, room, changes):
        self.updated_rooms.append({"room": room, "changes": changes})
        for field, value in changes.items():
            setattr(room, field, value)
        return room


@pytest.fixture
def db() -> FakeDb:
    return FakeDb()


@pytest.fixture
def user():
    return user_factory()


@pytest.fixture
def fake_repository(monkeypatch) -> FakeRoomRepository:
    fake = FakeRoomRepository()
    fake.install(monkeypatch)
    return fake


# --- Assertion helpers -----------------------------------------------------


def expected_response(room, *, member_count, role):
    return schemas.RoomResponse(
        id=room.id,
        name=room.name,
        description=room.description or "",
        visibility=room.visibility,
        join_role=room.join_role,
        member_count=member_count,
        max_members=service.MAX_ROOM_MEMBERS,
        role=role,
        is_member=role is not None,
        created_at=room.created_at,
    )


def assert_nothing_written(fake_repository, db) -> None:
    assert fake_repository.created_rooms == []
    assert fake_repository.added_members == []
    assert fake_repository.deleted_rooms == []
    assert fake_repository.updated_rooms == []
    assert db.commit_count == 0


# --- Contract: constant and schemas ----------------------------------------


def test_room_capacity_is_twenty_members() -> None:
    assert service.MAX_ROOM_MEMBERS == 20


# S3
@pytest.mark.parametrize("blank_name", ["", "   "])
def test_s3_create_request_rejects_blank_name(blank_name) -> None:
    with pytest.raises(ValidationError):
        schemas.RoomCreateRequest(name=blank_name)


def test_s3_create_request_strips_surrounding_whitespace() -> None:
    request = schemas.RoomCreateRequest(name="  Study group  ")

    assert request.name == "Study group"


def test_s3_create_request_rejects_name_over_255_characters() -> None:
    with pytest.raises(ValidationError):
        schemas.RoomCreateRequest(name="a" * 256)


def test_s3_create_request_accepts_name_of_255_characters() -> None:
    request = schemas.RoomCreateRequest(name="a" * 255)

    assert len(request.name) == 255


# --- R1.1: join_role in schemas and room use cases --------------------------


assignable_join_roles = pytest.mark.parametrize(
    "join_role",
    [RoomRole.EDITOR, RoomRole.READER],
)


def validation_error_types(request_class, **fields) -> set[str]:
    with pytest.raises(ValidationError) as error:
        request_class(**fields)
    return {detail["type"] for detail in error.value.errors()}


def test_r1_1_room_response_exposes_join_role() -> None:
    assert schemas.RoomResponse.model_fields["join_role"].annotation is RoomRole


def test_r1_1_create_request_defaults_join_role_to_reader() -> None:
    request = schemas.RoomCreateRequest(name="Calculus")

    assert request.join_role == RoomRole.READER


@assignable_join_roles
def test_r1_1_create_request_accepts_assignable_join_roles(join_role) -> None:
    request = schemas.RoomCreateRequest(name="Calculus", join_role=join_role.value)

    assert request.join_role == join_role


def test_r1_1_create_request_rejects_owner_as_join_role() -> None:
    assert validation_error_types(
        schemas.RoomCreateRequest,
        name="Calculus",
        join_role="owner",
    )


def test_r1_1_update_request_leaves_omitted_join_role_unset() -> None:
    request = schemas.RoomUpdateRequest(name="Study group")

    assert request.model_dump(exclude_unset=True) == {"name": "Study group"}


@assignable_join_roles
def test_r1_1_update_request_accepts_assignable_join_roles(join_role) -> None:
    request = schemas.RoomUpdateRequest(join_role=join_role.value)

    assert request.model_dump(exclude_unset=True) == {"join_role": join_role}


@pytest.mark.parametrize("join_role", ["owner", None], ids=["owner", "null"])
def test_r1_1_update_request_rejects_owner_and_null_join_role(join_role) -> None:
    error_types = validation_error_types(schemas.RoomUpdateRequest, join_role=join_role)

    assert "extra_forbidden" not in error_types


@assignable_join_roles
def test_r1_1_create_passes_join_role_to_the_repository(
    join_role,
    db,
    user,
    fake_repository,
) -> None:
    request = schemas.RoomCreateRequest(name="Calculus", join_role=join_role)

    response = asyncio.run(service.create_room(db, current_user=user, request=request))

    assert fake_repository.created_rooms[0]["join_role"] == join_role
    assert response.join_role == join_role


def test_r1_1_create_without_join_role_passes_reader(db, user, fake_repository) -> None:
    request = schemas.RoomCreateRequest(name="Calculus")

    asyncio.run(service.create_room(db, current_user=user, request=request))

    assert fake_repository.created_rooms[0]["join_role"] == RoomRole.READER


@assignable_join_roles
def test_r1_1_update_passes_join_role_in_changes(
    join_role,
    db,
    user,
    fake_repository,
) -> None:
    fake_repository.room = room_factory(owner_user_id=user.id, join_role=RoomRole.READER)
    request = schemas.RoomUpdateRequest(join_role=join_role)

    response = asyncio.run(
        service.update_room(
            db,
            current_user=user,
            room_id=fake_repository.room.id,
            request=request,
        ),
    )

    assert fake_repository.updated_rooms == [
        {"room": fake_repository.room, "changes": {"join_role": join_role}},
    ]
    assert response.join_role == join_role


@assignable_join_roles
def test_r1_1_room_response_is_built_with_the_room_join_role(join_role) -> None:
    room = room_factory(join_role=join_role)

    response = service.build_room_response(room, member_count=1, role=None)

    assert response.join_role == join_role


# --- R1.2: join assigns the room join role ---------------------------------


@assignable_join_roles
def test_r1_2_join_adds_member_with_the_room_join_role(
    join_role,
    db,
    user,
    fake_repository,
) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PUBLIC, join_role=join_role)

    response = asyncio.run(
        service.join_room(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert fake_repository.added_members == [
        {"room_id": fake_repository.room.id, "user_id": user.id, "role": join_role},
    ]
    assert response.role == join_role
    assert db.commit_count == 1


# --- S1: list --------------------------------------------------------------


def test_s1_list_maps_visible_rooms_to_responses(db, user, fake_repository) -> None:
    public_room = room_factory(visibility=RoomVisibility.PUBLIC)
    joined_private_room = room_factory(visibility=RoomVisibility.PRIVATE)
    fake_repository.summaries = [
        summary_factory(public_room, member_count=3, role=None),
        summary_factory(joined_private_room, member_count=5, role=RoomRole.EDITOR),
    ]

    response = asyncio.run(service.list_rooms(db, current_user=user))

    assert isinstance(response, schemas.RoomListResponse)
    assert response.items == [
        expected_response(public_room, member_count=3, role=None),
        expected_response(joined_private_room, member_count=5, role=RoomRole.EDITOR),
    ]
    assert response.total == len(response.items)


def test_s1_list_marks_membership_from_role(db, user, fake_repository) -> None:
    room = room_factory()
    fake_repository.summaries = [
        summary_factory(room, member_count=1, role=None),
        summary_factory(room, member_count=1, role=RoomRole.READER),
    ]

    response = asyncio.run(service.list_rooms(db, current_user=user))

    assert [item.is_member for item in response.items] == [False, True]
    assert {item.max_members for item in response.items} == {service.MAX_ROOM_MEMBERS}


def test_s1_list_queries_repository_with_current_user_scope(
    db,
    user,
    fake_repository,
) -> None:
    asyncio.run(service.list_rooms(db, current_user=user))

    assert fake_repository.list_calls == [
        {"organization_id": user.organization_id, "user_id": user.id},
    ]


def test_s1_list_without_rooms_is_empty(db, user, fake_repository) -> None:
    response = asyncio.run(service.list_rooms(db, current_user=user))

    assert response.items == []
    assert response.total == 0


# --- S2 and S4: create -----------------------------------------------------


def test_s2_create_persists_room_owned_by_current_user(db, user, fake_repository) -> None:
    request = schemas.RoomCreateRequest(
        name="Calculus",
        description="Exam prep",
        visibility=RoomVisibility.PUBLIC,
    )

    asyncio.run(service.create_room(db, current_user=user, request=request))

    assert fake_repository.created_rooms == [
        {
            "organization_id": user.organization_id,
            "owner_user_id": user.id,
            "name": "Calculus",
            "description": "Exam prep",
            "visibility": RoomVisibility.PUBLIC,
            "join_role": RoomRole.READER,
        },
    ]


def test_s2_create_adds_creator_as_owner_and_commits_once(
    db,
    user,
    fake_repository,
) -> None:
    request = schemas.RoomCreateRequest(name="Calculus")

    asyncio.run(service.create_room(db, current_user=user, request=request))

    created_room = fake_repository.created_rooms[0]
    assert len(fake_repository.added_members) == 1
    assert fake_repository.added_members[0]["user_id"] == user.id
    assert fake_repository.added_members[0]["role"] == RoomRole.OWNER
    assert fake_repository.added_members[0]["room_id"] is not None
    assert created_room["owner_user_id"] == user.id
    assert db.commit_count == 1


def test_s2_create_responds_as_owner_with_one_member(db, user, fake_repository) -> None:
    request = schemas.RoomCreateRequest(name="Calculus", description="Exam prep")

    response = asyncio.run(service.create_room(db, current_user=user, request=request))

    assert isinstance(response, schemas.RoomResponse)
    assert response.name == "Calculus"
    assert response.role == RoomRole.OWNER
    assert response.is_member is True
    assert response.member_count == 1
    assert response.max_members == service.MAX_ROOM_MEMBERS


def test_s2_create_links_owner_membership_to_created_room(db, user, fake_repository) -> None:
    request = schemas.RoomCreateRequest(name="Calculus")

    response = asyncio.run(service.create_room(db, current_user=user, request=request))

    assert fake_repository.added_members[0]["room_id"] == response.id


# --- S4: description ------------------------------------------------------


def test_s4_missing_description_is_returned_as_empty_string(
    db,
    user,
    fake_repository,
) -> None:
    fake_repository.room = room_factory(description=None)

    response = asyncio.run(
        service.get_room(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert response.description == ""


# --- S5: get ---------------------------------------------------------------


def test_s5_get_public_room_is_visible_to_non_member(db, user, fake_repository) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PUBLIC)
    fake_repository.member_count = 4

    response = asyncio.run(
        service.get_room(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert response == expected_response(fake_repository.room, member_count=4, role=None)
    assert response.is_member is False


def test_s5_get_private_room_is_visible_to_member(db, user, fake_repository) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PRIVATE)
    fake_repository.membership = membership_factory(role=RoomRole.EDITOR)
    fake_repository.member_count = 2

    response = asyncio.run(
        service.get_room(db, current_user=user, room_id=fake_repository.room.id),
    )

    expected = expected_response(
        fake_repository.room,
        member_count=2,
        role=RoomRole.EDITOR,
    )
    assert response == expected
    assert response.is_member is True


def test_s5_get_looks_room_up_within_current_organization(
    db,
    user,
    fake_repository,
) -> None:
    fake_repository.room = room_factory()

    asyncio.run(service.get_room(db, current_user=user, room_id=fake_repository.room.id))

    assert fake_repository.lookup_calls == [
        {"room_id": fake_repository.room.id, "organization_id": user.organization_id},
    ]


# --- S6: not found (existence is never revealed) ---------------------------


def arrange_missing_room(fake_repository) -> None:
    fake_repository.room = None


def arrange_private_room_without_membership(fake_repository) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PRIVATE)
    fake_repository.membership = None


def action_keywords(action, *, current_user, room_id) -> dict:
    keywords = {"current_user": current_user, "room_id": room_id}
    if action == "update_room":
        keywords["request"] = schemas.RoomUpdateRequest(name="Renamed")
    return keywords


hidden_room_arrangements = pytest.mark.parametrize(
    "arrange_hidden_room",
    [arrange_missing_room, arrange_private_room_without_membership],
    ids=["missing_or_other_organization", "private_non_member"],
)


@pytest.mark.parametrize("action", ["get_room", "join_room", "delete_room", "update_room"])
@hidden_room_arrangements
def test_s6_hidden_room_responds_not_found(
    action,
    arrange_hidden_room,
    db,
    user,
    fake_repository,
) -> None:
    arrange_hidden_room(fake_repository)
    operation = getattr(service, action)
    keywords = action_keywords(action, current_user=user, room_id=uuid4())

    with pytest.raises(AppError) as error:
        asyncio.run(operation(db, **keywords))

    assert error.value.status_code == 404
    assert_nothing_written(fake_repository, db)


# --- S7: join --------------------------------------------------------------


def test_s7_join_adds_user_as_reader_and_commits(db, user, fake_repository) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PUBLIC)
    fake_repository.member_count = 3

    response = asyncio.run(
        service.join_room(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert fake_repository.added_members == [
        {
            "room_id": fake_repository.room.id,
            "user_id": user.id,
            "role": RoomRole.READER,
        },
    ]
    assert db.commit_count == 1
    expected = expected_response(
        fake_repository.room,
        member_count=4,
        role=RoomRole.READER,
    )
    assert response == expected
    assert response.is_member is True


def test_s7_join_is_idempotent_for_existing_member(db, user, fake_repository) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PUBLIC)
    fake_repository.membership = membership_factory(role=RoomRole.EDITOR)
    fake_repository.member_count = 6

    response = asyncio.run(
        service.join_room(db, current_user=user, room_id=fake_repository.room.id),
    )

    expected = expected_response(
        fake_repository.room,
        member_count=6,
        role=RoomRole.EDITOR,
    )
    assert response == expected
    assert_nothing_written(fake_repository, db)


# --- S8: join a full room --------------------------------------------------


def test_s8_join_full_room_conflicts(db, user, fake_repository) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PUBLIC)
    fake_repository.member_count = service.MAX_ROOM_MEMBERS

    with pytest.raises(AppError) as error:
        asyncio.run(
            service.join_room(db, current_user=user, room_id=fake_repository.room.id),
        )

    assert error.value.status_code == 409
    assert_nothing_written(fake_repository, db)


def test_s8_join_room_with_one_free_seat_succeeds(db, user, fake_repository) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PUBLIC)
    fake_repository.member_count = service.MAX_ROOM_MEMBERS - 1

    response = asyncio.run(
        service.join_room(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert response.member_count == service.MAX_ROOM_MEMBERS
    assert len(fake_repository.added_members) == 1


# --- S9: delete ------------------------------------------------------------


@pytest.mark.parametrize(
    ("owner_is_current_user", "membership_role"),
    [(False, RoomRole.OWNER), (True, None)],
    ids=["owner_membership", "room_owner_user_id"],
)
def test_s9_owner_deletes_room_and_commits(
    owner_is_current_user,
    membership_role,
    db,
    user,
    fake_repository,
) -> None:
    owner_user_id = user.id if owner_is_current_user else uuid4()
    fake_repository.room = room_factory(owner_user_id=owner_user_id)
    if membership_role is not None:
        fake_repository.membership = membership_factory(role=membership_role)

    result = asyncio.run(
        service.delete_room(db, current_user=user, room_id=fake_repository.room.id),
    )

    assert result is None
    assert fake_repository.deleted_rooms == [fake_repository.room]
    assert db.commit_count == 1


@pytest.mark.parametrize(
    "membership_role",
    [RoomRole.EDITOR, RoomRole.READER, None],
    ids=["editor", "reader", "non_member"],
)
def test_s9_non_owner_cannot_delete_room(
    membership_role,
    db,
    user,
    fake_repository,
) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PUBLIC)
    if membership_role is not None:
        fake_repository.membership = membership_factory(role=membership_role)

    with pytest.raises(AppError) as error:
        asyncio.run(
            service.delete_room(db, current_user=user, room_id=fake_repository.room.id),
        )

    assert error.value.status_code == 403
    assert_nothing_written(fake_repository, db)


# --- S11: update (owner, partial changes) ----------------------------------


owner_variants = pytest.mark.parametrize(
    ("owner_is_current_user", "membership_role"),
    [(False, RoomRole.OWNER), (True, None)],
    ids=["owner_membership", "room_owner_user_id"],
)


def arrange_owned_room(
    fake_repository,
    user,
    *,
    owner_is_current_user,
    membership_role,
    **room_overrides,
) -> None:
    owner_user_id = user.id if owner_is_current_user else uuid4()
    fake_repository.room = room_factory(owner_user_id=owner_user_id, **room_overrides)
    if membership_role is not None:
        fake_repository.membership = membership_factory(role=membership_role)


@owner_variants
@pytest.mark.parametrize(
    "changes",
    [
        {"name": "Linear algebra"},
        {"description": "Office hours"},
        {"description": None},
        {"visibility": RoomVisibility.PRIVATE},
        {
            "name": "Linear algebra",
            "description": "Office hours",
            "visibility": RoomVisibility.PRIVATE,
        },
    ],
    ids=["name", "description", "cleared_description", "visibility", "all_fields"],
)
def test_s11_owner_updates_only_the_sent_fields(
    changes,
    owner_is_current_user,
    membership_role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_owned_room(
        fake_repository,
        user,
        owner_is_current_user=owner_is_current_user,
        membership_role=membership_role,
    )
    fake_repository.member_count = 7
    expected_room = room_factory(**{**vars(fake_repository.room), **changes})
    request = schemas.RoomUpdateRequest(**changes)

    response = asyncio.run(
        service.update_room(
            db,
            current_user=user,
            room_id=fake_repository.room.id,
            request=request,
        ),
    )

    assert response == expected_response(expected_room, member_count=7, role=RoomRole.OWNER)
    assert response.is_member is True
    assert db.commit_count == 1


@owner_variants
def test_s11_update_passes_only_the_sent_fields_to_the_repository(
    owner_is_current_user,
    membership_role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_owned_room(
        fake_repository,
        user,
        owner_is_current_user=owner_is_current_user,
        membership_role=membership_role,
    )
    request = schemas.RoomUpdateRequest(name="Linear algebra", description="Office hours")

    asyncio.run(
        service.update_room(
            db,
            current_user=user,
            room_id=fake_repository.room.id,
            request=request,
        ),
    )

    assert fake_repository.updated_rooms == [
        {
            "room": fake_repository.room,
            "changes": {"name": "Linear algebra", "description": "Office hours"},
        },
    ]


# --- S12: update request validation ----------------------------------------


@pytest.mark.parametrize("blank_name", ["", "   "])
def test_s12_update_request_rejects_blank_name(blank_name) -> None:
    with pytest.raises(ValidationError):
        schemas.RoomUpdateRequest(name=blank_name)


def test_s12_update_request_rejects_null_name() -> None:
    with pytest.raises(ValidationError):
        schemas.RoomUpdateRequest(name=None)


def test_s12_update_request_rejects_name_over_255_characters() -> None:
    with pytest.raises(ValidationError):
        schemas.RoomUpdateRequest(name="a" * 256)


def test_s12_update_request_accepts_name_of_255_characters() -> None:
    request = schemas.RoomUpdateRequest(name="a" * 255)

    assert len(request.name) == 255


def test_s12_update_request_strips_surrounding_whitespace_from_name() -> None:
    request = schemas.RoomUpdateRequest(name="  Study group  ")

    assert request.name == "Study group"


def test_s12_update_request_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        schemas.RoomUpdateRequest(max_members=5)


@pytest.mark.parametrize("empty_description", ["", "   ", None])
def test_s12_update_request_stores_empty_description_as_none(empty_description) -> None:
    request = schemas.RoomUpdateRequest(description=empty_description)

    assert request.description is None
    assert request.model_dump(exclude_unset=True) == {"description": None}


def test_s12_update_request_dumps_only_the_sent_fields() -> None:
    request = schemas.RoomUpdateRequest(name="Study group")

    assert request.model_dump(exclude_unset=True) == {"name": "Study group"}


# --- S13: update without changes -------------------------------------------


@owner_variants
def test_s13_empty_update_returns_unchanged_room_without_writing(
    owner_is_current_user,
    membership_role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_owned_room(
        fake_repository,
        user,
        owner_is_current_user=owner_is_current_user,
        membership_role=membership_role,
    )
    fake_repository.member_count = 4

    response = asyncio.run(
        service.update_room(
            db,
            current_user=user,
            room_id=fake_repository.room.id,
            request=schemas.RoomUpdateRequest(),
        ),
    )

    expected = expected_response(fake_repository.room, member_count=4, role=RoomRole.OWNER)
    assert response == expected
    assert_nothing_written(fake_repository, db)


# --- S14: update a hidden room ---------------------------------------------


@hidden_room_arrangements
def test_s14_update_hidden_room_reports_room_not_found(
    arrange_hidden_room,
    db,
    user,
    fake_repository,
) -> None:
    arrange_hidden_room(fake_repository)
    keywords = action_keywords("update_room", current_user=user, room_id=uuid4())

    with pytest.raises(AppError) as error:
        asyncio.run(service.update_room(db, **keywords))

    assert error.value.status_code == 404
    assert error.value.error_code == "room_not_found"
    assert_nothing_written(fake_repository, db)


# --- S15: update by a member that is not the owner -------------------------


@pytest.mark.parametrize(
    "membership_role",
    [RoomRole.READER, RoomRole.EDITOR],
    ids=["reader", "editor"],
)
def test_s15_non_owner_member_cannot_update_room(
    membership_role,
    db,
    user,
    fake_repository,
) -> None:
    fake_repository.room = room_factory(visibility=RoomVisibility.PUBLIC)
    fake_repository.membership = membership_factory(role=membership_role)

    with pytest.raises(AppError) as error:
        asyncio.run(
            service.update_room(
                db,
                current_user=user,
                room_id=fake_repository.room.id,
                request=schemas.RoomUpdateRequest(name="Hijacked"),
            ),
        )

    assert error.value.status_code == 403
    assert error.value.error_code == "room_forbidden"
    assert_nothing_written(fake_repository, db)


# --- S16: owner makes a public room private --------------------------------


@owner_variants
def test_s16_owner_makes_public_room_private_keeping_memberships(
    owner_is_current_user,
    membership_role,
    db,
    user,
    fake_repository,
) -> None:
    arrange_owned_room(
        fake_repository,
        user,
        owner_is_current_user=owner_is_current_user,
        membership_role=membership_role,
        visibility=RoomVisibility.PUBLIC,
    )

    response = asyncio.run(
        service.update_room(
            db,
            current_user=user,
            room_id=fake_repository.room.id,
            request=schemas.RoomUpdateRequest(visibility=RoomVisibility.PRIVATE),
        ),
    )

    assert response.visibility == RoomVisibility.PRIVATE
    assert response.role == RoomRole.OWNER
    assert fake_repository.added_members == []
    assert fake_repository.deleted_rooms == []


# --- S10: router delegates to the service ----------------------------------


class EndpointRun(NamedTuple):
    db: FakeDb
    user: SimpleNamespace
    arguments: dict
    service_calls: list
    service_result: object
    returned: object


def request_for(endpoint_name):
    if endpoint_name == "update_room":
        return schemas.RoomUpdateRequest(name="Renamed")
    return schemas.RoomCreateRequest(name="Calculus")


def run_endpoint(monkeypatch, endpoint_name, argument_names) -> EndpointRun:
    service_calls = []
    service_result = object()

    async def service_spy(db, **keyword_arguments):
        service_calls.append((db, keyword_arguments))
        return service_result

    monkeypatch.setattr(service, endpoint_name, service_spy)
    db = FakeDb()
    user = user_factory()
    arguments = {
        "request": request_for(endpoint_name),
        "room_id": uuid4(),
    }
    endpoint_arguments = [arguments[name] for name in argument_names]

    endpoint = getattr(router, endpoint_name)
    returned = asyncio.run(endpoint(db, user, *endpoint_arguments))

    return EndpointRun(db, user, arguments, service_calls, service_result, returned)


@pytest.mark.parametrize(
    ("endpoint_name", "argument_names"),
    [
        ("list_rooms", ()),
        ("create_room", ("request",)),
        ("get_room", ("room_id",)),
        ("join_room", ("room_id",)),
        ("update_room", ("room_id", "request")),
    ],
)
def test_s10_router_delegates_and_returns_service_result(
    monkeypatch,
    endpoint_name,
    argument_names,
) -> None:
    run = run_endpoint(monkeypatch, endpoint_name, argument_names)

    expected_keywords = {"current_user": run.user}
    expected_keywords.update({name: run.arguments[name] for name in argument_names})
    assert run.service_calls == [(run.db, expected_keywords)]
    assert run.returned is run.service_result


def test_s10_router_delete_delegates_to_service(monkeypatch) -> None:
    run = run_endpoint(monkeypatch, "delete_room", ("room_id",))

    expected_keywords = {"current_user": run.user, "room_id": run.arguments["room_id"]}
    assert run.service_calls == [(run.db, expected_keywords)]


def registered_routes_by_endpoint_name() -> dict:
    return {
        route.endpoint.__name__: route
        for route in router.router.routes
        if hasattr(route, "endpoint")
    }


@pytest.mark.parametrize(
    ("endpoint_name", "expected_status_code"),
    [("create_room", 201), ("delete_room", 204)],
)
def test_s10_router_declares_status_codes(endpoint_name, expected_status_code) -> None:
    route = registered_routes_by_endpoint_name()[endpoint_name]

    assert route.status_code == expected_status_code


def test_s10_router_exposes_join_as_post_on_room_id() -> None:
    route = registered_routes_by_endpoint_name()["join_room"]

    assert route.methods == {"POST"}
    assert route.path.endswith("/{room_id}/join")


def test_s10_router_exposes_update_as_patch_on_room_id() -> None:
    route = registered_routes_by_endpoint_name()["update_room"]

    assert route.methods == {"PATCH"}
    assert route.path.endswith("/{room_id}")
    assert route.status_code in (None, 200)
    assert route.response_model is schemas.RoomResponse
