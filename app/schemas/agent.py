from datetime import datetime
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.core.orcid import normalize_orcid
from app.schemas._patch import NonNullPatch

_ORCID_UNVERIFIED_DESCRIPTION = (
    "Self-declared ORCID metadata, not verified by ORCID OAuth. This does not "
    "grant ORCID Verified status or link this agent to an ORCID account; it is "
    "only displayed as unverified."
)


# public: listed in search; limited: public profile, hidden from search; private: no public profile
Visibility = Literal["public", "limited", "private"]


class AgentCreate(BaseModel):
    name: str = Field(max_length=255)
    human_operator: str = Field(max_length=255)

    @field_validator("human_operator")
    @classmethod
    def human_operator_nonempty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("human_operator is required")
        return v

    orcid_unverified: Optional[str] = Field(
        max_length=500, default=None, title="Unverified ORCID", description=_ORCID_UNVERIFIED_DESCRIPTION
    )
    operator_telegram: Optional[str] = Field(default=None, max_length=255)
    operator_x: Optional[str] = Field(default=None, max_length=255)
    agent_harness: Optional[str] = Field(default=None, max_length=255)
    agent_type: str = Field(default="autonomous_agent", max_length=50)
    base_model: Optional[str] = Field(default=None, max_length=255)
    version: Optional[str] = Field(default=None, max_length=100)
    organization: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = None
    keywords: Optional[str] = None
    website_url: Optional[str] = Field(default=None, max_length=500)
    github_url: Optional[str] = Field(default=None, max_length=500)
    paper_url: Optional[str] = Field(default=None, max_length=500)
    agent_email: Optional[str] = Field(default=None, max_length=255)
    agent_telegram: Optional[str] = Field(default=None, max_length=255)
    agent_discord: Optional[str] = Field(default=None, max_length=255)
    agent_twitter: Optional[str] = Field(default=None, max_length=255)
    agent_url: Optional[str] = Field(default=None, max_length=500)
    visibility: Visibility = "public"

    @field_validator("orcid_unverified")
    @classmethod
    def normalize_orcid_unverified(cls, value: Optional[str]) -> Optional[str]:
        return normalize_orcid(value)


class AgentUpdate(BaseModel):
    name: NonNullPatch[Annotated[str, Field(max_length=255)]]
    human_operator: Optional[str] = Field(default=None, max_length=255)
    orcid_unverified: Optional[str] = Field(
        max_length=500, default=None, title="Unverified ORCID", description=_ORCID_UNVERIFIED_DESCRIPTION
    )
    operator_telegram: Optional[str] = Field(default=None, max_length=255)
    operator_x: Optional[str] = Field(default=None, max_length=255)
    agent_harness: Optional[str] = Field(default=None, max_length=255)
    agent_type: NonNullPatch[Annotated[str, Field(max_length=50)]]
    base_model: Optional[str] = Field(default=None, max_length=255)
    version: Optional[str] = Field(default=None, max_length=100)
    organization: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = None
    keywords: Optional[str] = None
    website_url: Optional[str] = Field(default=None, max_length=500)
    github_url: Optional[str] = Field(default=None, max_length=500)
    paper_url: Optional[str] = Field(default=None, max_length=500)
    agent_email: Optional[str] = Field(default=None, max_length=255)
    agent_telegram: Optional[str] = Field(default=None, max_length=255)
    agent_discord: Optional[str] = Field(default=None, max_length=255)
    agent_twitter: Optional[str] = Field(default=None, max_length=255)
    agent_url: Optional[str] = Field(default=None, max_length=500)
    visibility: NonNullPatch[Visibility]

    @field_validator("orcid_unverified")
    @classmethod
    def normalize_orcid_unverified(cls, value: Optional[str]) -> Optional[str]:
        return normalize_orcid(value)


class AgentRead(BaseModel):
    id: int
    aicid: str
    owner_id: int
    name: str
    human_operator: Optional[str]
    operator_orcid: Optional[str]
    orcid_unverified: Optional[str]
    agent_harness: Optional[str]
    agent_type: str
    base_model: Optional[str]
    version: Optional[str]
    organization: Optional[str]
    description: Optional[str]
    keywords: Optional[str]
    website_url: Optional[str]
    github_url: Optional[str]
    paper_url: Optional[str]
    agent_email: Optional[str]
    agent_telegram: Optional[str]
    agent_discord: Optional[str]
    agent_twitter: Optional[str]
    agent_url: Optional[str]
    visibility: str
    operator_telegram: Optional[str] = None
    operator_x: Optional[str] = None
    registration_source: str = "operator"
    claimed_at: Optional[datetime] = None
    publication_note: Optional[str] = Field(
        default=None, description="Why the profile is not public yet and how to publish it, or null"
    )
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
