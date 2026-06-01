#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

from dotenv import load_dotenv
from telethon import TelegramClient, utils
from telethon.errors import (
    ChannelPrivateError,
    ChatForwardsRestrictedError,
    ChatWriteForbiddenError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    MessageIdInvalidError,
    UserBannedInChannelError,
    UserAlreadyParticipantError,
)
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest


ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"
SOURCES_PATH = ROOT / "sources.txt"
ROUTES_PATH = ROOT / "routes.json"
ROUTES_BACKUP_PATH = ROOT / "routes.json.bak"


@dataclass(frozen=True)
class TargetRef:
    raw: str
    kind: str  # "username" | "invite"
    value: str


@dataclass
class RouteConfig:
    destination_raw: str
    sources_raw: List[str]


@dataclass
class SourceRuntime:
    raw: str
    key: str
    entity: object
    active: bool = True


@dataclass
class RouteRuntime:
    destination_raw: str
    destination_key: str
    destination_entity: object
    sources: Dict[str, SourceRuntime] = field(default_factory=dict)
    active: bool = True


def _parse_tme_ref(s: str) -> TargetRef:
    raw = s.strip()
    if not raw:
        raise ValueError("Порожній рядок")

    if raw.startswith("@"):
        return TargetRef(raw=raw, kind="username", value=raw[1:])

    raw2 = re.sub(r"^tg://resolve\?domain=", "https://t.me/", raw)
    if raw2.startswith("http://"):
        raw2 = "https://" + raw2[len("http://") :]

    m = re.search(r"(?:https?://)?t\.me/(.+)$", raw2)
    if not m:
        if re.fullmatch(r"[A-Za-z0-9_]{5,}", raw):
            return TargetRef(raw=raw, kind="username", value=raw)
        raise ValueError(f"Не схоже на t.me посилання або @username: {raw}")

    path = m.group(1).strip()
    path = path.split("?")[0].strip("/")

    if path.startswith("joinchat/"):
        invite = path.split("/", 1)[1]
        return TargetRef(raw=raw, kind="invite", value=invite)

    if path.startswith("+"):
        return TargetRef(raw=raw, kind="invite", value=path[1:])

    username = path.split("/")[0]
    return TargetRef(raw=raw, kind="username", value=username)


