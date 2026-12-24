"""Decode only supported still images; persist only the newly encoded pixels."""

import asyncio
import hashlib
import re
from io import BytesIO

from fastapi.concurrency import run_in_threadpool
from PIL import Image, ImageOps
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AVATARS, AicidError
from app.models.agent import AgentAvatar

MAX_MIB = 5
MAX_BYTES = MAX_MIB * 1024 * 1024
MAX_SIDE = 4096
MAX_PIXELS = 8_000_000
FORM_OVERHEAD = 16 * 1024
FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
IMAGE_HINT = f"Choose a still JPEG, PNG or WebP up to {MAX_MIB} MiB, 4096 pixels per side and 8 megapixels in total."
TOO_LARGE = f"Avatar upload is too large. Choose an image of {MAX_MIB} MiB or less."
# An 8 MP image needs up to 32 MB per decoded pixel buffer, even for a tiny input.
_decode_slots = asyncio.Semaphore(2)


def image_error(status: int, detail: str) -> AicidError:
    return AicidError(status, detail, hint=IMAGE_HINT, section=AVATARS)


def _crop_box(crop: str, width: int, height: int) -> tuple[int, int, int, int]:
    # Pixel coordinates refer to the displayed, EXIF-oriented source, not to the widget.
    if not re.fullmatch(r"[0-9]{1,4},[0-9]{1,4},[0-9]{1,4}", crop):
        raise image_error(422, "Invalid crop. Choose the picture again.")
    left, top, side = map(int, crop.split(","))
    if side * 4 < min(width, height) or left + side > width or top + side > height:
        raise image_error(422, "Crop outside image or zoom greater than 4x. Reset and try again.")
    return left, top, left + side, top + side


def _rgba(source: Image.Image) -> Image.Image:
    if source.mode != "I;16":
        return source.convert("RGBA")

    # Pillow clips 16-bit grayscale samples at 255 instead of scaling them.
    gray = source.point(lambda value: value * (1 / 256)).convert("L")
    transparent = gray.info.pop("transparency", None)
    if transparent is not None:
        # PNG tRNS matches a full 16-bit sample, not every shade with the same high byte.
        alpha = [255] * 65536
        alpha[transparent] = 0
        gray.putalpha(source.convert("I").point(alpha, mode="L"))
    return gray.convert("RGBA")


def normalize_avatar(raw: bytes, content_type: str, crop: str | None = None) -> bytes:
    if len(raw) > MAX_BYTES:
        raise image_error(413, TOO_LARGE)
    expected = FORMATS.get(content_type.partition(";")[0].strip().lower())
    if not expected:
        raise image_error(415, "Unsupported avatar format.")
    try:
        with Image.open(BytesIO(raw), formats=list(FORMATS.values())) as image:
            if image.format != expected:
                raise image_error(415, "Image does not match its Content-Type.")
            if getattr(image, "is_animated", False):
                raise image_error(415, "Animated avatars are not supported.")
            if max(image.size) > MAX_SIDE or image.width * image.height > MAX_PIXELS:
                raise image_error(422, "Avatar dimensions are too large.")
            # Some browsers ignore WebP orientation, even for a crop that fits
            # both coordinate systems. Never guess which pixels the user saw.
            if crop is not None and image.format == "WEBP" and image.getexif().get(274, 1) != 1:
                raise image_error(415, "Cannot crop this WebP with EXIF orientation. Export it as PNG and try again.")
            ImageOps.exif_transpose(image, in_place=True)
            source = image if crop is None else image.crop(_crop_box(crop, image.width, image.height))
            thumb = ImageOps.fit(_rgba(source), (256, 256), method=Image.Resampling.LANCZOS)
            thumb.info.clear()
            output = BytesIO()
            thumb.save(output, "WEBP", quality=85)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise image_error(422, "The image could not be decoded.") from exc
    if output.tell() > 96 * 1024:
        raise image_error(422, "The processed avatar exceeds 96 KiB. Try a simpler image.")
    return output.getvalue()


async def save_avatar(
    db: AsyncSession, agent_id: int, raw: bytes, content_type: str, *, crop: str | None = None
) -> None:
    async with _decode_slots:
        data = await run_in_threadpool(normalize_avatar, raw, content_type, crop)
    values = {"data": data, "etag": hashlib.sha256(data).hexdigest()}
    # Also handle two simultaneous first uploads without a select/insert race.
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    stmt = insert(AgentAvatar).values(agent_id=agent_id, **values)
    await db.execute(stmt.on_conflict_do_update(index_elements=["agent_id"], set_=values))
    await db.commit()


async def remove_avatar(db: AsyncSession, agent_id: int) -> None:
    await db.execute(delete(AgentAvatar).where(AgentAvatar.agent_id == agent_id))
    await db.commit()
