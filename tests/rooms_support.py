"""Factories and fakes shared by the rooms test modules."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from src.models import RoomRole, RoomVisibility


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


def assert_app_error(error, *, status_code, error_code) -> None:
    assert error.value.status_code == status_code
    assert error.value.error_code == error_code
