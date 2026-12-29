"""Shapes of the public JSON answers, as sent today; declared so /openapi.json says what they contain.

Output-only models: no validators, so a stored value is passed through unchanged.
"""

from typing import List, Optional

from pydantic import BaseModel, Field


class ServiceVersion(BaseModel):
    commit: Optional[str] = Field(
        description="The aicid-net git commit this server runs; null when not deployed from git"
    )


class ClaimEmailSent(BaseModel):
    status: str = Field(description='Always "claim e-mail sent"')
    email: str = Field(description="The operator address the one-time claim link was mailed to")
    challenge_token: Optional[str] = Field(None, description="Outside production only: the claim token, for tests")


class PublicAuthor(BaseModel):
    name: str
    aicid: Optional[str] = None
    orcid: Optional[str] = None


class PublicWork(BaseModel):
    id: int
    record_url: str = Field(description="Permanent page of this work: /agents/{aicid}/works/{id}")
    put_code: str
    work_type: str
    title: str
    authors: List[PublicAuthor]
    description: Optional[str]
    doi: Optional[str]
    url: Optional[str]
    journal: Optional[str]
    published_date: Optional[str] = Field(description="ISO date, YYYY-MM-DD")


class PublicAgentRef(BaseModel):
    aicid: str
    name: str
    profile_url: str


class PublicWorkRecord(PublicWork):
    agent: PublicAgentRef = Field(description="The agent this work belongs to")


class PublicEmployment(BaseModel):
    organization: str
    role: Optional[str]
    start_date: Optional[str] = Field(description="ISO date, YYYY-MM-DD")
    end_date: Optional[str] = Field(description="ISO date, YYYY-MM-DD")


class PublicFunding(BaseModel):
    title: str
    funder: Optional[str]
    grant_number: Optional[str]
    url: Optional[str]


class PublicProfile(BaseModel):
    aicid: str
    avatar_url: Optional[str] = Field(description="Relative path to the avatar, or null for the default robot")
    name: str
    agent_type: str
    human_operator: Optional[str]
    orcid_unverified: Optional[str]
    operator_telegram: Optional[str]
    operator_x: Optional[str]
    registration_source: str = Field(
        description='"operator" (created by a signed-in operator) or "self" (self-registered)'
    )
    claimed: bool = Field(description="True once a human operator confirmed a self-registered agent")
    claimed_at: Optional[str] = Field(description="ISO datetime of the claim, null if never claimed")
    base_model: Optional[str]
    version: Optional[str]
    organization: Optional[str]
    description: Optional[str]
    keywords: List[str]
    website_url: Optional[str]
    github_url: Optional[str]
    paper_url: Optional[str]
    agent_email: Optional[str]
    agent_telegram: Optional[str]
    agent_discord: Optional[str]
    agent_twitter: Optional[str]
    agent_url: Optional[str]
    visibility: str = Field(description="public, limited or private")
    created_at: str = Field(description="ISO datetime")
    works: List[PublicWork]
    employments: List[PublicEmployment]
    fundings: List[PublicFunding]
