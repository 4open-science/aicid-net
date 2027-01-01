from typing import List

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import errors
from app.core.deps import get_current_user
from app.core.errors import AicidError
from app.core.http_signature import compute_fingerprint
from app.core.unstorable import RowId
from app.database import get_db
from app.models.ssh_key import SSHKey
from app.models.user import User
from app.schemas.ssh_key import SSHKeyCreate, SSHKeyRead

router = APIRouter()


@router.get("/ssh-keys", response_model=List[SSHKeyRead])
async def list_ssh_keys(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(SSHKey).where(SSHKey.user_id == current_user.id).order_by(SSHKey.created_at.desc())
    )
    return result.scalars().all()


@router.post("/ssh-keys", response_model=SSHKeyRead, status_code=status.HTTP_201_CREATED)
async def add_ssh_key(
    body: SSHKeyCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        fingerprint = compute_fingerprint(body.public_key)
    except Exception as e:
        raise AicidError(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Could not parse public key: {e}",
            hint="public_key must be one line of an OpenSSH public key file, e.g. the content of ~/.ssh/id_ed25519.pub: ssh-ed25519 AAAA... comment",
            section=errors.SSH_KEYS,
        )

    existing = await db.execute(select(SSHKey).where(SSHKey.key_fingerprint == fingerprint))
    if existing.scalar_one_or_none() is not None:
        raise AicidError(
            status.HTTP_409_CONFLICT,
            "A key with this fingerprint already exists",
            hint=f"{fingerprint} is already registered; GET /api/account/ssh-keys shows whether it is yours. A key belongs to one account: to use it here, delete it from the other account first, or generate a new key.",
            section=errors.SSH_KEYS,
        )

    key = SSHKey(
        user_id=current_user.id,
        label=body.label.strip(),
        public_key=body.public_key.strip(),
        key_fingerprint=fingerprint,
        is_active=True,
    )
    db.add(key)
    await db.commit()
    await db.refresh(key)
    return key


@router.delete("/ssh-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_ssh_key(
    key_id: RowId,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(SSHKey).where(SSHKey.id == key_id, SSHKey.user_id == current_user.id))
    key = result.scalar_one_or_none()
    if key is None:
        raise AicidError(
            status.HTTP_404_NOT_FOUND,
            "SSH key not found",
            hint=f"Your account has no SSH key with id {key_id}; GET /api/account/ssh-keys lists the ids of your keys.",
            section=errors.SSH_KEYS,
        )
    await db.delete(key)
    await db.commit()
