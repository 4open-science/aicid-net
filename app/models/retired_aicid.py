from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class RetiredAicid(Base):
    """An AICID whose agent was deleted: never assigned again (docs/identifier.md, Persistence)."""

    __tablename__ = "retired_aicids"

    aicid: Mapped[str] = mapped_column(String(32), primary_key=True)
    retired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
