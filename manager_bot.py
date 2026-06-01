#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv
from telethon import Button, TelegramClient, events
from telethon.errors import FloodWaitError


ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"
ROUTES_PATH = ROOT / "routes.json"
ROUTES_BACKUP_PATH = ROOT / "routes.json.bak"
LOCK_PATH = ROOT / "manager_bot.lock"


def _parse_ref(s: str) -> Tuple[str, str]:
    raw = s.strip()
    if not raw:
        raise ValueError("Порожнє значення")

    if raw.startswith("@"):
        username = raw[1:]
        if not re.fullmatch(r"[A-Za-z0-9_]{5,}", username):
            raise ValueError("Невалідний @username")
        return ("username", username.lower())

    raw2 = raw
    if raw2.startswith("http://"):
        raw2 = "https://" + raw2[len("http://") :]

    m = re.search(r"(?:https?://)?t\.me/(.+)$", raw2)
    if m:
        path = m.group(1).split("?")[0].strip("/")
        if path.startswith("joinchat/"):
            return ("invite", path.split("/", 1)[1])
        if path.startswith("+"):
            return ("invite", path[1:])
        username = path.split("/")[0]
        if not re.fullmatch(r"[A-Za-z0-9_]{5,}", username):
            raise ValueError("Невалідний t.me username")
        return ("username", username.lower())

    if re.fullmatch(r"[A-Za-z0-9_]{5,}", raw):
        return ("username", raw.lower())

    raise ValueError("Не схоже на t.me посилання або @username")


def _normalize_ref(s: str) -> str:
    kind, value = _parse_ref(s)
    if kind == "username":
        return f"https://t.me/{value}"
    return f"https://t.me/+{value}"


def _short_label(url: str) -> str:
    try:
        kind, value = _parse_ref(url)
        if kind == "username":
            return f"@{value}"
        return f"+{value[:8]}..."
    except Exception:
        return url


async def _chat_display_name(client: TelegramClient, destination: str, cache: Dict[str, str]) -> str:
    cached = cache.get(destination)
    if cached:
        return cached
    name = _short_label(destination)
    try:
        ent = await client.get_entity(destination)
        title = getattr(ent, "title", None)
        if title:
            name = str(title)
        else:
            first_name = getattr(ent, "first_name", None) or ""
            last_name = getattr(ent, "last_name", None) or ""
            full = f"{first_name} {last_name}".strip()
            if full:
                name = full
    except Exception:
        pass
    cache[destination] = name
    return name


async def _route_names(client: TelegramClient, routes: List[Dict], cache: Dict[str, str]) -> List[str]:
    out: List[str] = []
    for route in routes:
        dst = str(route.get("destination", "")).strip()
        out.append(await _chat_display_name(client, dst, cache))
    return out


