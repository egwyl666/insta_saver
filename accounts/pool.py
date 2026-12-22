"""Добавление аккаунтов в пул — общее для консоли (accounts.add) и админки."""

from __future__ import annotations

from accounts import crypto
from db import storage


def add_or_update(label: str, raw: bytes, platform: str = "instagram") -> tuple[int, bool]:
    """Шифрует cookies и кладёт в пул. Если label уже есть — меняет cookies
    и возвращает аккаунт в пул. Возвращает (id, создан_ли_новый).

    CookiesError — если файл не похож на cookies.txt.
    """
    label = label.strip()
    if not label:
        raise crypto.CookiesError("Не задано имя аккаунта")
    existing = next((a for a in storage.list_accounts() if a["label"] == label), None)
    if existing:
        rel = crypto.store_for_account(existing["id"], raw)
        storage.update_account_cookies(existing["id"], rel)
        _remove_file_if_unused(existing["cookies_path"])
        return existing["id"], False
    return storage.add_account_with_cookies(
        label, platform, lambda account_id: crypto.store_for_account(account_id, raw)), True


def remove(account_id: int) -> dict | None:
    account = storage.delete_account(account_id)
    if account:
        _remove_file_if_unused(account["cookies_path"])
    return account


def _remove_file_if_unused(rel_path: str) -> None:
    """Раньше имя файла строилось по label, и в старых базах два аккаунта
    могут ссылаться на один файл — тогда он ещё нужен второму."""
    if not any(a["cookies_path"] == rel_path for a in storage.list_accounts()):
        crypto.remove(rel_path)
