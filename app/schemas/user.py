from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, model_validator


class UserCreate(BaseModel):
    email: EmailStr
    password: str
    full_name: str = Field(max_length=255)

    @model_validator(mode="before")
    @classmethod
    def populate_password_from_operator_password(cls, data):
        if isinstance(data, dict) and "password" not in data and "operator_password" in data:
            data = data.copy()
            data["password"] = data["operator_password"]
        return data


class UserRead(BaseModel):
    id: int
    email: str
    full_name: str
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}


class Token(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class TokenRefresh(BaseModel):
    refresh_token: str


class EmailLoginRequest(BaseModel):
    email: EmailStr


class EmailLoginRequestResponse(BaseModel):
    detail: str
    expires_in_seconds: int
    challenge_token: str | None = None


class EmailLoginVerify(BaseModel):
    token: str
    new_password: str | None = Field(
        None,
        min_length=1,
        description="Sets the account's password (for POST /auth/token); the old one, if any, no longer works.",
    )


class PasswordlessToken(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in_seconds: int
