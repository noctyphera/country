"""One active menu message: text, or photo with caption and inline controls."""

from html import escape, unescape
import logging
import re
from time import perf_counter

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InputMediaPhoto

from game.bot.photo_cache import PhotoCache, PhotoPreparationError
from game.bot.presentation import keyboard
from game.formatting import message_numbers
from game.models import PendingInput

log = logging.getLogger(__name__)


def plain_text(html):
    return unescape(re.sub(r"<[^>]+>", "", html))


def text_units(text):
    return len(plain_text(text).encode("utf-16-le")) // 2


def fit_text(text, limit):
    if text_units(text) <= limit:
        return text
    short = plain_text(text).encode("utf-16-le")[: (limit - 1) * 2].decode("utf-16-le", errors="ignore")
    return escape(short) + "…"


def missing_message(exc):
    return any(
        value in str(exc).lower()
        for value in ("message to edit not found", "message can't be edited", "message_id_invalid")
    )


def invalid_file_id(exc):
    return any(
        value in str(exc).lower()
        for value in (
            "wrong file identifier",
            "wrong remote file identifier",
            "invalid file_id",
            "file_reference_expired",
        )
    )


async def rebind_form(db, context, new_id, photo_id):
    owner, chat_id, old_id, nonce = context
    async with db.sessions() as session, session.begin():
        pending = await session.get(PendingInput, owner, with_for_update=True)
        if (
            pending
            and pending.chat_id == chat_id
            and pending.message_id == old_id
            and pending.payload.get("nonce") == nonce
        ):
            pending.message_id = new_id
            pending.payload = {**pending.payload, "photo_file_id": photo_id}


async def retire_message(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        # Old (>48h) messages cannot always be deleted; disable their controls.
        try:
            await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
        except (TelegramBadRequest, TelegramForbiddenError):
            log.debug("Old menu could not be retired")


async def adopt_replacement(bot, db, context, result, photo_id):
    new_id = getattr(result, "message_id", context[2])
    if new_id == context[2]:
        return
    try:
        await rebind_form(db, context, new_id, photo_id)
    except Exception:
        await retire_message(bot, context[1], new_id)
        raise
    await retire_message(bot, context[1], context[2])


async def write_photo(bot, chat_id, message_id, photo, caption, markup, current_photo_id, file_id, thread_id):
    try:
        if file_id and file_id == current_photo_id:
            return await bot.edit_message_caption(
                chat_id=chat_id, message_id=message_id, caption=caption, parse_mode="HTML", reply_markup=markup
            )
        return await bot.edit_message_media(
            chat_id=chat_id,
            message_id=message_id,
            media=InputMediaPhoto(media=photo, caption=caption, parse_mode="HTML"),
            reply_markup=markup,
        )
    except TelegramBadRequest as exc:
        if not missing_message(exc):
            raise
        return await bot.send_photo(
            chat_id=chat_id,
            photo=photo,
            caption=caption,
            parse_mode="HTML",
            reply_markup=markup,
            message_thread_id=thread_id,
        )


async def publish_photo(bot, db, cache, context, image_path, text, markup, current_photo_id, thread_id):
    started = perf_counter()
    for attempt in range(2):
        async with cache.resolve(bot.id, image_path) as (source, file_id):
            photo = file_id or await cache.prepare(source)
            upload_size = len(photo.data) if not file_id else 0
            try:
                result = await write_photo(
                    bot, context[1], context[2], photo, text, markup, current_photo_id, file_id, thread_id
                )
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    if current_photo_id and file_id is None:
                        await cache.remember(bot.id, source, current_photo_id)
                    return
                if file_id and invalid_file_id(exc) and attempt == 0:
                    await cache.forget(bot.id, source, file_id)
                    continue
                raise
            photos = getattr(result, "photo", None)
            uploaded_id = photos[-1].file_id if photos else file_id
            if uploaded_id and uploaded_id != file_id:
                await cache.remember(bot.id, source, uploaded_id)
            await adopt_replacement(bot, db, context, result, uploaded_id)
            log.info(
                "Photo menu asset=%s cached=%s source_bytes=%d upload_bytes=%d duration_ms=%.0f",
                source.asset_path,
                bool(file_id),
                source.original_size,
                upload_size,
                (perf_counter() - started) * 1000,
            )
            return


async def publish_menu(
    bot,
    db,
    rules,
    context,
    text,
    rows,
    notice="",
    *,
    photo_cache=None,
    image_path=None,
    current_photo_id=None,
    keep_photo=False,
    thread_id=None,
):
    owner, chat_id, message_id, nonce = context
    if notice:
        text = escape(notice) + "\n\n" + text
    text = fit_text(message_numbers(text), rules["ui"]["message_limit"])
    markup = keyboard(owner, nonce, rows)
    caption_fits = text_units(text) <= rules["media"]["caption_limit"]
    if image_path and caption_fits:
        cache = photo_cache or PhotoCache(db, rules)
        try:
            await publish_photo(bot, db, cache, context, image_path, text, markup, current_photo_id, thread_id)
            return
        except PhotoPreparationError:
            log.warning("Could not prepare menu photo %s", image_path)
            text = fit_text(text + "\n🖼 Иллюстрация временно недоступна.", rules["ui"]["message_limit"])
        except TelegramForbiddenError:
            log.info("Chat unavailable for %s", owner)
            return
    elif keep_photo and current_photo_id and caption_fits:
        try:
            result = await write_photo(
                bot, chat_id, message_id, current_photo_id, text, markup, current_photo_id, current_photo_id, thread_id
            )
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            if not invalid_file_id(exc):
                raise
        except TelegramForbiddenError:
            return
        else:
            await adopt_replacement(bot, db, context, result, current_photo_id)
            return
    try:
        if current_photo_id:
            # The Bot API cannot remove media via editMessageText. Replace the
            # photo with a text menu, moving only an active input's reference.
            result = await bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, message_thread_id=thread_id
            )
            await adopt_replacement(bot, db, context, result, None)
        else:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return
                if missing_message(exc):
                    result = await bot.send_message(
                        chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, message_thread_id=thread_id
                    )
                    await adopt_replacement(bot, db, context, result, None)
                else:
                    raise
    except TelegramForbiddenError:
        log.info("Chat unavailable for %s", owner)
