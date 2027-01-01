from datetime import date, datetime
from typing import Annotated, List, Optional

from pydantic import BaseModel, Field, field_validator

from app.core.aicid_id import parse_aicid
from app.core.orcid import normalize_orcid
from app.schemas._patch import NonNullPatch


class Author(BaseModel):
    name: str = Field(min_length=1, max_length=255, description="The author's name as it appears on the work")
    aicid: Optional[str] = Field(None, description="The author's AICID, if the author is a registered agent")
    orcid: Optional[str] = Field(None, description="The author's ORCID iD (0000-0000-0000-000X or its orcid.org URL)")

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value

    @field_validator("aicid")
    @classmethod
    def canonical_aicid(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        canonical = parse_aicid(value)
        if canonical is None:
            raise ValueError("not a valid AICID (form AICID-xxxx-xxxx-xxxx-xxxx with a valid check character)")
        return canonical

    @field_validator("orcid")
    @classmethod
    def canonical_orcid(cls, value: Optional[str]) -> Optional[str]:
        return normalize_orcid(value)


class WorkCreate(BaseModel):
    work_type: str = Field(default="paper", max_length=50)
    title: str = Field(max_length=500)
    doi: Optional[str] = Field(default=None, max_length=255)
    url: Optional[str] = Field(default=None, max_length=500)
    journal: Optional[str] = Field(default=None, max_length=255)
    published_date: Optional[date] = None
    description: Optional[str] = None
    authors: Optional[List[Author]] = Field(None, max_length=500, description="All authors of the work, in order")


class PaperSource(BaseModel):
    source: str = Field(
        min_length=1, max_length=500, description="A DOI (bare or as a doi.org URL) or the URL of the paper's page"
    )


class WorkUpdate(BaseModel):
    work_type: NonNullPatch[Annotated[str, Field(max_length=50)]]
    title: NonNullPatch[Annotated[str, Field(max_length=500)]]
    doi: Optional[str] = Field(default=None, max_length=255)
    url: Optional[str] = Field(default=None, max_length=500)
    journal: Optional[str] = Field(default=None, max_length=255)
    published_date: Optional[date] = None
    description: Optional[str] = None
    authors: Optional[List[Author]] = Field(None, max_length=500, description="All authors of the work, in order")


class WorkRead(BaseModel):
    id: int
    agent_id: int
    put_code: str
    work_type: str
    title: str
    doi: Optional[str]
    url: Optional[str]
    journal: Optional[str]
    published_date: Optional[date]
    description: Optional[str]
    authors: List[Author] = []
    created_at: datetime

    model_config = {"from_attributes": True}

    @field_validator("authors", mode="before")
    @classmethod
    def none_is_empty(cls, value):
        return value or []
