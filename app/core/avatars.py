"""Decode only supported still images; persist only the newly encoded pixels."""

import asyncio
import hashlib
import re
from io import BytesIO
from math import ceil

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
MAX_THUMBNAIL_KIB = 96
FORM_OVERHEAD = 16 * 1024
FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
# An 8 MP image needs up to 32 MB per decoded pixel buffer, even for a tiny input.
_decode_slots = asyncio.Semaphore(2)


def image_error(status: int, detail: str, *, hint: str) -> AicidError:
    return AicidError(status, detail, hint=hint, section=AVATARS)


def upload_too_large() -> AicidError:
    return image_error(
        413,
        f"Avatar upload is too large. Choose an image of {MAX_MIB} MiB or less.",
        hint=f"Resize or compress the file to {MAX_MIB} MiB or less before uploading it.",
    )


def invalid_crop() -> AicidError:
    return image_error(
        422,
        "Invalid crop. Choose the picture again.",
        hint="Send crop=left,top,side in whole pixels of the EXIF-oriented image, or omit crop to center it.",
    )


def _crop_box(crop: str, width: int, height: int) -> tuple[int, int, int, int]:
    # Pixel coordinates refer to the displayed, EXIF-oriented source, not to the widget.
    if not re.fullmatch(r"[0-9]{1,4},[0-9]{1,4},[0-9]{1,4}", crop):
        raise invalid_crop()
    left, top, side = map(int, crop.split(","))
    min_side = ceil(min(width, height) / 4)
    if side < min_side or left + side > width or top + side > height:
        raise image_error(
            422,
            "Crop outside image or zoom greater than 4x. Reset and try again.",
            hint=(
                f"For this {width}x{height} image after EXIF orientation, use left+side <= {width}, "
                f"top+side <= {height} and side >= {min_side} pixels (4x zoom limit)."
            ),
        )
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
        raise upload_too_large()
    expected = FORMATS.get(content_type.partition(";")[0].strip().lower())
    if not expected:
        raise image_error(
            415,
            "Unsupported avatar format.",
            hint="Send Content-Type: image/jpeg, image/png or image/webp, matching the file. Convert other formats first.",
        )
    try:
        with Image.open(BytesIO(raw), formats=list(FORMATS.values())) as image:
            if image.format != expected:
                mime = next((mime for mime, fmt in FORMATS.items() if fmt == image.format), None)
                raise image_error(
                    415,
                    "Image does not match its Content-Type.",
                    hint=f"The file is {image.format}. Send Content-Type: {mime}."
                    if mime
                    else "Export a still PNG and send Content-Type: image/png.",
                )
            if getattr(image, "is_animated", False):
                raise image_error(
                    415,
                    "Animated avatars are not supported.",
                    hint="Export a single frame and upload it as a still image.",
                )
            if max(image.size) > MAX_SIDE or image.width * image.height > MAX_PIXELS:
                raise image_error(
                    422,
                    "Avatar dimensions are too large.",
                    hint=(
                        f"Resize this {image.width}x{image.height} image to at most {MAX_SIDE} pixels per side "
                        f"and {MAX_PIXELS / 1_000_000:g} megapixels in total."
                    ),
                )
            # Some browsers ignore WebP orientation, even for a crop that fits
            # both coordinate systems. Never guess which pixels the user saw.
            if crop is not None and image.format == "WEBP" and image.getexif().get(274, 1) != 1:
                raise image_error(
                    415,
                    "Cannot crop this WebP with EXIF orientation. Export it as PNG and try again.",
                    hint="Export it as PNG before cropping, or omit crop to use the centered WebP thumbnail.",
                )
            ImageOps.exif_transpose(image, in_place=True)
            source = image if crop is None else image.crop(_crop_box(crop, image.width, image.height))
            thumb = ImageOps.fit(_rgba(source), (256, 256), method=Image.Resampling.LANCZOS)
            thumb.info.clear()
            output = BytesIO()
            thumb.save(output, "WEBP", quality=85)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise image_error(
            422,
            "The image could not be decoded.",
            hint="Check that the file is complete and re-export it as a still JPEG, PNG or WebP.",
        ) from exc
    if output.tell() > MAX_THUMBNAIL_KIB * 1024:
        raise image_error(
            422,
            f"The processed avatar exceeds {MAX_THUMBNAIL_KIB} KiB. Try a simpler image.",
            hint=(
                f"The source fits the upload limits, but its thumbnail has too much detail to fit in {MAX_THUMBNAIL_KIB} KiB. "
                "Try a smoother image or a tighter crop."
            ),
        )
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
