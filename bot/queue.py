"""Очередь задач и воркеры.

Один воркер = одна параллельная закачка. На Pi больше двух смысла нет:
упрёмся в сеть и SD-карту, а инста ещё и обидится на частые запросы.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path

from accounts import crypto
from bot import alerts, texts
from bot.sender import cleanup, send_from_cache, send_media
from common.config import TMP_DIR
from db import storage
from downloaders import instagram, twitter
from downloaders.base import (ACCOUNT_FATAL, E_LOGIN, E_NOT_FOUND, E_PRIVATE, E_RATE, E_TIMEOUT,
                               E_UNKNOWN, DownloadError, check_sizes)

log = logging.getLogger(__name__)

task_queue: asyncio.Queue[int] = asyncio.Queue()

DOWNLOADERS = {"instagram": instagram.download, "twitter": twitter.download}


async def enqueue(task_id: int) -> None:
    await task_queue.put(task_id)


def purge_tmp(max_age_min: int = 30) -> int:
    """Метёлка по tmp: и на старте, и периодически."""
    removed = 0
    cutoff = time.time() - max_age_min * 60
    for path in TMP_DIR.glob("task_*"):
        try:
            if path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except FileNotFoundError:
            continue
    return removed


def _is_waiting(task: dict) -> bool:
    """Задача уже стояла в ожидании доступа: это повторная проверка, а не первая попытка."""
    return task["expires_at"] is not None


async def _resolve_account(bot, task: dict) -> dict | None:
    """Инсте аккаунт нужен, твиттеру — по желанию."""
    source = task["source"]
    if _is_waiting(task) and task["account_id"]:
        # Проверяем тем аккаунтом, с которого просили подписаться. Отдыхает — подождём его.
        pinned = storage.get_account(task["account_id"])
        if pinned and pinned["status"] in ("active", "cooldown"):
            return storage.pick_account(source, only=pinned["id"])
    account = (storage.pick_account(source, exclude=_no_access.get(task["id"], ()), for_user=task["target_user"])
               or storage.pick_account(source))
    if account is None and source == "instagram":
        if not storage.has_active_accounts("instagram"):
            await alerts.no_accounts(bot, "instagram")
    return account


E_NO_ACCOUNT = "NO_ACCOUNT"

# Без входа инста не отдаёт сторис и хайлайты вообще — не тратим запрос.
NEEDS_LOGIN = {"story", "highlight"}
# Эти ошибки аккаунт не исправит: удалённый пост удалён для всех.
ANON_FINAL = {E_NOT_FOUND}
ANON_RATE_PAUSE = 30 * 60  # после rate limit анонимно не ходим полчаса

_anon_paused_until = 0.0
_needs_account: set[int] = set()  # задачи, которые уже не прошли анонимно
_no_access: dict[int, set[int]] = {}  # задача → аккаунты, которым закрытый профиль не открылся

# Во время ожидания эти ошибки временные: не бросаем задачу, а проверяем в следующий раз.
WAIT_ON = {E_PRIVATE, E_LOGIN, E_RATE, E_TIMEOUT, E_UNKNOWN, E_NO_ACCOUNT} | set(ACCOUNT_FATAL)


def _anon_allowed(task: dict) -> bool:
    return (task["source"] == "instagram"
            and task["media_kind"] not in NEEDS_LOGIN
            and task["id"] not in _needs_account
            and not _is_waiting(task)
            and time.time() >= _anon_paused_until
            and storage.get_bool("instagram_anon_first", True))


def _note_anon_failure(task_id: int, code: str) -> None:
    global _anon_paused_until
    _needs_account.add(task_id)
    if code == E_RATE:
        _anon_paused_until = time.time() + ANON_RATE_PAUSE
    storage.log("anon_failed", task_id=task_id, detail=code)
    log.info("задача %s: анонимно не вышло (%s), пробую с аккаунтом", task_id, code)


async def process(bot, task_id: int) -> None:
    task = storage.get_task(task_id)
    if not task or task["status"] not in ("queued", "running"):
        return

    chat_id = task["chat_id"]
    url = task["url"]
    caption = f"<a href=\"{url}\">источник</a>"

    storage.set_task_status(task_id, "running")

    # --- кэш ---
    if await send_from_cache(bot, chat_id, task["url_hash"], caption=None):
        storage.set_task_status(task_id, "done", files_sent=0)
        storage.log("served_from_cache", tg_id=task["tg_id"], task_id=task_id)
        return

    work_dir = TMP_DIR / f"task_{task_id}"
    download = DOWNLOADERS[task["source"]]
    account = None

    try:
        # --- сначала без аккаунта: публичное инста отдаёт и так, а аккаунты целее ---
        result = None
        if _anon_allowed(task):
            try:
                result = await download(url, work_dir, cookies=None)
                storage.log("downloaded_anon", task_id=task_id)
            except DownloadError as exc:
                if exc.code in ANON_FINAL:
                    raise
                _note_anon_failure(task_id, exc.code)
                cleanup(work_dir)

        # --- с аккаунтом: закрытые профили, 18+, сторис ---
        if result is None:
            account = await _resolve_account(bot, task)
            if account is None and task["source"] == "instagram":
                raise DownloadError(E_NO_ACCOUNT, "нет живого аккаунта")
            if account:
                with crypto.materialized(account["cookies_path"], save_back=True) as cookies:
                    result = await download(url, work_dir, cookies=cookies)
            else:
                result = await download(url, work_dir, cookies=None)

        check_sizes(result.items, storage.get_int("max_file_mb", 49))

        if _is_waiting(task):
            await bot.send_message(chat_id, texts.PENDING_GRANTED.format(id=task_id))
        if account:
            await _access_granted(task, account)

        sent, skipped = await send_media(
            bot, chat_id, result.items, task["url_hash"],
            caption=caption if len(result.items) == 1 else None,
            source=task["source"],
        )

        if sent == 0:
            raise DownloadError("SEND_FAILED", "ничего не удалось отправить")

        if skipped:
            await bot.send_message(chat_id, texts.PARTIAL_TOO_BIG.format(n=skipped))
        failed = len(result.items) - skipped - sent
        if failed > 0:
            await bot.send_message(chat_id, texts.PARTIAL_SEND_FAILED.format(n=failed))

        storage.set_task_status(task_id, "done", account_id=account["id"] if account else None,
                                files_sent=sent)
        if account:
            storage.touch_account(account["id"], ok=True)
        storage.log("downloaded", tg_id=task["tg_id"], task_id=task_id,
                    account_id=account["id"] if account else None,
                    detail=f"{sent} файл(ов)")

    except DownloadError as exc:
        await _handle_failure(bot, task, account, exc)
    except Exception as exc:  # неожиданное — не роняем воркер
        log.exception("задача %s упала", task_id)
        storage.set_task_status(task_id, "failed", error_code="CRASH", error_detail=str(exc)[:500])
        await bot.send_message(chat_id, texts.error_text("UNKNOWN"))
        await alerts.alert(bot, "crash", f"Задача #{task_id} упала: {exc}"[:300])
    finally:
        cleanup(work_dir)
        if storage.get_task(task_id)["status"] != "queued":
            _needs_account.discard(task_id)
            _no_access.pop(task_id, None)


async def _access_granted(task: dict, account: dict) -> None:
    """Профиль открылся: запоминаем аккаунт и сразу запускаем остальные задачи по этому профилю."""
    user = task["target_user"]
    if not user or storage.get_access_state(user, account["id"]) is None:
        return
    storage.set_access_state(user, account["id"], "granted")
    for other in storage.tasks_waiting_for(user, account["id"]):
        storage.set_task_status(other["id"], "queued")
        await enqueue(other["id"])


async def _wait_for_access(bot, task: dict, account: dict) -> None:
    """Закрытый профиль: ставим задачу в ожидание и просим владельца подписаться."""
    task_id, user = task["id"], task["target_user"]
    first = not _is_waiting(task)
    if first:
        storage.park_pending(task_id, account["id"], user)
    else:
        storage.repark_pending(task_id, account["id"])
    if user:
        storage.upsert_private_target(user, account["id"])
        storage.set_access_state(user, account["id"], "requested")
    days = storage.get_int("pending_ttl_days", 7)
    if first:
        storage.log("waiting_access", tg_id=task["tg_id"], task_id=task_id, account_id=account["id"], detail=user)
        await bot.send_message(task["chat_id"], texts.PENDING.format(id=task_id, days=days))
    if first or task["account_id"] != account["id"]:  # прежний аккаунт выбыл — подписаться надо с нового
        await alerts.alert(bot, f"follow_{account['id']}_{user or task['url_hash']}",
                           texts.FOLLOW_NEEDED.format(user=f" @{user}" if user else "", label=account["label"],
                                                      days=days, url=task["url"]), throttle=24 * 3600)


async def check_pending(bot) -> None:
    """Раз в несколько минут: снимаем просроченные ожидания и проверяем те, которым пора."""
    for task in storage.expire_old_tasks():
        storage.log("waiting_expired", tg_id=task["tg_id"], task_id=task["id"])
        try:
            await bot.send_message(task["chat_id"], texts.PENDING_EXPIRED.format(id=task["id"], url=task["url"]))
        except Exception as exc:  # юзер мог заблокировать бота
            log.warning("задача %s: не смог сказать, что ожидание кончилось: %s", task["id"], exc)

    covered: set[int] = set()
    for task in storage.due_pending_tasks():
        if task["id"] in covered:
            continue
        if not storage.is_allowed(task["tg_id"]):  # забанили, пока ждал
            storage.cancel_task(task["id"])
            continue
        # Один запрос на профиль: остальные его задачи ждут результата этой проверки.
        if task["target_user"]:
            for other in storage.tasks_waiting_for(task["target_user"], task["account_id"]):
                if other["id"] != task["id"]:
                    storage.repark_pending(other["id"])
                    covered.add(other["id"])
        storage.set_task_status(task["id"], "queued")
        await enqueue(task["id"])


async def _handle_failure(bot, task: dict, account: dict | None, exc: DownloadError) -> None:
    task_id, chat_id = task["id"], task["chat_id"]
    code = exc.code

    # Аккаунт умер — выводим из пула, задачу возвращаем в очередь на другой аккаунт.
    if account and code in ACCOUNT_FATAL:
        storage.set_account_status(account["id"], "expired" if code == "AUTH_EXPIRED" else "blocked",
                                   note=exc.detail[:200])
        await alerts.account_died(bot, account, code)
        if storage.pick_account(task["source"]):
            storage.set_task_status(task_id, "queued")
            await enqueue(task_id)
            storage.log("retry_other_account", task_id=task_id, account_id=account["id"])
            return

    # Rate limit — аккаунт отдыхает, задача пробует другой, если он есть.
    if account and code == E_RATE:
        storage.cooldown_account(account["id"], storage.get_int("account_rate_cooldown_min", 30))
        storage.log("account_rate_limited", task_id=task_id, account_id=account["id"])
        if storage.pick_account(task["source"]):
            storage.set_task_status(task_id, "queued")
            await enqueue(task_id)
            storage.log("retry_other_account", task_id=task_id, account_id=account["id"])
            return

    # Приватный профиль: может, на него подписан другой аккаунт, а если нет — ждём доступа.
    waits = task["media_kind"] != "story" or storage.get_bool("stories_for_private", False)
    if code == E_PRIVATE and account and task["source"] == "instagram" and waits:
        tried = _no_access.setdefault(task_id, set())
        tried.add(account["id"])
        if not _is_waiting(task) and storage.pick_account("instagram", exclude=tried):
            storage.set_task_status(task_id, "queued")
            await enqueue(task_id)
            return
        await _wait_for_access(bot, task, account)
        return
    if _is_waiting(task) and code in WAIT_ON:
        storage.repark_pending(task_id)
        storage.log("waiting_check_failed", task_id=task_id, account_id=account["id"] if account else None, detail=code)
        return

    if code == E_PRIVATE:
        if task["media_kind"] == "story":
            await bot.send_message(chat_id, texts.STORY_PRIVATE)
        else:
            await bot.send_message(chat_id, texts.error_text(code))

    else:
        await bot.send_message(chat_id, texts.error_text(code, exc.detail[:80]))

    storage.set_task_status(task_id, "failed", account_id=account["id"] if account else None,
                            error_code=code, error_detail=exc.detail)
    storage.log("download_failed", tg_id=task["tg_id"], task_id=task_id,
                account_id=account["id"] if account else None, detail=code)

    if code == "UNKNOWN":
        await alerts.alert(bot, "unknown_error",
                           f"Непонятная ошибка на задаче #{task_id}:\n{exc.detail[:300]}")


async def worker(bot, index: int) -> None:
    log.info("воркер %s стартовал", index)
    while True:
        task_id = await task_queue.get()
        try:
            await process(bot, task_id)
        except Exception:
            log.exception("воркер %s: необработанное на задаче %s", index, task_id)
        finally:
            task_queue.task_done()


async def start_workers(bot, count: int = 2) -> list[asyncio.Task]:
    # Подбираем всё, что зависло после падения.
    requeued = storage.requeue_stuck_tasks()
    if requeued:
        log.info("вернул в очередь зависших задач: %s", requeued)
    for task in storage.queued_tasks(limit=100):
        await enqueue(task["id"])

    purged = purge_tmp(0)
    if purged:
        log.info("подчистил tmp: %s папок", purged)

    return [asyncio.create_task(worker(bot, i + 1)) for i in range(count)]