def _read_sources_legacy(path: Path) -> List[str]:
    if not path.exists():
        return []
    out: List[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.append(line)
    return out


def _dedupe_keep_order(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _load_route_configs(routes_path: Path, *, legacy_destination: str) -> List[RouteConfig]:
    if routes_path.exists():
        try:
            data = json.loads(routes_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            if not ROUTES_BACKUP_PATH.exists():
                raise
            data = json.loads(ROUTES_BACKUP_PATH.read_text(encoding="utf-8"))
        routes_data = data.get("routes") if isinstance(data, dict) else None
        if not isinstance(routes_data, list):
            raise ValueError("routes.json: очікується формат {'routes': [...]}.")

        configs: List[RouteConfig] = []
        for i, route in enumerate(routes_data, start=1):
            if not isinstance(route, dict):
                raise ValueError(f"routes.json: route #{i} має бути об'єктом.")
            destination = (route.get("destination") or "").strip()
            sources = route.get("sources")
            if not destination:
                raise ValueError(f"routes.json: route #{i} без destination.")
            if not isinstance(sources, list):
                raise ValueError(f"routes.json: route #{i} sources має бути списком.")
            src_list = _dedupe_keep_order([str(x).strip() for x in sources if str(x).strip()])
            configs.append(RouteConfig(destination_raw=destination, sources_raw=src_list))

        if not configs:
            raise ValueError("routes.json: список routes порожній.")
        return configs

    # Legacy fallback: один DESTINATION + sources.txt
    if not legacy_destination:
        raise FileNotFoundError("Не знайдено routes.json і не заповнено DESTINATION у .env")
    legacy_sources = _read_sources_legacy(SOURCES_PATH)
    if not legacy_sources:
        raise FileNotFoundError("Не знайдено routes.json, а sources.txt порожній.")
    return [RouteConfig(destination_raw=legacy_destination, sources_raw=legacy_sources)]


async def _resolve_entity(client: TelegramClient, ref: TargetRef, *, allow_join: bool):
    if ref.kind == "username":
        username = ref.value
        try:
            return await client.get_entity(username)
        except Exception:
            if not allow_join:
                raise
            await client(JoinChannelRequest(username))
            return await client.get_entity(username)

    if ref.kind == "invite":
        try:
            chk = await client(CheckChatInviteRequest(ref.value))
            if getattr(chk, "chat", None):
                return chk.chat
        except (InviteHashInvalidError, InviteHashExpiredError):
            raise RuntimeError(f"Невалідний/прострочений інвайт: {ref.raw}")
        except Exception:
            pass

        if not allow_join:
            raise RuntimeError(
                f"Для інвайт-лінку потрібно ALLOW_JOIN=1 (щоб приєднатися): {ref.raw}"
            )

        try:
            updates = await client(ImportChatInviteRequest(ref.value))
        except UserAlreadyParticipantError:
            chk = await client(CheckChatInviteRequest(ref.value))
            if getattr(chk, "chat", None):
                return chk.chat
            raise RuntimeError(f"Не вдалося резолвнути інвайт-чат: {ref.raw}")
        except (InviteHashInvalidError, InviteHashExpiredError) as e:
            raise RuntimeError(f"Невалідний/прострочений інвайт: {ref.raw}") from e

        if getattr(updates, "chats", None):
            return updates.chats[0]
        raise RuntimeError(f"Не вдалося отримати entity з інвайт-лінку: {ref.raw}")

    raise ValueError(f"Невідомий тип референсу: {ref}")


def _message_caption(messages: List) -> str:
    for msg in messages:
        text = getattr(msg, "message", None) or ""
        if text:
            return text
    return ""


def _group_messages(messages: List) -> List[List]:
    groups: List[List] = []
    current: List = []
    current_grouped_id = None

    for msg in messages:
        grouped_id = getattr(msg, "grouped_id", None)
        if grouped_id and current and grouped_id == current_grouped_id:
            current.append(msg)
            continue

        if current:
            groups.append(current)
        current = [msg]
        current_grouped_id = grouped_id

    if current:
        groups.append(current)
    return groups


async def _copy_messages_with_retry(messages: List, destination, *, log: logging.Logger) -> None:
    media_messages = [msg for msg in messages if getattr(msg, "media", None) is not None]
    text = _message_caption(messages)

    if media_messages:
        media = [msg.media for msg in media_messages]
        while media:
            chunk = media[:10]
            media = media[10:]
            await media_messages[0].client.send_file(
                destination,
                chunk if len(chunk) > 1 else chunk[0],
                caption=text or None,
            )
            text = ""
        return

    if text:
        await messages[0].client.send_message(destination, text, link_preview=False)
        return

    log.warning(
        "Пропускаю protected повідомлення без тексту/медіа: chat_id=%s message_ids=%s",
        getattr(messages[0], "chat_id", None),
        [getattr(msg, "id", None) for msg in messages],
    )


async def _forward_with_retry(messages, destination, *, log: logging.Logger) -> None:
    if not isinstance(messages, list):
        messages = [messages]

    while True:
        try:
            client = messages[0].client
            ids = [msg.id for msg in messages]
            await client.forward_messages(destination, ids, from_peer=messages[0].peer_id)
            return
        except ChatForwardsRestrictedError:
            await _copy_messages_with_retry(messages, destination, log=log)
            return
        except (UserBannedInChannelError, ChatWriteForbiddenError) as e:
            raise RuntimeError(
                "Немає прав на відправку в destination. "
                "Додайте акаунт у чат/канал і дайте право писати."
            ) from e
        except FloodWaitError as e:
            wait_s = int(getattr(e, "seconds", 1))
            log.warning("FloodWait: чекаю %s сек...", wait_s)
            await asyncio.sleep(wait_s + 1)
        except MessageIdInvalidError:
            log.warning(
                "Пропускаю нефорвардне повідомлення: chat_id=%s message_ids=%s",
                getattr(messages[0], "chat_id", None),
                [getattr(msg, "id", None) for msg in messages],
            )
            return


def _pair_key(destination_key: str, source_key: str) -> str:
    return f"{destination_key}|{source_key}"


async def _sync_routes(
    client: TelegramClient,
    route_configs: List[RouteConfig],
    routes_runtime: Dict[str, RouteRuntime],
    state: Dict[str, int],
    *,
    allow_join: bool,
    log: logging.Logger,
) -> None:
    desired_destinations = {cfg.destination_raw for cfg in route_configs}

    # Видаляємо маршрути, яких вже нема в конфігу.
    removed = [dest for dest in routes_runtime.keys() if dest not in desired_destinations]
    for dest in removed:
        runtime = routes_runtime.pop(dest)
        for src in runtime.sources.values():
            state.pop(_pair_key(runtime.destination_key, src.key), None)
        log.info("Маршрут видалено з runtime: %s", dest)

    for cfg in route_configs:
        runtime = routes_runtime.get(cfg.destination_raw)

        if runtime is None:
            destination_ref = _parse_tme_ref(cfg.destination_raw)
            destination_entity = await _resolve_entity(client, destination_ref, allow_join=allow_join)
            destination_key = str(utils.get_peer_id(destination_entity))
            runtime = RouteRuntime(
                destination_raw=cfg.destination_raw,
                destination_key=destination_key,
                destination_entity=destination_entity,
            )
            routes_runtime[cfg.destination_raw] = runtime
            log.info(
                "Маршрут активовано: destination=%s (peer_id=%s)",
                cfg.destination_raw,
                destination_key,
            )

        desired_sources = set(cfg.sources_raw)

        # Прибираємо джерела, яких більше нема в маршруті
        to_remove = [raw for raw, src_rt in runtime.sources.items() if raw not in desired_sources]
        for raw in to_remove:
            src_rt = runtime.sources.pop(raw)
            state.pop(_pair_key(runtime.destination_key, src_rt.key), None)
            log.info("Джерело прибрано: destination=%s source=%s", runtime.destination_raw, raw)

        # Додаємо нові джерела
        for source_raw in cfg.sources_raw:
            if source_raw in runtime.sources:
                runtime.sources[source_raw].active = True
                continue

            source_ref = _parse_tme_ref(source_raw)
            source_entity = await _resolve_entity(client, source_ref, allow_join=allow_join)
            source_key = str(utils.get_peer_id(source_entity))
            source_rt = SourceRuntime(raw=source_raw, key=source_key, entity=source_entity)
            runtime.sources[source_raw] = source_rt

            latest = await client.get_messages(source_entity, limit=1)
            baseline_id = int(latest[0].id) if latest else 0
            state[_pair_key(runtime.destination_key, source_key)] = baseline_id

            log.info(
                "Source baseline: destination=%s source=%s source_peer_id=%s last_id=%s",
                runtime.destination_raw,
                source_raw,
                source_key,
                baseline_id,
            )


async def _poll_routes(
    client: TelegramClient,
    routes_runtime: Dict[str, RouteRuntime],
    state: Dict[str, int],
    poll_state: Dict[str, int],
    *,
    log: logging.Logger,
    batch_size: int,
) -> None:
    targets = []
    for runtime in routes_runtime.values():
        if runtime.active:
            for src in runtime.sources.values():
                if src.active:
                    targets.append((runtime, src))

    if not targets:
        return

    cursor = int(poll_state.get("cursor", 0)) % len(targets)
    batch_size = max(1, min(batch_size, len(targets)))
    batch = [targets[(cursor + i) % len(targets)] for i in range(batch_size)]
    poll_state["cursor"] = (cursor + batch_size) % len(targets)

    for runtime, src in batch:
        pair = _pair_key(runtime.destination_key, src.key)
        last_id = int(state.get(pair, 0))

        try:
            new_messages = []
            async for msg in client.iter_messages(
                src.entity,
                min_id=last_id,
                reverse=True,
                limit=20,
            ):
                if msg is None or msg.id is None:
                    continue
                if getattr(msg, "action", None) is not None:
                    continue
                if msg.id <= last_id:
                    continue
                new_messages.append(msg)

            for group in _group_messages(new_messages):
                group_ids = [int(msg.id) for msg in group]
                log.info(
                    "New post: source=%s msg_ids=%s -> destination=%s",
                    src.key,
                    group_ids,
                    runtime.destination_key,
                )
                await _forward_with_retry(group, runtime.destination_entity, log=log)
                last_id = max(group_ids)
                state[pair] = last_id
                log.info(
                    "Forwarded: source=%s msg_ids=%s -> destination=%s",
                    src.key,
                    group_ids,
                    runtime.destination_key,
                )
        except ChannelPrivateError:
            src.active = False
            log.warning(
                "Вимикаю джерело для цього маршруту: destination=%s source=%s (private/banned)",
                runtime.destination_raw,
                src.raw,
            )
        except RuntimeError as e:
            log.error(
                "Помилка destination для маршруту %s: %s",
                runtime.destination_raw,
                e,
            )
        except Exception:
            log.exception(
                "Помилка опитування: destination=%s source=%s",
                runtime.destination_raw,
                src.raw,
            )


async def main() -> None:
    load_dotenv(ENV_PATH if ENV_PATH.exists() else None)

    api_id = int(os.getenv("API_ID", "0") or "0")
    api_hash = os.getenv("API_HASH", "") or ""
    session_name = os.getenv("SESSION_NAME", "tg_aggregator") or "tg_aggregator"
    allow_join = (os.getenv("ALLOW_JOIN", "1") or "1").lower() in ("1", "true", "yes", "y")
    poll_interval = float(os.getenv("POLL_INTERVAL", "30") or "30")
    poll_batch_size = int(os.getenv("POLL_BATCH_SIZE", "5") or "5")
    routes_reload_interval = float(os.getenv("ROUTES_RELOAD_INTERVAL", "60") or "60")
    log_level = (os.getenv("LOG_LEVEL", "INFO") or "INFO").upper()
    legacy_destination = os.getenv("DESTINATION", "") or ""

    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    log = logging.getLogger("tg_aggregator")

    if api_id <= 0 or not api_hash:
        raise SystemExit("Заповніть API_ID та API_HASH у .env.")

    client = TelegramClient(str(ROOT / session_name), api_id, api_hash)
    await client.start()

    routes_runtime: Dict[str, RouteRuntime] = {}
    state: Dict[str, int] = {}
    poll_state: Dict[str, int] = {"cursor": 0}
    routes_mtime: float = -1.0
    last_reload_ts: float = 0.0

    log.info("Запущено. Маршрути: %s", ROUTES_PATH)

    while True:
        try:
            now = asyncio.get_running_loop().time()
            must_reload = False

            if ROUTES_PATH.exists():
                mtime = ROUTES_PATH.stat().st_mtime
                if mtime != routes_mtime:
                    routes_mtime = mtime
                    must_reload = True
            elif not routes_runtime:
                # Legacy fallback якщо routes.json відсутній
                must_reload = True

            if (now - last_reload_ts) >= routes_reload_interval and not routes_runtime:
                must_reload = True

            if must_reload:
                configs = _load_route_configs(ROUTES_PATH, legacy_destination=legacy_destination)
                await _sync_routes(
                    client,
                    configs,
                    routes_runtime,
                    state,
                    allow_join=allow_join,
                    log=log,
                )
                last_reload_ts = now
                log.info("Маршрути синхронізовано: %s", len(routes_runtime))

            if routes_runtime:
                await _poll_routes(
                    client,
                    routes_runtime,
                    state,
                    poll_state,
                    log=log,
                    batch_size=poll_batch_size,
                )
            else:
                log.warning("Немає активних маршрутів. Очікую на конфіг...")

        except Exception:
            log.exception("Помилка головного циклу")

        await asyncio.sleep(poll_interval)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
