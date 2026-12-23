from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.aicid_id import generate_aicid
from app.models.agent import Agent
from app.models.retired_aicid import RetiredAicid


async def unique_aicid(db: AsyncSession) -> str:
    """A fresh AICID: held by no agent, and never held by a deleted one."""
    for _ in range(10):
        candidate = generate_aicid()
        taken = await db.scalar(select(Agent.id).where(Agent.aicid == candidate))
        retired = await db.scalar(select(RetiredAicid.aicid).where(RetiredAicid.aicid == candidate))
        if taken is None and retired is None:
            return candidate
    raise RuntimeError("Could not generate a unique AICID after 10 attempts")