def _load_routes() -> Dict:
    if not ROUTES_PATH.exists():
        if ROUTES_BACKUP_PATH.exists():
            data = json.loads(ROUTES_BACKUP_PATH.read_text(encoding="utf-8"))
        else:
            return {"routes": []}
    else:
        try:
            data = json.loads(ROUTES_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            if not ROUTES_BACKUP_PATH.exists():
                raise
            data = json.loads(ROUTES_BACKUP_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("routes"), list):
        raise ValueError("routes.json має формат {'routes': [...]}.")
    return data


def _save_routes(data: Dict) -> None:
    if ROUTES_PATH.exists():
        current = ROUTES_PATH.read_text(encoding="utf-8")
        try:
            json.loads(current)
        except json.JSONDecodeError:
            pass
        else:
            ROUTES_BACKUP_PATH.write_text(current, encoding="utf-8")

    tmp = ROUTES_PATH.with_suffix(".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with tmp.open("w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(ROUTES_PATH)

    dir_fd = os.open(str(ROOT), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _routes_text(routes: List[Dict], route_names: List[str]) -> str:
    if not routes:
        return "Маршрутів поки немає."
    lines = ["Маршрути:"]
    for i, route in enumerate(routes, start=1):
        dst = route_names[i - 1] if i - 1 < len(route_names) else str(route.get("destination", "")).strip()
        src = route.get("sources") or []
        lines.append(f"{i}. {dst} (джерел: {len(src)})")
    return "\n".join(lines)


def _routes_buttons(prefix: str, routes: List[Dict], route_names: List[str]):
    rows = []
    for i, route in enumerate(routes, start=1):
        dst = route_names[i - 1] if i - 1 < len(route_names) else str(route.get("destination", "")).strip()
        src = route.get("sources") or []
        title = f"{i}) {dst} [{len(src)}]"
        rows.append([Button.inline(title[:60], data=f"{prefix}:{i-1}".encode())])
    rows.append([Button.inline("⬅️ Меню", data=b"menu")])
    return rows


def _menu_buttons():
    return [
        [Button.inline("➕ Додати джерело", data=b"m_add_src")],
        [Button.inline("➖ Видалити джерело", data=b"m_remove_src")],
        [Button.inline("📚 Показати джерела", data=b"m_list_src")],
        [Button.inline("📋 Маршрути", data=b"m_routes")],
        [Button.inline("ℹ️ Хто така Eve?", data=b"m_about")],
    ]


def _routes_screen_buttons():
    return [
        [Button.inline("➕ Створити маршрут", data=b"m_add_route")],
        [Button.inline("➖ Видалити маршрут", data=b"m_remove_route")],
        [Button.inline("📚 Показати джерела", data=b"m_list_src")],
        [Button.inline("⬅️ Меню", data=b"menu")],
    ]


def _about_text() -> str:
    return (
        "**Eve** — бот, який керує тим, звідки брати пости і куди їх пересилати.\n\n"
        "**Маршрут** — це чат, куди Eve відправляє знайдені пости.\n"
        "Наприклад: чат для фінансів, саморозвитку або підприємництва.\n\n"
        "**Джерело** — це канал або чат, звідки Eve бере пости.\n"
        "До одного маршруту можна підключити багато джерел.\n\n"
        "**Що можна робити через Eve:**\n"
        "• створювати маршрути\n"
        "• додавати джерела до маршруту\n"
        "• видаляти джерела\n"
        "• дивитись, які джерела вже підключені\n\n"
        "**Як додати нове джерело:**\n"
        "1. Натисни `Додати джерело`.\n"
        "2. Надішли посилання на канал або чат.\n"
        "3. Обери маршрут, куди мають падати пости.\n\n"
        "**Як створити маршрут:**\n"
        "1. Натисни `Маршрути`.\n"
        "2. Натисни `Створити маршрут`.\n"
        "3. Надішли посилання на чат-маршрут.\n\n"
        "**Важливо для маршруту:**\n"
        "• маршрут має бути Telegram-чатом\n"
        "• у маршруті Eve і `@elsa_mi` мають бути адмінами\n"
    )


def _acquire_lock() -> None:
    if LOCK_PATH.exists():
        old_pid_text = LOCK_PATH.read_text(encoding="utf-8").strip()
        if old_pid_text.isdigit():
            old_pid = int(old_pid_text)
            try:
                os.kill(old_pid, 0)
            except OSError:
                LOCK_PATH.unlink(missing_ok=True)
            else:
                raise SystemExit(
                    f"manager_bot вже запущений (pid={old_pid}). Зупини старий процес або видали {LOCK_PATH.name}"
                )
    LOCK_PATH.write_text(str(os.getpid()), encoding="utf-8")


def _release_lock() -> None:
    LOCK_PATH.unlink(missing_ok=True)


def _is_active_owner() -> bool:
    try:
        pid_txt = LOCK_PATH.read_text(encoding="utf-8").strip()
        return pid_txt == str(os.getpid())
    except Exception:
        return False


def _load_admin_ids() -> set:
    load_dotenv(ENV_PATH if ENV_PATH.exists() else None, override=True)
    raw = os.getenv("BOT_ADMINS", "") or ""
    return {int(x.strip()) for x in raw.split(",") if x.strip().isdigit()}


async def _check_access(event) -> bool:
    # Якщо запущено кілька інстансів, відповідає тільки власник lock.
    if not _is_active_owner():
        return False
    # Керування ботом лише в приватному чаті з ботом.
    if not getattr(event, "is_private", False):
        return False
    admin_ids = _load_admin_ids()
    if not admin_ids:
        return True
    if event.sender_id in admin_ids:
        return True
    if isinstance(event, events.CallbackQuery.Event):
        await event.answer("Немає доступу", alert=True)
    else:
        await event.respond(f"Немає доступу. Ваш user_id={event.sender_id}", link_preview=False)
    return False


async def main() -> None:
    load_dotenv(ENV_PATH if ENV_PATH.exists() else None)

    api_id = int(os.getenv("API_ID", "0") or "0")
    api_hash = os.getenv("API_HASH", "") or ""
    bot_token = os.getenv("BOT_TOKEN", "") or ""
    if api_id <= 0 or not api_hash:
        raise SystemExit("Заповніть API_ID та API_HASH у .env")
    if not bot_token:
        raise SystemExit("Заповніть BOT_TOKEN у .env")

    _acquire_lock()

    user_state: Dict[int, Dict[str, str]] = {}
    route_name_cache: Dict[str, str] = {}

    client = TelegramClient(str(ROOT / "manager_bot"), api_id, api_hash)
    while True:
        try:
            await client.start(bot_token=bot_token)
            break
        except FloodWaitError as e:
            wait_s = int(getattr(e, "seconds", 60))
            print(f"manager_bot flood wait на старті: чекаю {wait_s} сек")
            await asyncio.sleep(wait_s + 1)
    me = await client.get_me()
    print(
        f"manager_bot запущено: @{getattr(me, 'username', '')} id={getattr(me, 'id', '')} admins={sorted(_load_admin_ids()) if _load_admin_ids() else 'ANY'}"
    )

    async def reply_np(event, text: str, buttons=None, parse_mode=None):
        await event.respond(text, buttons=buttons, link_preview=False, parse_mode=parse_mode)

    async def edit_np(event, text: str, buttons=None, parse_mode=None):
        await event.edit(text, buttons=buttons, link_preview=False, parse_mode=parse_mode)

    async def show_menu(event, text: str = "Обери дію:"):
        if isinstance(event, events.CallbackQuery.Event):
            await edit_np(event, text, buttons=_menu_buttons())
        else:
            await reply_np(event, text, buttons=_menu_buttons())

    @client.on(events.NewMessage(pattern=r"^/(?:start|menu|help)(?:@\w+)?$"))
    async def cmd_start(event):
        if not await _check_access(event):
            return
        user_state.pop(event.sender_id, None)
        await show_menu(event, "Обери дію:")

    @client.on(events.NewMessage(pattern=r"^/ping(?:@\w+)?$"))
    @client.on(events.NewMessage(pattern=r"^/whoami(?:@\w+)?$"))
    async def cmd_ping(event):
        admin_ids = _load_admin_ids()
        await reply_np(
            event,
            f"ok\nsender_id={event.sender_id}\nchat_id={event.chat_id}\nadmins={sorted(admin_ids) if admin_ids else 'ANY'}"
        )

    @client.on(events.CallbackQuery())
    async def on_click(event):
        if not await _check_access(event):
            return

        data = event.data.decode("utf-8", errors="ignore")
        sender_id = event.sender_id
        routes = _load_routes().get("routes", [])
        names = await _route_names(client, routes, route_name_cache)

        if data == "menu":
            user_state.pop(sender_id, None)
            await show_menu(event, "Обери дію:")
            return

        if data == "m_routes":
            await edit_np(event, _routes_text(routes, names), buttons=_routes_screen_buttons())
            return

        if data == "m_about":
            await edit_np(
                event,
                _about_text(),
                buttons=[[Button.inline("⬅️ Меню", data=b"menu")]],
                parse_mode="md",
            )
            return

        if data == "m_add_src":
            user_state[sender_id] = {"mode": "wait_add_link"}
            await edit_np(
                event,
                "Надішли ОДНЕ посилання на джерело (канал/чат, звідки парсимо).\n"
                "Приклад: https://t.me/stavky_cs",
                buttons=[[Button.inline("⬅️ Меню", data=b"menu")]],
            )
            return

        if data == "m_add_route":
            user_state[sender_id] = {"mode": "wait_route_link"}
            await edit_np(
                event,
                "Створення маршруту.\n\n"
                "Перед створенням перевір:\n"
                "• маршрут має бути саме Telegram-чатом\n"
                "• у маршруті мають бути адмінами Eve і @elsa_mi\n\n"
                "Після цього надішли ОДНЕ посилання на маршрут.\n"
                "Приклад: https://t.me/my_target_chat",
                buttons=[[Button.inline("⬅️ Меню", data=b"menu")]],
            )
            return

        if data == "m_remove_route":
            if not routes:
                await event.answer("Маршрутів немає", alert=True)
                await show_menu(event)
                return
            await edit_np(
                event,
                "Обери маршрут для видалення:",
                buttons=_routes_buttons("delr", routes, names),
            )
            return

        if data == "m_list_src":
            if not routes:
                await event.answer("Маршрутів немає", alert=True)
                await show_menu(event)
                return
            await edit_np(event, "Обери маршрут:", buttons=_routes_buttons("ls", routes, names))
            return

        if data == "m_remove_src":
            if not routes:
                await event.answer("Маршрутів немає", alert=True)
                await show_menu(event)
                return
            await edit_np(
                event,
                "Обери маршрут, де видаляти джерело:",
                buttons=_routes_buttons("rmr", routes, names),
            )
            return

        if data.startswith("ls:"):
            idx = int(data.split(":", 1)[1])
            if idx < 0 or idx >= len(routes):
                await event.answer("Маршрут не знайдено", alert=True)
                return
            route = routes[idx]
            route_name = names[idx] if idx < len(names) else route.get("destination")
            sources = route.get("sources") or []
            if not sources:
                text = f"У «{route_name}» немає джерел."
            else:
                lines = [f"Джерела для «{route_name}»:"]
                for i, src in enumerate(sources, start=1):
                    lines.append(f"{i}. {src}")
                text = "\n".join(lines)
            await edit_np(
                event,
                text,
                buttons=[[Button.inline("⬅️ Назад", data=b"m_list_src")], [Button.inline("⬅️ Меню", data=b"menu")]],
            )
            return

        if data.startswith("rmr:"):
            route_idx = int(data.split(":", 1)[1])
            if route_idx < 0 or route_idx >= len(routes):
                await event.answer("Маршрут не знайдено", alert=True)
                return

            route = routes[route_idx]
            route_name = names[route_idx] if route_idx < len(names) else route.get("destination")
            sources = route.get("sources") or []
            if not sources:
                await edit_np(
                    event,
                    f"У «{route_name}» немає джерел.",
                    buttons=[[Button.inline("⬅️ Назад", data=b"m_remove_src")], [Button.inline("⬅️ Меню", data=b"menu")]],
                )
                return

            rows = []
            for s_idx, src in enumerate(sources):
                label = f"{s_idx+1}) {_short_label(src)}"
                rows.append([Button.inline(label[:60], data=f"rms:{route_idx}:{s_idx}".encode())])
            rows.append([Button.inline("⬅️ Назад", data=b"m_remove_src")])
            rows.append([Button.inline("⬅️ Меню", data=b"menu")])
            await edit_np(event, f"Обери джерело для видалення з «{route_name}»:", buttons=rows)
            return

        if data.startswith("rms:"):
            _, route_idx_s, src_idx_s = data.split(":", 2)
            route_idx = int(route_idx_s)
            src_idx = int(src_idx_s)

            data_obj = _load_routes()
            routes2 = data_obj.get("routes", [])
            if route_idx < 0 or route_idx >= len(routes2):
                await event.answer("Маршрут не знайдено", alert=True)
                return

            sources = routes2[route_idx].get("sources") or []
            if src_idx < 0 or src_idx >= len(sources):
                await event.answer("Джерело не знайдено", alert=True)
                return

            removed = sources.pop(src_idx)
            routes2[route_idx]["sources"] = sources
            _save_routes(data_obj)
            names2 = await _route_names(client, routes2, route_name_cache)
            route_name = names2[route_idx] if route_idx < len(names2) else routes2[route_idx].get("destination")
            await edit_np(
                event,
                f"Готово. Видалено:\n{removed}\n\nМаршрут: «{route_name}»",
                buttons=[[Button.inline("⬅️ Меню", data=b"menu")]],
            )
            return

        if data.startswith("delr:"):
            route_idx = int(data.split(":", 1)[1])
            data_obj = _load_routes()
            routes2 = data_obj.get("routes", [])
            names2 = await _route_names(client, routes2, route_name_cache)
            if route_idx < 0 or route_idx >= len(routes2):
                await event.answer("Маршрут не знайдено", alert=True)
                return
            route_name = names2[route_idx] if route_idx < len(names2) else routes2[route_idx].get("destination")
            removed = routes2.pop(route_idx)
            _save_routes(data_obj)
            route_name_cache.pop(str(removed.get("destination", "")).strip(), None)
            await edit_np(
                event,
                f"Маршрут видалено: «{route_name}»",
                buttons=[[Button.inline("⬅️ Маршрути", data=b"m_routes")], [Button.inline("⬅️ Меню", data=b"menu")]],
            )
            return

        if data.startswith("addto:"):
            idx = int(data.split(":", 1)[1])
            state = user_state.get(sender_id) or {}
            source = state.get("source")
            if not source:
                await event.answer("Спочатку надішли source-лінк", alert=True)
                await show_menu(event)
                return

            data_obj = _load_routes()
            routes2 = data_obj.get("routes", [])
            if idx < 0 or idx >= len(routes2):
                await event.answer("Маршрут не знайдено", alert=True)
                return

            sources = routes2[idx].setdefault("sources", [])
            norm_sources = set()
            for s in sources:
                try:
                    norm_sources.add(_normalize_ref(str(s)))
                except ValueError:
                    continue

            if source in norm_sources:
                user_state.pop(sender_id, None)
                names2 = await _route_names(client, routes2, route_name_cache)
                route_name = names2[idx] if idx < len(names2) else routes2[idx].get("destination")
                await edit_np(
                    event,
                    f"Це джерело вже є в маршруті:\n«{route_name}»\n\n{source}",
                    buttons=[[Button.inline("⬅️ Меню", data=b"menu")]],
                )
                return

            sources.append(source)
            _save_routes(data_obj)
            user_state.pop(sender_id, None)
            names2 = await _route_names(client, routes2, route_name_cache)
            route_name = names2[idx] if idx < len(names2) else routes2[idx].get("destination")
            await edit_np(
                event,
                f"Готово. Додано джерело:\n{source}\n\nУ маршрут:\n«{route_name}»",
                buttons=[[Button.inline("⬅️ Меню", data=b"menu")]],
            )
            return

    @client.on(events.NewMessage(incoming=True))
    async def on_text(event):
        if not await _check_access(event):
            return
        if not event.raw_text or event.raw_text.startswith("/"):
            return

        state = user_state.get(event.sender_id)
        if not state:
            return

        if state.get("mode") == "wait_add_link":
            try:
                source = _normalize_ref(event.raw_text.strip())
            except ValueError as e:
                await reply_np(event, f"Помилка: {e}\nНадішли коректне посилання або /menu")
                return

            routes = _load_routes().get("routes", [])
            names = await _route_names(client, routes, route_name_cache)
            if not routes:
                user_state.pop(event.sender_id, None)
                await reply_np(event, "Немає маршрутів. Спершу додай маршрут у routes.json")
                return

            user_state[event.sender_id] = {"mode": "wait_add_route", "source": source}
            await reply_np(
                event,
                f"Ок, source: {source}\n\n"
                "Тепер обери маршрут.",
                buttons=_routes_buttons("addto", routes, names),
            )
            return

        if state.get("mode") == "wait_route_link":
            try:
                route_link = _normalize_ref(event.raw_text.strip())
            except ValueError as e:
                await reply_np(event, f"Помилка: {e}\nНадішли коректне посилання на маршрут або /menu")
                return

            data_obj = _load_routes()
            routes2 = data_obj.get("routes", [])

            normalized_existing = set()
            for r in routes2:
                try:
                    normalized_existing.add(_normalize_ref(str(r.get("destination", ""))))
                except Exception:
                    continue

            if route_link in normalized_existing:
                user_state.pop(event.sender_id, None)
                await reply_np(event, f"Такий маршрут вже існує:\n{route_link}")
                return

            routes2.append({"destination": route_link, "sources": []})
            _save_routes(data_obj)
            route_name_cache.pop(route_link, None)
            user_state.pop(event.sender_id, None)
            await reply_np(
                event,
                f"Готово. Маршрут створено:\n{route_link}\n\nТепер у нього можна додавати джерела через «➕ Додати джерело».",
                buttons=[[Button.inline("⬅️ Маршрути", data=b"m_routes")], [Button.inline("⬅️ Меню", data=b"menu")]],
            )
            return

    try:
        await client.run_until_disconnected()
    finally:
        _release_lock()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        _release_lock()
