"""Telegram API-shaped tests: media replacement, file-ID reuse and surviving forms."""

import asyncio
import inspect
from io import BytesIO
from types import SimpleNamespace

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageMedia, EditMessageText
from aiogram.types import BufferedInputFile, PhotoSize
from PIL import Image

from game.bot import assets
from game.bot.photo_cache import PhotoCache, PhotoPreparationError, photo_source, prepare_photo
from game.bot.publishing import publish_menu, text_units
from game.bot.presentation import Callback
from game.bot.router import make_router
from game.config import RULES
from game.models import PendingInput, TelegramPhoto, utcnow
from datetime import timedelta
from test_ui import FakeBot, callback, get_handler

ROWS = [[("Назад", "p", "other.properties")]]


class MediaBot(FakeBot):
    id = 123

    def __init__(self):
        super().__init__()
        self.media, self.captions, self.sent, self.deleted = [], [], [], []
        self.fail_ids = set()
        self.missing = False

    @staticmethod
    def result(message_id, file_id="file-v1"):
        return SimpleNamespace(message_id=message_id, photo=[SimpleNamespace(file_id=file_id)])

    async def edit_message_media(self, **kwargs):
        inspect.signature(Bot.edit_message_media).bind(None, **kwargs)
        self.media.append(kwargs)
        photo = kwargs["media"].media
        if isinstance(photo, str) and photo in self.fail_ids:
            raise TelegramBadRequest(
                method=EditMessageMedia(**kwargs), message="wrong file identifier/HTTP URL specified"
            )
        if self.missing:
            raise TelegramBadRequest(method=EditMessageMedia(**kwargs), message="message to edit not found")
        return self.result(kwargs["message_id"])

    async def edit_message_caption(self, **kwargs):
        inspect.signature(Bot.edit_message_caption).bind(None, **kwargs)
        self.captions.append(kwargs)
        return self.result(kwargs["message_id"])

    async def edit_message_text(self, **kwargs):
        inspect.signature(Bot.edit_message_text).bind(None, **kwargs)
        if self.missing:
            raise TelegramBadRequest(method=EditMessageText(**kwargs), message="message to edit not found")
        return await super().edit_message_text(**kwargs)

    async def send_message(self, **kwargs):
        inspect.signature(Bot.send_message).bind(None, **kwargs)
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=99, photo=None)

    async def send_photo(self, **kwargs):
        inspect.signature(Bot.send_photo).bind(None, **kwargs)
        self.sent.append(kwargs)
        return self.result(99)

    async def delete_message(self, **kwargs):
        inspect.signature(Bot.delete_message).bind(None, **kwargs)
        self.deleted.append(kwargs)


@pytest.fixture
def asset_file(monkeypatch, tmp_path):
    monkeypatch.setattr(assets, "ROOT", tmp_path)
    path = tmp_path / "photo.png"
    Image.new("RGB", (2400, 1600), "navy").save(path, format="PNG")
    return path


async def test_photo_in_existing_menu_and_file_id_persists(ui_db, asset_file):
    bot = MediaBot()
    cache = PhotoCache(ui_db, RULES)
    context = (1001, 1001, 20, 1)
    await publish_menu(
        bot, ui_db, RULES, context, "<b>Автомобиль</b>", ROWS, image_path=str(asset_file), photo_cache=cache
    )
    assert len(bot.media) == 1 and not bot.sent and not bot.edits
    sent = bot.media[0]
    assert sent["message_id"] == 20 and sent["media"].caption == "<b>Автомобиль</b>"
    assert sent["reply_markup"].inline_keyboard
    assert isinstance(sent["media"].media, BufferedInputFile)
    async with ui_db.sessions() as s:
        row = await s.get(TelegramPhoto, (bot.id, "photo.png"))
        assert row.file_id == "file-v1"
    # A fresh cache instance represents a process restart; it must use the DB ID.
    await publish_menu(
        bot, ui_db, RULES, context, "Повторно", ROWS, image_path=str(asset_file), photo_cache=PhotoCache(ui_db, RULES)
    )
    assert bot.media[1]["media"].media == "file-v1"
    await publish_menu(
        bot,
        ui_db,
        RULES,
        context,
        "Уже куплено",
        ROWS,
        image_path=str(asset_file),
        current_photo_id="file-v1",
        photo_cache=cache,
    )
    assert len(bot.media) == 2 and bot.captions[-1]["caption"] == "Уже куплено"


async def test_changed_image_and_encoding_invalidate_file_cache(ui_db, asset_file):
    bot, cache = MediaBot(), PhotoCache(ui_db, RULES)
    args = (bot, ui_db, RULES, (1001, 1001, 20, 1), "Карточка", ROWS)
    await publish_menu(*args, image_path=str(asset_file), photo_cache=cache)
    Image.new("RGB", (2000, 1000), "white").save(asset_file, format="PNG")
    await publish_menu(*args, image_path=str(asset_file), photo_cache=cache)
    assert isinstance(bot.media[-1]["media"].media, BufferedInputFile)


async def test_expired_telegram_file_id_is_reuploaded_once(ui_db, asset_file):
    cache, bot = PhotoCache(ui_db, RULES), MediaBot()
    source = await cache.source(str(asset_file))
    await cache.remember(bot.id, source, "expired-id")
    bot.fail_ids.add("expired-id")
    await publish_menu(
        bot, ui_db, RULES, (1001, 1001, 20, 1), "Фото", ROWS, image_path=str(asset_file), photo_cache=cache
    )
    assert len(bot.media) == 2
    assert isinstance(bot.media[-1]["media"].media, BufferedInputFile)
    assert await cache.load(bot.id, source) == "file-v1"


