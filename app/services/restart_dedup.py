"""Durable idempotent /restart deduplication for PDF Bot.

Telegram can redeliver an update if a restart happens before the webhook
returns 200. Persisting processed update keys prevents a redelivered /restart
from scheduling another restart (no restart loop). State is a small JSON file;
set ``RESTART_DEDUP_PATH`` to a persistent disk for full Render-restart
durability. Kayi File to Link additionally stores this in stream.db + its
Telegram snapshot.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

MAX_ENTRIES = 5000


def _dedup_path(path: Path | None) -> Path:
    if path is not None:
        return Path(path)
    env = os.getenv("RESTART_DEDUP_PATH", "").strip()
    if env:
        return Path(env)
    return Path(tempfile.gettempdir()) / "kayi-pdf-bot" / "restart_dedup.json"


def claim_restart_update(update_key: str, path: Path | None = None) -> bool:
    """Return True if not seen before; durably record the key."""
    target = _dedup_path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {"keys": []}
    except Exception:
        data = {"keys": []}
    keys = list(data.get("keys", [])) if isinstance(data, dict) else []
    if update_key in keys:
        return False
    keys.append(update_key)
    keys = keys[-MAX_ENTRIES:]
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps({"keys": keys}), encoding="utf-8")
        tmp.replace(target)
    except OSError:
        return True
    return True


def release_restart_update(update_key: str, path: Path | None = None) -> None:
    """Release a claim when the restart definitively did not start."""
    target = _dedup_path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {"keys": []}
    except Exception:
        return
    keys = list(data.get("keys", [])) if isinstance(data, dict) else []
    if update_key not in keys:
        return
    keys = [k for k in keys if k != update_key]
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps({"keys": keys}), encoding="utf-8")
        tmp.replace(target)
    except OSError:
        pass
