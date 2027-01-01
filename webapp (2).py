"""Веб-сервер мини-приложения: отдаёт index.html и принимает заявки."""
import json
import logging
import os
import re
import time
from pathlib import Path

from aiogram.types import (BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
                           MenuButtonWebApp, WebAppInfo)
from aiogram.utils.web_app import safe_parse_webapp_init_data
import premium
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
    db.execute("CREATE TABLE IF NOT EXISTS likes (photo_id INTEGER, user_id INTEGER, "
               "PRIMARY KEY (photo_id, user_id))")
    db.commit()
    last_sent = {}
    last_upload = {}
    db.execute("CREATE TABLE IF NOT EXISTS news (id INTEGER PRIMARY KEY, author TEXT, text TEXT, "
               "file_id TEXT, kind TEXT, created INTEGER, editor TEXT)")
    db.commit()

    async def news(request):
        auth(await request.post())
        rows = db.execute("SELECT id, author, text, kind, created, editor FROM news "
                          "ORDER BY id DESC LIMIT 20").fetchall()
        keys = ("id", "author", "text", "kind", "created", "editor")
        return web.json_response([dict(zip(keys, r)) for r in rows])

    async def news_save(request):
        data = await request.post()
        user = auth(data)
        if not await is_admin(user.id):
            raise web.HTTPForbidden()
        row = db.execute("SELECT nickname FROM users WHERE user_id = ?", (user.id,)).fetchone()
        name = row[0] if row else user.first_name
        text = str(data.get("text", "")).strip()[:2000]
        news_id, item = str(data.get("id", "")), data.get("media")
        file_id = kind = None
        if hasattr(item, "file"):
            video = str(item.content_type).startswith("video/")
            upload_file = BufferedInputFile(item.file.read(), filename="news.mp4" if video else "news.jpg")
            try:
                send_media = bot.send_video if video else bot.send_photo
                sent = await send_media(admin_chat, upload_file, caption=f"Медиа для новости от {name}")
                file_id = sent.video.file_id if video else sent.photo[-1].file_id
            except Exception:
                logging.exception("Не удалось загрузить медиа")
                raise web.HTTPBadRequest()
            kind = "video" if video else "photo"
        if news_id:
            done = db.execute("UPDATE news SET text = ?, editor = ?, file_id = COALESCE(?, file_id), "
                              "kind = COALESCE(?, kind) WHERE id = ?",
                              (text, name, file_id, kind, news_id)).rowcount
            if not done:
                raise web.HTTPNotFound()
        else:
            if not text and not file_id:
                raise web.HTTPBadRequest()
            db.execute("INSERT INTO news (author, text, file_id, kind, created) VALUES (?, ?, ?, ?, ?)",
                       (name, text, file_id, kind, int(time.time())))
        db.commit()
        return web.json_response({"ok": True})

    async def news_media(request):
        data = await request.post()
        auth(data)
        row = db.execute("SELECT file_id, kind FROM news WHERE id = ?", (data.get("id"),)).fetchone()
        if not row or not row[0]:
            raise web.HTTPNotFound()
        file = await bot.download(row[0])
        return web.Response(body=file.read(), content_type="video/mp4" if row[1] == "video" else "image/jpeg")

    def likes_of(photo_id, user_id):
        count, mine = db.execute("SELECT COUNT(*), COALESCE(SUM(user_id = ?), 0) FROM likes "
                                 "WHERE photo_id = ?", (user_id, photo_id)).fetchone()
        return {"id": photo_id, "likes": count, "liked": bool(mine)}

    def approved(photo_id):
        row = db.execute("SELECT file_id FROM photos WHERE id = ? AND approved = 1", (photo_id,)).fetchone()
        if not row:
            raise web.HTTPNotFound()
        return row[0]

    async def album(request):
        user = auth(await request.post())
        rows = db.execute("SELECT id, author FROM photos WHERE approved = 1 ORDER BY id DESC LIMIT 30").fetchall()
        return web.json_response([{**likes_of(i, user.id), "author": a} for i, a in rows])

    async def photo(request):
        data = await request.post()
        auth(data)
        file = await bot.download(approved(data.get("id")))
        return web.Response(body=file.read(), content_type="image/jpeg")

    async def like(request):
        data = await request.post()
        user = auth(data)
        photo_id = str(data.get("id", ""))
        approved(photo_id)
        key = (int(photo_id), user.id)
        if not db.execute("DELETE FROM likes WHERE photo_id = ? AND user_id = ?", key).rowcount:
            db.execute("INSERT INTO likes VALUES (?, ?)", key)
        db.commit()
        return web.json_response(likes_of(key[0], user.id))

    async def upload(request):
        data = await request.post()
        user = auth(data)
        item, nick = data.get("photo"), str(data.get("nick", ""))
        if not hasattr(item, "file") or not re.fullmatch(r"[A-Za-z]{2,20}_[A-Za-z]{2,20}", nick):
            raise web.HTTPBadRequest()
        if time.time() - last_upload.get(user.id, 0) < 30:
            raise web.HTTPTooManyRequests()
        last_upload[user.id] = time.time()
        save_nick(user.id, nick)
        photo_id = db.execute("INSERT INTO photos (file_id, author) VALUES ('', ?)", (nick,)).lastrowid
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ В альбом", callback_data=f"mod:1:{photo_id}", style="success"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"mod:0:{photo_id}", style="danger")]])
        try:
            sent = await bot.send_photo(admin_chat, BufferedInputFile(item.file.read(), filename="photo.jpg"),
                                        caption=f"📸 Фото в альбом от {nick}", reply_markup=kb)
        except Exception:
            db.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
            db.commit()
            logging.exception("Не удалось отправить фото")
            raise web.HTTPBadRequest()
        db.execute("UPDATE photos SET file_id = ? WHERE id = ?", (sent.photo[-1].file_id, photo_id))
        db.execute("INSERT OR REPLACE INTO group_replies VALUES (?, ?, ?)", (admin_chat, sent.message_id, user.id))
        db.commit()
        return web.json_response({"ok": True})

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
        row = db.execute("SELECT nickname FROM users WHERE user_id = ?", (user.id,)).fetchone()
        ava = db.execute("SELECT 1 FROM avatars WHERE user_id = ?", (user.id,)).fetchone()
        return web.json_response({"admin": await is_admin(user.id), "nick": row[0] if row else "",
                                  "avatar": bool(ava)})

    async def set_nick(request):
        data = await request.post()
        user = auth(data)
        nick = str(data.get("nick", ""))
        if not re.fullmatch(r"[A-Za-z]{2,20}_[A-Za-z]{2,20}", nick):
            raise web.HTTPBadRequest()
        save_nick(user.id, nick)
        return web.json_response({"ok": True})

    async def avatar(request):
        data = await request.post()
        user = auth(data)
        item = data.get("photo")
        if hasattr(item, "file"):
            try:
                sent = await bot.send_photo(user.id, BufferedInputFile(item.file.read(), filename="ava.jpg"),
                                            caption="Ваша новая аватарка")
            except Exception:
                logging.exception("Не удалось сохранить аватарку")
                raise web.HTTPBadRequest()
            db.execute("INSERT OR REPLACE INTO avatars VALUES (?, ?)", (user.id, sent.photo[-1].file_id))
            db.commit()
            return web.json_response({"ok": True})
        row = db.execute("SELECT file_id FROM avatars WHERE user_id = ?", (user.id,)).fetchone()
        if not row:
            raise web.HTTPNotFound()
        file = await bot.download(row[0])
        return web.Response(body=file.read(), content_type="image/jpeg")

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
                    web.post("/send", send), web.post("/admin", admin),
                    web.post("/album", album), web.post("/photo", photo),
                    web.post("/like", like), *premium.routes(bot), web.post("/nick", set_nick),
                    web.post("/news", news), web.post("/news_save", news_save),
                    web.post("/news_media", news_media),
                    web.post("/avatar", avatar), web.post("/upload", upload)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "3000"))).start()

    url = os.getenv("WEBAPP_URL") or os.getenv("DOMAIN")
    if url:
        url = url if url.startswith("https://") else f"https://{url}"
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=url)))
