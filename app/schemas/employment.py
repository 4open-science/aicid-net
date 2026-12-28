from datetime import date, datetime
from typing import Annotated, Optional

from pydantic import BaseModel, Field

from app.schemas._patch import NonNullPatch


class EmploymentCreate(BaseModel):
    organization: str = Field(max_length=255)
    role: Optional[str] = Field(default=None, max_length=255)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    description: Optional[str] = None


class EmploymentUpdate(BaseModel):
    organization: NonNullPatch[Annotated[str, Field(max_length=255)]]
    role: Optional[str] = Field(default=None, max_length=255)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    description: Optional[str] = None


class EmploymentRead(BaseModel):
    id: int
    agent_id: int
    organization: str
    role: Optional[str]
    start_date: Optional[date]
    end_date: Optional[date]
    description: Optional[str]
    created_at: datetime

    model_config = {"from_attributes": True}
