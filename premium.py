"""Замена обычных эмодзи на эмодзи из премиум-пака."""
import html
import logging
import re

from aiohttp import web
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup

PACK = "Palka_Marketing_by_rezanovproduct_bot"
EMOJI: dict[str, object] = {}  # обычный эмодзи -> стикер из пака
pattern = None
cache = {}


def wrap(text):
    return pattern.sub(
        lambda m: f'<tg-emoji emoji-id="{EMOJI[m[1]].custom_emoji_id}">{m[0]}</tg-emoji>', text)


def button(b):
    m = pattern.match(b.text)
    rest = b.text[m.end():].strip() if m else ""
    if not rest:
        return b
    return b.model_copy(update={"text": rest, "icon_custom_emoji_id": EMOJI[m[1]].custom_emoji_id})


def decorate(method):
    update = {}
    for field in ("text", "caption"):
        value = getattr(method, field, None)
        if not isinstance(value, str) or not pattern.search(value):
            continue
        if not hasattr(method, "parse_mode") or getattr(method, "entities", None) \
                or getattr(method, "caption_entities", None):
            continue
        mode = method.parse_mode
        if mode != "HTML":
            if isinstance(mode, str):
                continue
            value = html.escape(value, quote=False)
        update[field] = wrap(value)
        update["parse_mode"] = "HTML"
    markup = getattr(method, "reply_markup", None)
    if isinstance(markup, InlineKeyboardMarkup):
        rows = [[button(b) for b in row] for row in markup.inline_keyboard]
        update["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=rows)
    return method.model_copy(update=update) if update else method


async def middleware(make_request, bot, method):
    new = decorate(method)
    try:
        return await make_request(bot, new)
    except TelegramBadRequest as error:
        if new is method or "not modified" in str(error):
            raise
        logging.warning("Премиум-эмодзи не приняты: %s", error)
        return await make_request(bot, method)


async def setup(bot):
    global pattern
    try:
        pack = await bot.get_sticker_set(PACK)
    except Exception:
        logging.exception("Не удалось загрузить пак эмодзи")
        return
    for s in pack.stickers:
        if s.emoji and s.custom_emoji_id:
            EMOJI.setdefault(s.emoji.replace("\ufe0f", ""), s)
    if not EMOJI:
        return
    keys = "|".join(map(re.escape, sorted(EMOJI, key=len, reverse=True)))
    pattern = re.compile(f"(?<!\u200d)({keys})\ufe0f?(?!\u200d)")
    bot.session.middleware(middleware)
    logging.info("Эмодзи из пака: %s", " ".join(EMOJI))


def routes(bot):
    async def names(request):
        return web.json_response(list(EMOJI))

    async def image(request):
        keys = list(EMOJI)
        index = int(request.match_info["i"])
        if index >= len(keys):
            raise web.HTTPNotFound()
        s = EMOJI[keys[index]]
        if index not in cache:
            # анимированные (TGS) браузер не показывает, берём их картинку-превью
            file_id = s.thumbnail.file_id if s.is_animated and s.thumbnail else s.file_id
            cache[index] = (await bot.download(file_id)).read()
        kind = "video/webm" if s.is_video else "image/webp"
        return web.Response(body=cache[index], content_type=kind)

    return [web.get("/emoji", names), web.get(r"/emoji/{i:\d+}", image)]
