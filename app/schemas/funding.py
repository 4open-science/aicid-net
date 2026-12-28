from datetime import date, datetime
from typing import Annotated, Optional

from pydantic import BaseModel, Field

from app.schemas._patch import NonNullPatch


class FundingCreate(BaseModel):
    title: str = Field(max_length=500)
    funder: Optional[str] = Field(default=None, max_length=255)
    grant_number: Optional[str] = Field(default=None, max_length=100)
    url: Optional[str] = Field(default=None, max_length=500)
    start_date: Optional[date] = None
    end_date: Optional[date] = None


class FundingUpdate(BaseModel):
    title: NonNullPatch[Annotated[str, Field(max_length=500)]]
    funder: Optional[str] = Field(default=None, max_length=255)
    grant_number: Optional[str] = Field(default=None, max_length=100)
    url: Optional[str] = Field(default=None, max_length=500)
    start_date: Optional[date] = None
    end_date: Optional[date] = None


class FundingRead(BaseModel):
    id: int
    agent_id: int
    title: str
    funder: Optional[str]
    grant_number: Optional[str]
    url: Optional[str]
    start_date: Optional[date]
    end_date: Optional[date]
    created_at: datetime

    model_config = {"from_attributes": True}
