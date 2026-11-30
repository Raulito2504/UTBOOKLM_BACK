from datetime import UTC, datetime, timedelta
import logging
import uuid

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import get_settings
from src.core.exceptions import AppError
from src.core.security import generate_secure_token, hash_token
from src.core.urls import build_url_with_token
from src.infrastructure.email.sender import EmailMessage, get_email_sender
from src.models import Organization, OrganizationInvitation, User, UserRole
from src.modules.auth import repository as auth_repository
from src.modules.organizations import repository
from src.modules.organizations.schemas import (
    InvitationCreateRequest,
    InvitationPreviewResponse,
    InvitationResponse,
)


logger = logging.getLogger(__name__)

INVITATION_EXPIRE_DAYS = 7


async def get_current_organization(
    db: AsyncSession,
    organization_id: uuid.UUID,
) -> Organization | None:
    return await repository.get_organization(db, organization_id=organization_id)


async def create_invitation(
    db: AsyncSession,
    *,
    current_user: User,
    request: InvitationCreateRequest,
) -> InvitationResponse:
    await ensure_email_is_not_registered(db, email=request.email)

    token = generate_secure_token()
    invitation = await repository.create_invitation(
        db,
        organization_id=current_user.organization_id,
        email=request.email,
        role=UserRole.STUDENT,
        token_hash=hash_token(token),
        expires_at=datetime.now(UTC) + timedelta(days=INVITATION_EXPIRE_DAYS),
    )
    await db.commit()

    invite_url = build_url_with_token(get_settings().frontend_register_url, token)
    await send_invitation_email(invitation, invite_url=invite_url)
    return InvitationResponse(
        id=invitation.id,
        email=invitation.email,
        expires_at=invitation.expires_at,
        invite_url=invite_url,
    )


async def get_invitation_preview(
    db: AsyncSession,
    *,
    token: str,
) -> InvitationPreviewResponse:
    invitation = await load_pending_invitation(db, token=token)
    organization = await repository.get_organization(
        db,
        organization_id=invitation.organization_id,
    )
    return InvitationPreviewResponse(
        organization_name=organization.name,
        email=invitation.email,
        expires_at=invitation.expires_at,
    )


async def load_pending_invitation(
    db: AsyncSession,
    *,
    token: str,
) -> OrganizationInvitation:
    invitation = await repository.get_invitation_by_token_hash(
        db,
        token_hash=hash_token(token),
    )
    if invitation is None:
        raise invitation_invalid_error()
    if invitation.accepted_at is not None:
        raise invitation_used_error()
    if has_expired(invitation.expires_at):
        raise invitation_expired_error()
    return invitation


async def ensure_email_is_not_registered(db: AsyncSession, *, email: str) -> None:
    existing_user = await auth_repository.get_user_by_email(db, email=email)
    if existing_user is not None:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            error_code="email_already_registered",
            message="Email already registered",
        )


async def send_invitation_email(
    invitation: OrganizationInvitation,
    *,
    invite_url: str,
) -> None:
    email_sent = await get_email_sender().send(
        EmailMessage(
            to=invitation.email,
            subject="Te invitaron a UTBookLM",
            body=(
                "Te invitaron a unirte a UTBookLM. "
                "Usa este enlace para crear tu cuenta:\n\n"
                f"{invite_url}\n\n"
                f"Este enlace expira en {INVITATION_EXPIRE_DAYS} días."
            ),
        ),
    )
    if not email_sent:
        logger.warning("Invitation email was not delivered")


def has_expired(expires_at: datetime) -> bool:
    now = datetime.now(UTC)
    if expires_at.tzinfo is None:
        now = now.replace(tzinfo=None)
    return expires_at <= now


def invitation_invalid_error() -> AppError:
    return AppError(
        status_code=status.HTTP_404_NOT_FOUND,
        error_code="invitation_invalid",
        message="Invitation invalid",
    )


def invitation_used_error() -> AppError:
    return AppError(
        status_code=status.HTTP_409_CONFLICT,
        error_code="invitation_used",
        message="Invitation already used",
    )


def invitation_expired_error() -> AppError:
    return AppError(
        status_code=status.HTTP_410_GONE,
        error_code="invitation_expired",
        message="Invitation expired",
    )
