from datetime import datetime
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import (
    Organization,
    OrganizationInvitation,
    OrganizationMembership,
    UserRole,
)


async def get_organization(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
) -> Organization | None:
    result = await db.execute(
        select(Organization).where(Organization.id == organization_id),
    )
    return result.scalar_one_or_none()


async def list_memberships(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
) -> list[OrganizationMembership]:
    result = await db.execute(
        select(OrganizationMembership).where(
            OrganizationMembership.organization_id == organization_id,
        ),
    )
    return list(result.scalars().all())


async def create_invitation(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    email: str,
    role: UserRole,
    token_hash: str,
    expires_at: datetime,
) -> OrganizationInvitation:
    invitation = OrganizationInvitation(
        organization_id=organization_id,
        email=email,
        role=role,
        token_hash=token_hash,
        expires_at=expires_at,
    )
    db.add(invitation)
    await db.flush()
    return invitation


async def get_invitation_by_token_hash(
    db: AsyncSession,
    *,
    token_hash: str,
) -> OrganizationInvitation | None:
    result = await db.execute(
        select(OrganizationInvitation).where(
            OrganizationInvitation.token_hash == token_hash,
        ),
    )
    return result.scalar_one_or_none()


async def mark_invitation_accepted(
    db: AsyncSession,
    *,
    invitation: OrganizationInvitation,
    accepted_at: datetime,
) -> None:
    invitation.accepted_at = accepted_at
    await db.flush()
