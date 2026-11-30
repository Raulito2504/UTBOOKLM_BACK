from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from src.models import PlanType, UserRole
from src.modules.auth.schemas import NormalizedEmail


class OrganizationResponse(BaseModel):
    id: UUID
    name: str
    slug: str
    plan: PlanType

    model_config = {"from_attributes": True}


class OrganizationInviteRequest(BaseModel):
    email: str
    role: UserRole = UserRole.STUDENT


class InvitationCreateRequest(BaseModel):
    email: NormalizedEmail

    model_config = ConfigDict(extra="forbid")


class InvitationResponse(BaseModel):
    id: UUID
    email: str
    expires_at: datetime
    invite_url: str


class InvitationPreviewResponse(BaseModel):
    organization_name: str
    email: str
    expires_at: datetime