async def test_parallel_openings_upload_only_once(ui_db, asset_file):
    bot, cache = MediaBot(), PhotoCache(ui_db, RULES)

    async def show(message_id):
        await publish_menu(
            bot, ui_db, RULES, (1001, 1001, message_id, 1), "Фото", ROWS, image_path=str(asset_file), photo_cache=cache
        )

    await asyncio.gather(show(20), show(21))
    assert sum(isinstance(item["media"].media, BufferedInputFile) for item in bot.media) == 1
    assert sum(isinstance(item["media"].media, str) for item in bot.media) == 1


async def test_back_to_text_replaces_photo_and_rebinds_active_form(ui_db):
    async with ui_db.sessions() as s, s.begin():
        s.add(
            PendingInput(
                telegram_id=1001,
                action="cbuy",
                payload={"nonce": 7, "args": [], "photo_file_id": "file-v1", "thread_id": 42},
                chat_id=1001,
                message_id=20,
                expires_at=utcnow() + timedelta(minutes=5),
            )
        )
    bot = MediaBot()
    await publish_menu(
        bot, ui_db, RULES, (1001, 1001, 20, 7), "Введите количество", ROWS, current_photo_id="file-v1", thread_id=42
    )
    assert bot.sent[0]["message_thread_id"] == 42
    assert bot.deleted == [{"chat_id": 1001, "message_id": 20}]
    async with ui_db.sessions() as s:
        pending = await s.get(PendingInput, 1001)
        assert pending.message_id == 99 and pending.payload["photo_file_id"] is None
        assert pending.payload["nonce"] == 7


async def test_confirmation_stays_in_photo_caption_and_has_no_upload(ui_db):
    bot = MediaBot()
    await publish_menu(
        bot, ui_db, RULES, (1001, 1001, 20, 1), "Подтвердите покупку", ROWS, current_photo_id="file-v1", keep_photo=True
    )
    assert len(bot.captions) == 1 and not bot.sent and not bot.media


async def test_missing_text_message_rebinds_form(ui_db):
    async with ui_db.sessions() as s, s.begin():
        s.add(
            PendingInput(
                telegram_id=1001,
                action="cbuy",
                payload={"nonce": 7, "args": []},
                chat_id=1001,
                message_id=20,
                expires_at=utcnow() + timedelta(minutes=5),
            )
        )
    bot = MediaBot()
    bot.missing = True
    await publish_menu(bot, ui_db, RULES, (1001, 1001, 20, 7), "Введите число", ROWS)
    async with ui_db.sessions() as s:
        assert (await s.get(PendingInput, 1001)).message_id == 99


def test_compression_is_in_memory_and_bounded(asset_file):
    original = asset_file.read_bytes()
    source = photo_source(asset_file, RULES["media"])
    result = prepare_photo(source, RULES["media"])
    with Image.open(BytesIO(result.data)) as photo:
        assert photo.format == "JPEG" and max(photo.size) <= RULES["media"]["max_side"]
    assert asset_file.read_bytes() == original
    with pytest.raises(PhotoPreparationError):
        photo_source(asset_file.parent.parent / "outside.png", RULES["media"])


async def test_long_text_uses_text_menu_not_truncated_caption(ui_db, asset_file):
    bot = MediaBot()
    text = "Описание " + "🚗" * 600
    assert text_units(text) > 1024
    await publish_menu(
        bot, ui_db, RULES, (1001, 1001, 20, 1), text, ROWS, image_path=str(asset_file), current_photo_id="file-v1"
    )
    assert not bot.media and not bot.captions and bot.sent[0]["text"] == text


async def test_callback_puts_photo_in_menu_and_answers_before_upload(ui_db, asset_file, monkeypatch):
    from copy import deepcopy

    rules = deepcopy(RULES)
    rules["properties"]["sportcar"]["image"] = "photo.png"
    bot = MediaBot()
    handler = get_handler(make_router(ui_db, rules), "handle_callback")
    await handler(callback(bot, Callback(1001, 0, "p", "property.sportcar").pack()), bot)
    assert len(bot.answers) == 1 and bot.media and not bot.sent
    assert bot.media[0]["media"].caption.find("Mazda") >= 0
    # Continue from the media message: purchase confirmation edits its caption.
    query = callback(bot, Callback(1001, 1, "a", "pbuy~sportcar").pack())
    query = query.model_copy(
        update={
            "message": query.message.model_copy(
                update={"photo": [PhotoSize(file_id="file-v1", file_unique_id="uniq", width=1280, height=800)]}
            )
        }
    )
    await handler(query, bot)
    assert bot.captions and "Подтвердите" in bot.captions[-1]["caption"]
    async with ui_db.sessions() as s:
        pending = await s.get(PendingInput, 1001)
        assert pending.payload["photo_file_id"] == "file-v1"


async def test_invalid_image_does_not_break_menu(ui_db, asset_file):
    asset_file.write_bytes(b"invalid image")
    bot = MediaBot()
    await publish_menu(bot, ui_db, RULES, (1001, 1001, 20, 1), "Карточка", ROWS, image_path=str(asset_file))
    assert bot.edits and "временно недоступна" in bot.edits[0]["text"]
