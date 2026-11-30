import re
from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from src.models import UserRole


def normalize_email(value: str) -> str:
    email = value.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("Email must be valid")
    return email


NormalizedEmail = Annotated[
    str,
    Field(min_length=3, max_length=255),
    AfterValidator(normalize_email),
]


class RegisterRequest(BaseModel):
    email: NormalizedEmail
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    organization_name: str | None = Field(default=None, min_length=1, max_length=255)
    invitation_token: str | None = Field(default=None, min_length=1, max_length=255)

    model_config = ConfigDict(extra="forbid")

    @field_validator("name", "organization_name")
    @classmethod
    def normalize_text(cls, value: str | None) -> str | None:
        return None if value is None else value.strip()

    @model_validator(mode="after")
    def require_organization_name_or_invitation_token(self) -> Self:
        has_organization_name = self.organization_name is not None
        has_invitation_token = self.invitation_token is not None
        if has_organization_name == has_invitation_token:
            raise ValueError(
                "Provide exactly one of organization_name or invitation_token",
            )
        return self


class LoginRequest(BaseModel):
    email: NormalizedEmail
    password: str = Field(min_length=1, max_length=128)

    model_config = ConfigDict(extra="forbid")


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(min_length=32, max_length=512)

    model_config = ConfigDict(extra="forbid")


class PasswordForgotRequest(BaseModel):
    email: NormalizedEmail

    model_config = ConfigDict(extra="forbid")


class PasswordForgotResponse(BaseModel):
    message: str
    reset_token: str | None = None


class PasswordResetRequest(BaseModel):
    reset_token: str = Field(min_length=32, max_length=512)
    new_password: str = Field(min_length=8, max_length=128)

    model_config = ConfigDict(extra="forbid")


class MessageResponse(BaseModel):
    message: str


class UserResponse(BaseModel):
    id: UUID
    organization_id: UUID
    email: str
    name: str
    role: UserRole
    is_active: bool

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: UserResponse


class AccessTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
