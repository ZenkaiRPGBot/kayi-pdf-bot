"""Durable idempotent /restart deduplication."""

from __future__ import annotations

from app.services.restart_dedup import claim_restart_update


def test_duplicate_restart_update_is_ignored(tmp_path) -> None:
    path = tmp_path / "restart_dedup.json"
    key = "restart:12345:6789"
    assert claim_restart_update(key, path) is True
    assert claim_restart_update(key, path) is False
    assert claim_restart_update("restart:12345:9999", path) is True
