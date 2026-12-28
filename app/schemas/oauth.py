from datetime import datetime

from pydantic import BaseModel, Field


class OAuthClientCreate(BaseModel):
    name: str = Field(max_length=255)
    redirect_uris: str  # newline-separated list of allowed redirect URIs
    scopes: str = Field(default="read:agent", max_length=500)


class OAuthClientRead(BaseModel):
    id: int
    client_id: str
    name: str
    redirect_uris: str
    scopes: str
    created_at: datetime

    model_config = {"from_attributes": True}


class OAuthClientCreated(OAuthClientRead):
    client_secret: str  # returned once on creation, not stored in plain text


class OAuthTokenResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    scope: str
