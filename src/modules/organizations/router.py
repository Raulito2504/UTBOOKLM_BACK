from fastapi import APIRouter, status

from src.api.v1.dependencies import CurrentUser, DatabaseSession
from src.modules.organizations import service
from src.modules.organizations.schemas import (
    InvitationCreateRequest,
    InvitationPreviewResponse,
    InvitationResponse,
)


router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    return {"module": "organizations", "status": "ready"}


@router.post(
    "/invitations",
    response_model=InvitationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_invitation(
    db: DatabaseSession,
    current_user: CurrentUser,
    request: InvitationCreateRequest,
) -> InvitationResponse:
    return await service.create_invitation(db, current_user=current_user, request=request)


@router.get("/invitations/{token}", response_model=InvitationPreviewResponse)
async def get_invitation_preview(
    db: DatabaseSession,
    token: str,
) -> InvitationPreviewResponse:
    return await service.get_invitation_preview(db, token=token)
