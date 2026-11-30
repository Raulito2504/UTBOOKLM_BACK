import asyncio
import inspect
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.api.v1.dependencies import get_current_user
from src.core import security
from src.core.config import Settings, get_settings
from src.core.exceptions import AppError
from src.infrastructure.email import sender as email_sender
from src.main import app
from src.models import UserRole
from src.modules.auth import repository as auth_repository
from src.modules.auth import router as auth_router
from src.modules.auth import schemas as auth_schemas
from src.modules.auth import service as auth_service
from src.modules.organizations import repository, router, schemas, service


INVITE_TOKEN = "plain-invite-token"
PREVIEW_TOKEN = "preview-token-from-the-url"
REGISTER_URL = "https://app.example.com/register"
INVITED_EMAIL = "student@example.com"
PASSWORD = "S3cret-pass!"


# --- Factories and fakes ---------------------------------------------------


def user_factory(**overrides):
    data = {"id": uuid4(), "organization_id": uuid4(), "is_active": True}
    data.update(overrides)
    return SimpleNamespace(**data)


def organization_factory(**overrides):
    data = {"id": uuid4(), "name": "Universidad Tecnologica", "slug": "ut"}
    data.update(overrides)
    return SimpleNamespace(**data)


def invitation_factory(**overrides):
    now = datetime.now(UTC)
    data = {
        "id": uuid4(),
        "organization_id": uuid4(),
        "email": INVITED_EMAIL,
        "role": UserRole.STUDENT,
        "token_hash": "stored-hash",
        "accepted_at": None,
        "expires_at": now + timedelta(days=7),
        "created_at": now,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def registered_user_factory(**overrides):
    data = {
        "id": uuid4(),
        "organization_id": uuid4(),
        "email": INVITED_EMAIL,
        "name": "Student Example",
        "role": UserRole.STUDENT,
        "is_active": True,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


class FakeDb:
    def __init__(self) -> None:
        self.commit_count = 0

    async def commit(self) -> None:
        self.commit_count += 1

    async def refresh(self, instance) -> None:
        return None


class FakeInvitationRepository:
    """Replaces the organizations repository functions and records every write."""

    def __init__(self) -> None:
        self.invitation = None
        self.organization = None
        self.created_invitations = []
        self.accepted_invitations = []
        self.looked_up_hashes = []
        self.organization_lookups = []

    def install(self, monkeypatch) -> None:
        for name in (
            "create_invitation",
            "get_invitation_by_token_hash",
            "mark_invitation_accepted",
            "get_organization",
        ):
            monkeypatch.setattr(repository, name, getattr(self, name), raising=False)

    async def create_invitation(
        self,
        db,
        *,
        organization_id,
        email,
        role,
        token_hash,
        expires_at,
    ):
        invitation = invitation_factory(
            organization_id=organization_id,
            email=email,
            role=role,
            token_hash=token_hash,
            expires_at=expires_at,
        )
        self.created_invitations.append(invitation)
        return invitation

    async def get_invitation_by_token_hash(self, db, *, token_hash):
        self.looked_up_hashes.append(token_hash)
        return self.invitation

    async def mark_invitation_accepted(self, db, *, invitation, accepted_at) -> None:
        self.accepted_invitations.append(
            {"invitation": invitation, "accepted_at": accepted_at},
        )

    async def get_organization(self, db, *, organization_id):
        self.organization_lookups.append(organization_id)
        return self.organization


class FakeAuthRepository:
    """Replaces the auth repository functions used by invitations and register."""

    def __init__(self) -> None:
        self.existing_user = None
        self.email_lookups = []
        self.created_organizations = []
        self.created_users = []

    def install(self, monkeypatch) -> None:
        for name in ("get_user_by_email", "create_organization", "create_user"):
            monkeypatch.setattr(auth_repository, name, getattr(self, name))

    async def get_user_by_email(self, db, *, email):
        self.email_lookups.append(email)
        return self.existing_user

    async def create_organization(self, db, *, name, slug):
        organization = organization_factory(name=name, slug=slug)
        self.created_organizations.append(organization)
        return organization

    async def create_user(self, db, **fields):
        user = registered_user_factory(**fields)
        self.created_users.append(user)
        return user


class FakeEmailSender:
    def __init__(self) -> None:
        self.messages = []
        self.result = True

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(email_sender, "get_email_sender", lambda: self)
        monkeypatch.setattr(service, "get_email_sender", lambda: self, raising=False)

    async def send(self, message) -> bool:
        self.messages.append(message)
        return self.result


@pytest.fixture
def db() -> FakeDb:
    return FakeDb()


@pytest.fixture
def user():
    return user_factory()


@pytest.fixture
def fake_repository(monkeypatch) -> FakeInvitationRepository:
    fake = FakeInvitationRepository()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def fake_auth_repository(monkeypatch) -> FakeAuthRepository:
    fake = FakeAuthRepository()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def fake_sender(monkeypatch) -> FakeEmailSender:
    fake = FakeEmailSender()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def fixed_token(monkeypatch) -> str:
    monkeypatch.setattr(security, "generate_secure_token", lambda: INVITE_TOKEN)
    monkeypatch.setattr(
        service,
        "generate_secure_token",
        lambda: INVITE_TOKEN,
        raising=False,
    )
    return INVITE_TOKEN


@pytest.fixture
def register_url(monkeypatch) -> str:
    monkeypatch.setenv("FRONTEND_REGISTER_URL", REGISTER_URL)
    get_settings.cache_clear()
    yield REGISTER_URL
    get_settings.cache_clear()


creation_environment = pytest.mark.usefixtures(
    "fake_auth_repository",
    "fake_sender",
    "fixed_token",
    "register_url",
)


# --- Helpers ----------------------------------------------------------------


def invite_url_for(token: str) -> str:
    from src.core.urls import build_url_with_token

    return build_url_with_token(REGISTER_URL, token)


def create_invitation(db, user, *, email=" Student@Example.COM "):
    request = schemas.InvitationCreateRequest(email=email)
    return asyncio.run(service.create_invitation(db, current_user=user, request=request))


def register(db, **overrides):
    arguments = {
        "email": "Student@Example.com",
        "password": PASSWORD,
        "name": "Student Example",
        **overrides,
    }
    return asyncio.run(auth_service.register_user(db, **arguments))


def assert_app_error(error: AppError, status_code: int, error_code: str) -> None:
    assert error.status_code == status_code
    assert error.error_code == error_code


def assert_no_invitation_written(fake_repository, db) -> None:
    assert fake_repository.created_invitations == []
    assert fake_repository.accepted_invitations == []
    assert db.commit_count == 0


def assert_no_account_created(fake_auth_repository, fake_repository) -> None:
    assert fake_auth_repository.created_users == []
    assert fake_auth_repository.created_organizations == []
    assert fake_repository.accepted_invitations == []


# --- Contract: shared URL helper and settings ---------------------------------


def test_invitation_expires_after_seven_days() -> None:
    assert service.INVITATION_EXPIRE_DAYS == 7


def test_frontend_register_url_defaults_to_local_register_page(monkeypatch) -> None:
    monkeypatch.delenv("FRONTEND_REGISTER_URL", raising=False)

    settings = Settings(_env_file=None)

    assert settings.frontend_register_url == "http://localhost:3000/register"


def test_frontend_register_url_is_read_from_its_environment_alias() -> None:
    settings = Settings(_env_file=None, FRONTEND_REGISTER_URL=REGISTER_URL)

    assert settings.frontend_register_url == REGISTER_URL


# --- B4: invitation request validation ---------------------------------------


@pytest.mark.parametrize(
    "invalid_email",
    ["", "ab", "not-an-email", "student@localhost", "a@b@c.com", "a" * 250 + "@x.com"],
    ids=["empty", "too_short", "no_at", "no_domain_dot", "two_ats", "over_255_characters"],
)
def test_b4_create_request_rejects_invalid_email(invalid_email) -> None:
    with pytest.raises(ValidationError):
        schemas.InvitationCreateRequest(email=invalid_email)


def test_b4_create_request_lowercases_and_strips_email() -> None:
    request = schemas.InvitationCreateRequest(email="  Student@Example.COM  ")

    assert request.email == INVITED_EMAIL


# --- B1: create invitation ---------------------------------------------------


@creation_environment
def test_b1_persists_invitation_for_current_organization_as_student(
    db,
    user,
    fake_repository,
) -> None:
    create_invitation(db, user)

    assert len(fake_repository.created_invitations) == 1
    created = fake_repository.created_invitations[0]
    assert created.organization_id == user.organization_id
    assert created.email == INVITED_EMAIL
    assert created.role == UserRole.STUDENT


@creation_environment
def test_b1_stores_only_the_hash_of_the_token(db, user, fake_repository) -> None:
    create_invitation(db, user)

    created = fake_repository.created_invitations[0]
    assert created.token_hash == security.hash_token(INVITE_TOKEN)
    assert INVITE_TOKEN not in vars(created).values()


@creation_environment
def test_b1_invitation_expires_in_seven_days(db, user, fake_repository) -> None:
    lifetime = timedelta(days=service.INVITATION_EXPIRE_DAYS)

    before = datetime.now(UTC)
    create_invitation(db, user)
    after = datetime.now(UTC)

    expires_at = fake_repository.created_invitations[0].expires_at
    assert before + lifetime <= expires_at <= after + lifetime


@creation_environment
def test_b1_commits_once(db, user, fake_repository) -> None:
    create_invitation(db, user)

    assert db.commit_count == 1


@creation_environment
def test_b1_responds_with_invite_url_built_from_register_url(
    db,
    user,
    fake_repository,
) -> None:
    response = create_invitation(db, user)

    created = fake_repository.created_invitations[0]
    assert response == schemas.InvitationResponse(
        id=created.id,
        email=INVITED_EMAIL,
        expires_at=created.expires_at,
        invite_url=invite_url_for(INVITE_TOKEN),
    )


# --- B2: invitation email ----------------------------------------------------


@creation_environment
def test_b2_sends_email_with_invite_url_to_invited_address(
    db,
    user,
    fake_repository,
    fake_sender,
) -> None:
    response = create_invitation(db, user)

    assert len(fake_sender.messages) == 1
    message = fake_sender.messages[0]
    assert message.to == INVITED_EMAIL
    assert message.subject
    assert response.invite_url in message.body


@creation_environment
def test_b2_undelivered_email_still_returns_invite_url(
    db,
    user,
    fake_repository,
    fake_sender,
) -> None:
    fake_sender.result = False

    response = create_invitation(db, user)

    assert response.invite_url == invite_url_for(INVITE_TOKEN)
    assert len(fake_repository.created_invitations) == 1
    assert db.commit_count == 1


# --- B3: email already registered --------------------------------------------


@creation_environment
def test_b3_existing_user_email_conflicts_without_writing_or_sending(
    db,
    user,
    fake_repository,
    fake_auth_repository,
    fake_sender,
) -> None:
    fake_auth_repository.existing_user = registered_user_factory()

    with pytest.raises(AppError) as error:
        create_invitation(db, user)

    assert_app_error(error.value, 409, "email_already_registered")
    assert fake_auth_repository.email_lookups == [INVITED_EMAIL]
    assert_no_invitation_written(fake_repository, db)
    assert fake_sender.messages == []


# --- B5: invitation preview --------------------------------------------------


def arrange_unknown_invitation(fake_repository) -> None:
    fake_repository.invitation = None


def arrange_expired_invitation(fake_repository) -> None:
    fake_repository.invitation = invitation_factory(
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )


def arrange_expired_naive_invitation(fake_repository) -> None:
    expired_at = datetime.now(UTC) - timedelta(minutes=1)
    fake_repository.invitation = invitation_factory(
        expires_at=expired_at.replace(tzinfo=None),
    )


def arrange_used_invitation(fake_repository) -> None:
    fake_repository.invitation = invitation_factory(
        accepted_at=datetime.now(UTC) - timedelta(hours=1),
    )


unusable_invitations = pytest.mark.parametrize(
    ("arrange_invitation", "status_code", "error_code"),
    [
        pytest.param(arrange_unknown_invitation, 404, "invitation_invalid", id="unknown"),
        pytest.param(arrange_expired_invitation, 410, "invitation_expired", id="expired"),
        pytest.param(
            arrange_expired_naive_invitation,
            410,
            "invitation_expired",
            id="expired_naive_datetime",
        ),
        pytest.param(arrange_used_invitation, 409, "invitation_used", id="used"),
    ],
)

pending_invitation_operations = pytest.mark.parametrize(
    "operation",
    ["load_pending_invitation", "get_invitation_preview"],
)


def test_b5_preview_describes_the_organization_and_invited_email(
    db,
    fake_repository,
) -> None:
    invitation = invitation_factory()
    fake_repository.invitation = invitation
    fake_repository.organization = organization_factory(id=invitation.organization_id)

    response = asyncio.run(service.get_invitation_preview(db, token=PREVIEW_TOKEN))

    assert response == schemas.InvitationPreviewResponse(
        organization_name=fake_repository.organization.name,
        email=invitation.email,
        expires_at=invitation.expires_at,
    )
    assert fake_repository.organization_lookups == [invitation.organization_id]


def test_b5_preview_does_not_write(db, fake_repository) -> None:
    invitation = invitation_factory()
    fake_repository.invitation = invitation
    fake_repository.organization = organization_factory(id=invitation.organization_id)

    asyncio.run(service.get_invitation_preview(db, token=PREVIEW_TOKEN))

    assert_no_invitation_written(fake_repository, db)


@pytest.mark.parametrize("expires_at_is_aware", [True, False], ids=["aware", "naive"])
def test_b5_load_pending_invitation_returns_the_unexpired_invitation(
    expires_at_is_aware,
    db,
    fake_repository,
) -> None:
    expires_at = datetime.now(UTC) + timedelta(days=1)
    if not expires_at_is_aware:
        expires_at = expires_at.replace(tzinfo=None)
    fake_repository.invitation = invitation_factory(expires_at=expires_at)

    invitation = asyncio.run(service.load_pending_invitation(db, token=PREVIEW_TOKEN))

    assert invitation is fake_repository.invitation


@pending_invitation_operations
def test_b5_lookup_uses_the_hash_of_the_token(operation, db, fake_repository) -> None:
    invitation = invitation_factory()
    fake_repository.invitation = invitation
    fake_repository.organization = organization_factory(id=invitation.organization_id)

    asyncio.run(getattr(service, operation)(db, token=PREVIEW_TOKEN))

    assert fake_repository.looked_up_hashes == [security.hash_token(PREVIEW_TOKEN)]


@pending_invitation_operations
@unusable_invitations
def test_b5_unusable_invitation_is_rejected(
    operation,
    arrange_invitation,
    status_code,
    error_code,
    db,
    fake_repository,
) -> None:
    arrange_invitation(fake_repository)

    with pytest.raises(AppError) as error:
        asyncio.run(getattr(service, operation)(db, token=PREVIEW_TOKEN))

    assert_app_error(error.value, status_code, error_code)
    assert_no_invitation_written(fake_repository, db)


# --- B7: register request validation -----------------------------------------


def register_payload(**overrides) -> dict:
    payload = {"email": INVITED_EMAIL, "password": PASSWORD, "name": "Student Example"}
    payload.update(overrides)
    return payload


@pytest.mark.parametrize(
    "sources",
    [
        {"organization_name": "Acme", "invitation_token": "t" * 43},
        {},
        {"organization_name": None, "invitation_token": None},
    ],
    ids=["both", "neither", "both_null"],
)
def test_b7_register_request_requires_exactly_one_of_organization_or_token(
    sources,
) -> None:
    with pytest.raises(ValidationError):
        auth_schemas.RegisterRequest(**register_payload(**sources))


def test_b7_register_request_accepts_organization_name_alone() -> None:
    request = auth_schemas.RegisterRequest(**register_payload(organization_name="Acme"))

    assert request.organization_name == "Acme"
    assert request.invitation_token is None


def test_b7_register_request_accepts_invitation_token_alone() -> None:
    token = "t" * 43

    request = auth_schemas.RegisterRequest(**register_payload(invitation_token=token))

    assert request.invitation_token == token
    assert request.organization_name is None


def test_b7_register_request_keeps_normalizing_existing_fields() -> None:
    request = auth_schemas.RegisterRequest(
        email="  Student@Example.COM ",
        password=PASSWORD,
        name="  Student Example  ",
        organization_name="  Acme  ",
    )

    assert request.email == INVITED_EMAIL
    assert request.name == "Student Example"
    assert request.organization_name == "Acme"


# --- B6: register with an invitation -----------------------------------------


@pytest.fixture
def invitation(fake_repository, fake_auth_repository):
    fake_repository.invitation = invitation_factory(role=UserRole.TEACHER)
    return fake_repository.invitation


def register_with_invitation(db, **overrides):
    return register(db, invitation_token=INVITE_TOKEN, **overrides)


def test_b6_creates_user_in_invitation_organization_with_invitation_role(
    db,
    invitation,
    fake_auth_repository,
) -> None:
    user = register_with_invitation(db)

    assert fake_auth_repository.created_users == [user]
    assert user.organization_id == invitation.organization_id
    assert user.role == UserRole.TEACHER
    assert user.email == INVITED_EMAIL
    assert user.name == "Student Example"
    assert security.verify_password(PASSWORD, user.password_hash)


def test_b6_does_not_create_an_organization(
    db,
    invitation,
    fake_auth_repository,
) -> None:
    register_with_invitation(db)

    assert fake_auth_repository.created_organizations == []


def test_b6_marks_the_invitation_as_accepted(db, invitation, fake_repository) -> None:
    before = datetime.now(UTC)
    register_with_invitation(db)
    after = datetime.now(UTC)

    assert len(fake_repository.accepted_invitations) == 1
    accepted = fake_repository.accepted_invitations[0]
    assert accepted["invitation"] is invitation
    assert before <= accepted["accepted_at"] <= after


def test_b6_looks_the_invitation_up_by_the_hash_of_the_token(
    db,
    invitation,
    fake_repository,
) -> None:
    register_with_invitation(db)

    assert fake_repository.looked_up_hashes == [security.hash_token(INVITE_TOKEN)]


def test_b6_register_endpoint_forwards_organization_name_and_invitation_token(
    monkeypatch,
) -> None:
    register_calls = []

    async def register_user(db, **keywords):
        register_calls.append(keywords)
        return registered_user_factory()

    async def create_user_refresh_token(db, *, user):
        return "refresh-token"

    monkeypatch.setattr(auth_service, "register_user", register_user)
    monkeypatch.setattr(auth_service, "create_user_refresh_token", create_user_refresh_token)
    monkeypatch.setattr(auth_service, "create_user_access_token", lambda user: "access-token")
    payload = auth_schemas.RegisterRequest(
        **register_payload(invitation_token=INVITE_TOKEN),
    )
    db = FakeDb()

    asyncio.run(auth_router.register(payload, db))

    assert len(register_calls) == 1
    assert register_calls[0]["invitation_token"] == INVITE_TOKEN
    assert register_calls[0].get("organization_name") is None
    assert db.commit_count == 1


# --- B8: register with an unusable invitation or existing email --------------


@unusable_invitations
def test_b8_unusable_invitation_blocks_registration(
    arrange_invitation,
    status_code,
    error_code,
    db,
    fake_repository,
    fake_auth_repository,
) -> None:
    arrange_invitation(fake_repository)

    with pytest.raises(AppError) as error:
        register_with_invitation(db)

    assert_app_error(error.value, status_code, error_code)
    assert_no_account_created(fake_auth_repository, fake_repository)


def test_b8_email_different_from_invitation_is_rejected(
    db,
    invitation,
    fake_repository,
    fake_auth_repository,
) -> None:
    with pytest.raises(AppError) as error:
        register_with_invitation(db, email="someone.else@example.com")

    assert_app_error(error.value, 400, "invitation_email_mismatch")
    assert_no_account_created(fake_auth_repository, fake_repository)


def arrange_organization_registration(fake_repository) -> dict:
    return {"organization_name": "Acme"}


def arrange_invitation_registration(fake_repository) -> dict:
    fake_repository.invitation = invitation_factory()
    return {"invitation_token": INVITE_TOKEN}


registration_modes = pytest.mark.parametrize(
    "arrange_registration",
    [arrange_organization_registration, arrange_invitation_registration],
    ids=["new_organization", "invitation"],
)


@registration_modes
def test_b8_existing_email_is_still_rejected(
    arrange_registration,
    db,
    fake_repository,
    fake_auth_repository,
) -> None:
    sources = arrange_registration(fake_repository)
    fake_auth_repository.existing_user = registered_user_factory()

    with pytest.raises(auth_service.EmailAlreadyRegisteredError):
        register(db, **sources)

    assert_no_account_created(fake_auth_repository, fake_repository)


def test_b8_registration_without_token_still_creates_organization_and_user(
    db,
    fake_repository,
    fake_auth_repository,
) -> None:
    user = register(db, organization_name="Acme")

    assert len(fake_auth_repository.created_organizations) == 1
    organization = fake_auth_repository.created_organizations[0]
    assert organization.name == "Acme"
    assert user.organization_id == organization.id
    assert user.email == INVITED_EMAIL
    assert fake_repository.looked_up_hashes == []
    assert fake_repository.accepted_invitations == []


# --- B9: router ---------------------------------------------------------------


def registered_routes_by_endpoint_name() -> dict:
    return {
        route.endpoint.__name__: route
        for route in router.router.routes
        if hasattr(route, "endpoint")
    }


def dependency_calls(dependant) -> list:
    calls = []
    for sub_dependant in dependant.dependencies:
        calls.append(sub_dependant.call)
        calls.extend(dependency_calls(sub_dependant))
    return calls


def install_service_spy(monkeypatch, name):
    service_calls = []
    service_result = object()

    async def service_spy(db, **keyword_arguments):
        service_calls.append((db, keyword_arguments))
        return service_result

    monkeypatch.setattr(service, name, service_spy)
    return service_calls, service_result


def test_b9_create_invitation_delegates_and_returns_service_result(monkeypatch) -> None:
    service_calls, service_result = install_service_spy(monkeypatch, "create_invitation")
    db = FakeDb()
    user = user_factory()
    request = schemas.InvitationCreateRequest(email=INVITED_EMAIL)

    returned = asyncio.run(router.create_invitation(db, user, request))

    assert service_calls == [(db, {"current_user": user, "request": request})]
    assert returned is service_result


def test_b9_preview_delegates_and_returns_service_result(monkeypatch) -> None:
    service_calls, service_result = install_service_spy(
        monkeypatch,
        "get_invitation_preview",
    )
    db = FakeDb()

    returned = asyncio.run(router.get_invitation_preview(db, PREVIEW_TOKEN))

    assert service_calls == [(db, {"token": PREVIEW_TOKEN})]
    assert returned is service_result


def test_b9_create_invitation_is_an_authenticated_post_returning_201() -> None:
    route = registered_routes_by_endpoint_name()["create_invitation"]

    assert route.methods == {"POST"}
    assert route.path.endswith("/invitations")
    assert route.status_code == 201
    assert route.response_model is schemas.InvitationResponse
    assert get_current_user in dependency_calls(route.dependant)


def test_b9_preview_is_a_public_get_on_the_token() -> None:
    route = registered_routes_by_endpoint_name()["get_invitation_preview"]

    assert route.methods == {"GET"}
    assert route.path.endswith("/invitations/{token}")
    assert route.status_code in (None, 200)
    assert route.response_model is schemas.InvitationPreviewResponse
    assert "current_user" not in inspect.signature(router.get_invitation_preview).parameters
    assert get_current_user not in dependency_calls(route.dependant)


@pytest.mark.parametrize(
    ("method", "path"),
    [("post", "/api/v1/orgs/invitations"), ("get", "/api/v1/orgs/invitations/{token}")],
)
def test_b9_invitation_routes_are_mounted_under_orgs(method, path) -> None:
    # FastAPI 0.165 keeps included routers lazy, so the OpenAPI schema is the
    # stable view of the mounted paths.
    mounted_paths = app.openapi()["paths"]

    assert method in mounted_paths.get(path, {})
