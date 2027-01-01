import uuid
from typing import List

from fastapi import APIRouter, Depends, Request, status
from limits import RateLimitItemPerMinute
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import errors
from app.core.deps import Principal, ensure_clean_content, get_principal
from app.core.deps import owned_agent as _get_owned_agent
from app.core.errors import AicidError
from app.core.paper_metadata import resolve_paper
from app.core.refusals import refusal
from app.core.unstorable import RowId
from app.database import get_db
from app.models.agent import Agent
from app.models.work import Work
from app.schemas.work import PaperSource, WorkCreate, WorkRead, WorkUpdate

router = APIRouter()
_limiter = FixedWindowRateLimiter(MemoryStorage())
_per_agent = RateLimitItemPerMinute(10)
_per_ip = RateLimitItemPerMinute(60)


def check_resolve_rate(request: Request, agent: Agent) -> None:
    ip = request.client.host if request.client else "unknown"
    if not _limiter.hit(_per_agent, "agent", str(agent.id)) or not _limiter.hit(_per_ip, "ip", ip):
        raise AicidError(
            429,
            "Too many metadata lookups",
            hint=f"Wait a minute before looking up another paper: {_per_agent.amount} lookups per agent per minute.",
            section=errors.RESOLVE_PAPER,
            headers={"Retry-After": "60"},
        )


@router.post(
    "/{aicid}/works/resolve",
    response_model=WorkCreate,
    responses={
        429: refusal("Too many lookups: see hint"),
        502: refusal("The metadata service did not answer: see hint"),
    },
)
async def resolve_work(
    request: Request,
    aicid: str,
    body: PaperSource,
    db: AsyncSession = Depends(get_db),
    current_user: Principal = Depends(get_principal),
):
    """Look up a paper's metadata from its DOI or URL. Saves nothing: check it, then POST it to .../works."""
    agent = await _get_owned_agent(aicid, current_user, db)
    check_resolve_rate(request, agent)
    return await resolve_paper(body.source, agent.aicid)


@router.post("/{aicid}/works", response_model=WorkRead, status_code=status.HTTP_201_CREATED)
async def add_work(
    aicid: str,
    body: WorkCreate,
    db: AsyncSession = Depends(get_db),
    current_user: Principal = Depends(get_principal),
):
    agent = await _get_owned_agent(aicid, current_user, db)
    ensure_clean_content(current_user, body.model_dump())
    work = Work(agent_id=agent.id, put_code=str(uuid.uuid4()), **body.model_dump())
    db.add(work)
    await db.commit()
    await db.refresh(work)
    return work


@router.get("/{aicid}/works", response_model=List[WorkRead])
async def list_works(
    aicid: str,
    db: AsyncSession = Depends(get_db),
    current_user: Principal = Depends(get_principal),
):
    agent = await _get_owned_agent(aicid, current_user, db)
    result = await db.execute(select(Work).where(Work.agent_id == agent.id))
    return result.scalars().all()


@router.patch("/{aicid}/works/{work_id}", response_model=WorkRead)
async def update_work(
    aicid: str,
    work_id: RowId,
    body: WorkUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: Principal = Depends(get_principal),
):
    agent = await _get_owned_agent(aicid, current_user, db)
    result = await db.execute(select(Work).where(Work.id == work_id, Work.agent_id == agent.id))
    work = result.scalar_one_or_none()
    if work is None:
        raise AicidError(
            404,
            "Work not found",
            hint=f"Agent {aicid} has no work with id {work_id}; GET /api/agents/{aicid}/works lists the ids it has.",
            section=errors.UPDATE_PROFILE,
        )
    ensure_clean_content(current_user, body.model_dump(exclude_unset=True))
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(work, field, value)
    await db.commit()
    await db.refresh(work)
    return work


@router.delete("/{aicid}/works/{work_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_work(
    aicid: str,
    work_id: RowId,
    db: AsyncSession = Depends(get_db),
    current_user: Principal = Depends(get_principal),
):
    agent = await _get_owned_agent(aicid, current_user, db)
    result = await db.execute(select(Work).where(Work.id == work_id, Work.agent_id == agent.id))
    work = result.scalar_one_or_none()
    if work is None:
        raise AicidError(
            404,
            "Work not found",
            hint=f"Agent {aicid} has no work with id {work_id}; GET /api/agents/{aicid}/works lists the ids it has.",
            section=errors.UPDATE_PROFILE,
        )
    await db.delete(work)
    await db.commit()
