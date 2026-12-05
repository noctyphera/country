"""Optimize the first upload and persist bot-specific Telegram file IDs."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
from io import BytesIO
import logging
from pathlib import Path
from weakref import WeakValueDictionary

from aiogram.types import BufferedInputFile
from PIL import Image, ImageOps
from sqlalchemy import delete
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from game.bot import assets
from game.models import TelegramPhoto, utcnow

log = logging.getLogger(__name__)


class PhotoPreparationError(ValueError):
    pass


@dataclass(frozen=True)
class PhotoSource:
    path: str
    asset_path: str
    fingerprint: str
    original_size: int


def photo_source(path, settings):
    candidate = Path(path).resolve()
    root = assets.ROOT.resolve()
    if root not in candidate.parents:
        raise PhotoPreparationError("Фото находится вне каталога assets.")
    try:
        stat = candidate.stat()
    except OSError as exc:
        raise PhotoPreparationError("Файл фото недоступен.") from exc
    if not candidate.is_file() or not stat.st_size:
        raise PhotoPreparationError("Файл фото пуст или недоступен.")
    version = f"jpeg-v1:{stat.st_size}:{stat.st_mtime_ns}:{settings['max_side']}:{settings['jpeg_quality']}"
    return PhotoSource(
        str(candidate),
        candidate.relative_to(root).as_posix(),
        hashlib.sha256(version.encode()).hexdigest(),
        stat.st_size,
    )


def prepare_photo(source, settings):
    """Encode an in-memory JPEG; never change the user's original file."""
    try:
        with Image.open(source.path) as original:
            if original.width * original.height > settings["max_source_pixels"]:
                raise PhotoPreparationError("Фото превышает допустимое число пикселей.")
            original.draft("RGB", (settings["max_side"], settings["max_side"]))
            ImageOps.exif_transpose(original, in_place=True)
            image = original
            image.thumbnail((settings["max_side"], settings["max_side"]), Image.Resampling.LANCZOS)
            if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                rgba = image.convert("RGBA")
                rgb = Image.new("RGB", rgba.size, "white")
                rgb.paste(rgba, mask=rgba.getchannel("A"))
                image = rgb
            else:
                image = image.convert("RGB")
            target = BytesIO()
            image.save(target, format="JPEG", quality=settings["jpeg_quality"], optimize=True, progressive=True)
            data = target.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise PhotoPreparationError("Не удалось подготовить изображение.") from exc
    return BufferedInputFile(data, filename=Path(source.path).stem + ".jpg")


class PhotoCache:
    def __init__(self, database, rules):
        self.database = database
        self.settings = rules["media"]
        self.locks = WeakValueDictionary()
        self.prepare_slots = asyncio.Semaphore(self.settings["parallel_prepares"])

    def lock(self, bot_id, path):
        return self.locks.setdefault((bot_id, path), asyncio.Lock())

    async def source(self, path):
        return await asyncio.to_thread(photo_source, path, self.settings)

    async def load(self, bot_id, source):
        async with self.database.sessions() as session:
            row = await session.get(TelegramPhoto, (bot_id, source.asset_path))
            return (row.file_id or None) if row and row.fingerprint == source.fingerprint else None

    @asynccontextmanager
    async def resolve(self, bot_id, path):
        source = await self.source(path)
        file_id = await self.load(bot_id, source)
        gate = None
        if not file_id:
            gate = self.lock(bot_id, path)
            await gate.acquire()
            try:
                source = await self.source(path)
                file_id = await self.load(bot_id, source)
            except BaseException:
                gate.release()
                raise
            if file_id:
                gate.release()
                gate = None
        try:
            yield source, file_id
        finally:
            if gate is not None:
                gate.release()

    async def prepare(self, source):
        async with self.prepare_slots:
            return await asyncio.to_thread(prepare_photo, source, self.settings)

    async def remember(self, bot_id, source, file_id):
        try:
            async with self.database.sessions() as session, session.begin():
                insert = pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert
                stmt = insert(TelegramPhoto).values(
                    bot_id=bot_id,
                    asset_path=source.asset_path,
                    fingerprint=source.fingerprint,
                    file_id=file_id,
                    updated_at=utcnow(),
                )
                await session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["bot_id", "asset_path"],
                        set_={"fingerprint": source.fingerprint, "file_id": file_id, "updated_at": utcnow()},
                    )
                )
        except SQLAlchemyError:
            # Delivery succeeded. A cache outage must not invalidate the user's menu.
            log.warning("Could not persist Telegram photo cache for %s", source.asset_path)

    async def forget(self, bot_id, source, file_id):
        async with self.database.sessions() as session, session.begin():
            await session.execute(
                delete(TelegramPhoto).where(
                    TelegramPhoto.bot_id == bot_id,
                    TelegramPhoto.asset_path == source.asset_path,
                    TelegramPhoto.file_id == file_id,
                )
            )
