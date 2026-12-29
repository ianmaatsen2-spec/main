"""Веб-сервер мини-приложения: отдаёт index.html и принимает заявки."""
import json
import logging
import os
import re
import time
from pathlib import Path

from aiogram.types import BufferedInputFile, MenuButtonWebApp, WebAppInfo
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

TITLES = {
    "complaint": ("⚠️ Жалоба", ["Нарушитель", "Суть", "Доказательства"]),
    "apply": ("📝 Заявка на заместителя", ["Уровень", "Возраст и пояс", "Почему", "Онлайн"]),
    "suggest": ("💡 Предложение по улучшению семьи", ["Идея"]),
    "bonus": ("💰 Выдача премии", ["За что", "Объём", "Доказательства"]),
    "norm": ("📊 Норма заместителя", []),
}


# Telegram ID замов из переменной окружения, например: 111111111,222222222
DEPUTY_IDS = {int(x) for x in re.findall(r"\d+", os.getenv("DEPUTY_IDS", ""))}


async def start_web(bot, db, save_nick, admin_chat):
    db.execute("""CREATE TABLE IF NOT EXISTS requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, title TEXT,
        nick TEXT, body TEXT, status TEXT DEFAULT 'new')""")
    db.commit()
    last_sent = {}

    async def is_admin(user_id):
        try:
            m = await bot.get_chat_member(admin_chat, user_id)
        except Exception:
            logging.exception("Не удалось проверить участника")
            return False
        return m.status in ("creator", "administrator", "member")

    def auth(data):
        try:
            init = safe_parse_webapp_init_data(bot.token, str(data.get("initData", "")))
        except ValueError:
            raise web.HTTPUnauthorized()
        if not init.user or time.time() - init.auth_date.timestamp() > 86400:
            raise web.HTTPUnauthorized()
        return init.user

    async def index(request):
        return web.FileResponse(Path(__file__).with_name("index.html"))

    async def me(request):
        user = auth(await request.post())
        return web.json_response({"admin": await is_admin(user.id)})

    async def send(request):
        data = await request.post()
        user = auth(data)
        kind, nick = data.get("type"), str(data.get("nick", ""))
        if kind not in TITLES or not re.fullmatch(r"[A-Za-z]{2,20}_[A-Za-z]{2,20}", nick):
            raise web.HTTPBadRequest()
        title, labels = TITLES[kind]
        try:
            fields = [str(x).strip()[:800] for x in json.loads(data.get("fields", "[]"))]
        except (ValueError, TypeError):
            raise web.HTTPBadRequest()
        photos = [p for p in data.getall("photo", []) if hasattr(p, "file")][:5]
        if len(fields) != len(labels) or not all(fields) or (kind == "norm" and not photos):
            raise web.HTTPBadRequest()
        if kind == "norm" and user.id not in DEPUTY_IDS:
            raise web.HTTPForbidden()
        if time.time() - last_sent.get(user.id, 0) < 30:
            raise web.HTTPTooManyRequests()
        last_sent[user.id] = time.time()

        save_nick(user.id, nick)
        body = "\n".join(f"{label}: {value}" for label, value in zip(labels, fields))
        username = f"@{user.username}" if user.username else "без username"
        sent = [await bot.send_message(
            admin_chat, f"{title}\nНик: {nick} ({username})\n{body}\n\n↩️ Ответьте на это сообщение")]
        for p in photos:
            file = BufferedInputFile(p.file.read(), filename="log.jpg")
            sent.append(await bot.send_photo(admin_chat, file, caption=f"{title}: {nick}"))
        for m in sent:
            db.execute("INSERT OR REPLACE INTO group_replies VALUES (?, ?, ?)",
                       (admin_chat, m.message_id, user.id))
        db.execute("INSERT INTO requests (user_id, title, nick, body) VALUES (?, ?, ?, ?)",
                   (user.id, title, nick, body or "Фото логов в группе"))
        db.commit()
        return web.json_response({"ok": True})

    async def admin(request):
        data = await request.post()
        if not await is_admin(auth(data).id):
            raise web.HTTPForbidden()
        req_id, decision = data.get("id"), data.get("decision")
        if req_id and decision in ("Принято", "Отклонено"):
            row = db.execute("SELECT user_id, title FROM requests WHERE id = ? AND status = 'new'",
                             (req_id,)).fetchone()
            if row:
                db.execute("UPDATE requests SET status = ? WHERE id = ?", (decision, req_id))
                db.commit()
                try:
                    await bot.send_message(row[0], f"{row[1]}: {decision.lower()}.")
                except Exception:
                    logging.exception("Не удалось уведомить игрока")
        rows = db.execute("SELECT id, title, nick, body FROM requests "
                          "WHERE status = 'new' ORDER BY id LIMIT 30").fetchall()
        return web.json_response([dict(zip(("id", "title", "nick", "body"), r)) for r in rows])

    app = web.Application(client_max_size=20 * 1024 * 1024)
    app.add_routes([web.get("/", index), web.post("/me", me),
                    web.post("/send", send), web.post("/admin", admin)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "3000"))).start()

    url = os.getenv("WEBAPP_URL") or os.getenv("DOMAIN")
    if url:
        url = url if url.startswith("https://") else f"https://{url}"
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=url)))
