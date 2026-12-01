"""Kayi Bots intelligent startup & restart notification system.

Same notification architecture and visual design as Kayi Arena, adapted to
Kayi PDF. Delivers branded HTML startup notifications with:

- Versioned release-notes manifest diffing across single or skipped deployments
- Persistent tracking of the last successfully announced build
- Operational status only after successful initialization and recovery
- Honest handling of same-build restarts, first startup, missing metadata,
  deployment rollbacks, recovery warnings, and delivery failures
- Duplicate prevention (per-process + persistent last-announced build)
- Zero runtime AI and zero GitHub API requests

Durability note for Render's ephemeral free filesystem: announcement state is
written to ``RESTART_STATE_PATH``. On Kayi File to Link it is also kept in
``stream.db`` when a database connection is available and snapshotted to the
private Telegram backup chat. For File-to-Link, a plain local JSON file alone
is not guaranteed to survive a Render restart; set ``RESTART_STATE_PATH`` to a
persistent disk if you do not rely on the ``stream.db`` snapshot. On free
Render tier there is no guaranteed durable disk without the Telegram snapshot.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from aiogram import Bot
from aiogram.enums import ParseMode

from app.config import BRAND_NAME

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_MANIFEST_REL = Path("data") / "release_notes.json"
MAX_MESSAGE_LENGTH = 4096
SECTION_SEPARATOR = "──────── ✦ ────────"
DEFAULT_CHANGES = ["Bug fixes and performance improvements"]
_COMMIT_PREFIXES = (
    "feat:", "fix:", "chore:", "refactor:", "perf:", "docs:", "style:", "test:",
)

_SMALL_CAPS_ALPHA = str.maketrans(
    "abcdefghijklmnopqrstuvwxyz",
    "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ",
)


def to_small_caps_letters(text: str) -> str:
    return text.lower().translate(_SMALL_CAPS_ALPHA)


def to_bold_serif_upper(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x41 <= code <= 0x5A:
            out.append(chr(0x1D400 + (code - 0x41)))
        elif 0x61 <= code <= 0x7A:
            out.append(chr(0x1D400 + (code - 0x61)))
        elif 0x30 <= code <= 0x39:
            out.append(chr(0x1D7CE + (code - 0x30)))
        else:
            out.append(ch)
    return "".join(out)


@dataclass(frozen=True, slots=True)
class ReleaseEntry:
    release_id: str
    date: str
    build: str
    commits: tuple[str, ...]
    title: str
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RestartState:
    last_announced_build: str = ""
    last_announced_release_id: str = ""


def current_commit(root: Path | None = None) -> str:
    render_commit = os.getenv("RENDER_GIT_COMMIT", "").strip()
    if render_commit:
        return render_commit
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root or _PROJECT_ROOT),
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).strip()
    except Exception:
        return ""


def _short_build(build: str) -> str:
    cleaned = build.strip()
    return cleaned[:7] if cleaned else "unknown"


def _same_build(a: str, b: str) -> bool:
    left = a.strip().lower()
    right = b.strip().lower()
    if not left or not right:
        return False
    if left == right:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    return len(shorter) >= 7 and longer.startswith(shorter)


def _matches_release(entry: ReleaseEntry, build: str) -> bool:
    if not build:
        return False
    if entry.build and _same_build(entry.build, build):
        return True
    return any(_same_build(c, build) for c in entry.commits)


def _is_git_ancestor(older: str, newer: str, root: Path) -> bool | None:
    if not older or not newer:
        return None
    try:
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", older, newer],
            cwd=str(root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            return True
        if proc.returncode == 1:
            return False
        return None
    except Exception:
        return None


def latest_changes(root: Path | None = None, reason_path: Path | None = None) -> list[str]:
    """Backwards-compatible helper; restart notifications prefer the manifest."""
    base = Path(root or _PROJECT_ROOT)
    reason = Path(reason_path) if reason_path is not None else base / "restart_reason.txt"
    if reason.exists():
        try:
            content = reason.read_text(encoding="utf-8").strip()
            if content:
                return [line.strip("-•* ").strip() for line in content.splitlines() if line.strip()]
        except Exception:
            pass
    try:
        raw = subprocess.check_output(
            ["git", "log", "-1", "--pretty=%s%n%b"], cwd=str(base), text=True, stderr=subprocess.DEVNULL, timeout=3
        ).strip()
        lines = [line.strip("-•* ").strip() for line in raw.splitlines() if line.strip()]
        cleaned: list[str] = []
        for line in lines:
            for prefix in _COMMIT_PREFIXES:
                if line.lower().startswith(prefix):
                    line = line[len(prefix):].strip()
                    break
            if line and len(line) > 3 and not line.startswith("Co-authored-by:") and not line.startswith("Signed-off-by:"):
                cleaned.append(line[0].upper() + line[1:])
            if len(cleaned) >= 3:
                break
        if cleaned:
            return cleaned
    except Exception:
        pass
    return list(DEFAULT_CHANGES)


def load_release_manifest(manifest_path: Path) -> list[ReleaseEntry]:
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    items = raw.get("releases")
    if not isinstance(items, list):
        return []
    entries: list[ReleaseEntry] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        release_id = str(item.get("release_id") or "").strip()
        if not release_id:
            continue
        notes_raw = item.get("notes")
        notes = tuple(str(n).strip() for n in notes_raw if isinstance(n, str) and str(n).strip()) if isinstance(notes_raw, list) else ()
        commits_raw = item.get("commits")
        commits = tuple(str(c).strip() for c in commits_raw if isinstance(c, str) and str(c).strip()) if isinstance(commits_raw, list) else ()
        entries.append(ReleaseEntry(
            release_id=release_id,
            date=str(item.get("date") or "").strip(),
            build=str(item.get("build") or "").strip(),
            commits=commits,
            title=str(item.get("title") or "").strip(),
            notes=notes,
        ))
    return entries


def _restart_state_path() -> Path:
    return Path(os.getenv("RESTART_STATE_PATH", "")) if os.getenv("RESTART_STATE_PATH", "").strip() else (
        Path(tempfile.gettempdir()) / "kayi-pdf-bot" / "restart_state.json"
    )


class RestartNotifier:
    """Send at most one branded startup alert per process with accurate notes."""

    def __init__(
        self,
        bot: Bot,
        *,
        owner_id: int = 0,
        log_channel_id: int | str = 0,
        brand_name: str = BRAND_NAME,
        state_path: Path | None = None,
        root: Path | None = None,
        reason_path: Path | None = None,
        manifest_path: Path | None = None,
        commit_provider: Callable[[], str] | None = None,
        clock: Callable[[], datetime] | None = None,
        max_attempts: int = 3,
        retry_delay: float = 2.0,
    ) -> None:
        self.bot = bot
        self.owner_id = int(owner_id or 0)
        self.log_channel_id = log_channel_id
        self.brand_name = brand_name
        self.root = Path(root or _PROJECT_ROOT)
        self.state_path = Path(state_path) if state_path is not None else _restart_state_path()
        self.reason_path = Path(reason_path) if reason_path is not None else self.root / "restart_reason.txt"
        self.manifest_path = Path(manifest_path) if manifest_path is not None else self.root / _DEFAULT_MANIFEST_REL
        self._commit_provider = commit_provider or (lambda: current_commit(self.root))
        self.clock = clock or (lambda: datetime.now(IST))
        self.max_attempts = max(1, int(max_attempts))
        self.retry_delay = max(0.0, float(retry_delay))
        self._lock = asyncio.Lock()
        self._attempted = False

    def targets(self) -> list[int | str]:
        targets: list[int | str] = []
        if self.owner_id:
            targets.append(self.owner_id)
        if self.log_channel_id:
            raw = str(self.log_channel_id)
            if raw not in {str(t) for t in targets}:
                try:
                    targets.append(int(raw))
                except ValueError:
                    targets.append(raw)
        return targets

    def _read_state(self) -> RestartState:
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return RestartState()
        if not isinstance(payload, dict):
            return RestartState()
        build = payload.get("last_announced_build") or payload.get("last_notified_commit") or ""
        release_id = payload.get("last_announced_release_id") or ""
        return RestartState(
            last_announced_build=build.strip() if isinstance(build, str) else "",
            last_announced_release_id=release_id.strip() if isinstance(release_id, str) else "",
        )

    def _write_state(self, build: str, release_id: str, announced_at: datetime) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_path.with_name(self.state_path.name + ".tmp")
            tmp_path.write_text(json.dumps({
                "last_announced_build": build,
                "last_announced_release_id": release_id,
                "announced_at": announced_at.astimezone(IST).isoformat(),
            }, indent=2), encoding="utf-8")
            tmp_path.replace(self.state_path)
        except OSError as exc:
            logger.warning("Could not persist restart state: %s", type(exc).__name__)

    def _resolve_release_indices(self, releases, prev_state, current_build):
        prev_idx = None
        if prev_state.last_announced_release_id:
            for idx, entry in enumerate(releases):
                if entry.release_id == prev_state.last_announced_release_id:
                    prev_idx = idx
                    break
        if prev_idx is None and prev_state.last_announced_build:
            for idx, entry in enumerate(releases):
                if _matches_release(entry, prev_state.last_announced_build):
                    prev_idx = idx
                    break
        curr_idx = None
        if current_build:
            for idx, entry in enumerate(releases):
                if _matches_release(entry, current_build):
                    curr_idx = idx
                    break
        if curr_idx is None and releases:
            if not releases[-1].build:
                if (
                    prev_state.last_announced_build
                    and current_build
                    and not _same_build(prev_state.last_announced_build, current_build)
                    and _is_git_ancestor(current_build, prev_state.last_announced_build, self.root) is True
                ):
                    curr_idx = None
                else:
                    curr_idx = len(releases) - 1
        return prev_idx, curr_idx

    def _resolve_whats_new(self, *, prev_state, current_build, manual_note):
        releases = load_release_manifest(self.manifest_path)
        prev_build = prev_state.last_announced_build

        if prev_build and current_build and _same_build(prev_build, current_build):
            target_rid = prev_state.last_announced_release_id
            if not target_rid and releases:
                _, curr_idx = self._resolve_release_indices(releases, prev_state, current_build)
                if curr_idx is not None:
                    target_rid = releases[curr_idx].release_id
            if manual_note:
                return [manual_note], target_rid
            return ["No new updates in this restart."], target_rid

        prev_idx, curr_idx = self._resolve_release_indices(releases, prev_state, current_build)

        is_rollback = False
        if prev_idx is not None and curr_idx is not None and curr_idx < prev_idx:
            is_rollback = True
        elif prev_build and current_build and not _same_build(prev_build, current_build) and _is_git_ancestor(current_build, prev_build, self.root) is True:
            is_rollback = True

        if is_rollback:
            target_rid = releases[curr_idx].release_id if curr_idx is not None else ""
            notes = [f"Deployment rolled back to build {_short_build(current_build)} (from {_short_build(prev_build)})."]
            if manual_note:
                notes.append(manual_note)
            return notes, target_rid

        if not releases or curr_idx is None:
            notes = [manual_note] if manual_note else ["Release metadata unavailable for this build."]
            return notes, ""

        target_rid = releases[curr_idx].release_id

        if not prev_build and not prev_state.last_announced_release_id:
            notes = list(releases[curr_idx].notes) or ["Initial deployment startup."]
            if manual_note and manual_note not in notes:
                notes.append(manual_note)
            return notes, target_rid

        if prev_idx is not None and curr_idx == prev_idx:
            notes = [manual_note] if manual_note else ["Release metadata unavailable for this build."]
            return notes, target_rid

        start_idx = (prev_idx + 1) if prev_idx is not None else curr_idx
        collected: list[str] = []
        seen: set[str] = set()
        for entry in releases[start_idx:curr_idx + 1]:
            for item in entry.notes:
                if item not in seen:
                    seen.add(item)
                    collected.append(item)
        if manual_note and manual_note not in seen:
            collected.append(manual_note)
        if not collected:
            collected.append("Release metadata unavailable for this build.")
        return collected, target_rid

    def _format_message(self, *, bullets, build, now_ist, recovery_errors=0):
        is_degraded = bool(recovery_errors)
        status_icon = "🟡" if is_degraded else "🟢"
        status_text = "Degraded" if is_degraded else "Operational"
        ts_line = (
            f"{now_ist.strftime('%d')} {to_small_caps_letters(now_ist.strftime('%B'))} {now_ist.strftime('%Y')}"
            f" · {now_ist.strftime('%I:%M')} {to_small_caps_letters(now_ist.strftime('%p') + ' IST')}"
        )
        whats_new_hdr = to_small_caps_letters("WHAT'S NEW")
        top_lines = [
            f"⚔️ <b>{html.escape(to_bold_serif_upper(self.brand_name))}</b>",
            f"{status_icon} {to_small_caps_letters('BOT RESTARTED')} · <b>{status_text}</b>",
        ]
        footer_lines = []
        if is_degraded:
            footer_lines.append(f"⚠️ <b>Recovery warnings: {recovery_errors}</b>")
        footer_lines.append(f"⚙️ <code>{html.escape(_short_build(build))}</code> · <i>{ts_line}</i>")
        bullet_lines = [f"◆ {html.escape(item)}" for item in bullets]

        def _assemble(kept_bullets):
            block = "\n\n".join([f"<blockquote><b>{whats_new_hdr}</b>", *kept_bullets]) + "</blockquote>"
            return "\n".join([*top_lines, "", block, "", *footer_lines])

        full_text = _assemble(bullet_lines)
        if len(full_text) <= MAX_MESSAGE_LENGTH:
            return full_text
        kept: list[str] = []
        omitted = len(bullet_lines)
        for idx, line in enumerate(bullet_lines):
            remaining = len(bullet_lines) - (idx + 1)
            probe = [*kept, line] + ([f"◆ ... and {remaining} more updates"] if remaining > 0 else [])
            if len(_assemble(probe)) <= MAX_MESSAGE_LENGTH:
                kept.append(line)
                omitted = remaining
            else:
                break
        if omitted > 0:
            kept.append(f"◆ ... and {omitted} more updates")
        return _assemble(kept)[:MAX_MESSAGE_LENGTH]

    async def notify_once(self, *, recovery_errors: int = 0) -> bool:
        async with self._lock:
            if self._attempted:
                return False
            self._attempted = True
            try:
                return await self._notify(recovery_errors=recovery_errors)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Restart notification failed")
                return False

    async def _send_with_retry(self, chat_id, content) -> bool:
        for attempt in range(self.max_attempts):
            try:
                await self.bot.send_message(chat_id=chat_id, text=content, parse_mode=ParseMode.HTML)
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt + 1 < self.max_attempts:
                    if self.retry_delay > 0:
                        await asyncio.sleep(self.retry_delay)
                    continue
                logger.warning("Could not notify %s: %s", chat_id, type(exc).__name__)
        return False

    async def _notify(self, *, recovery_errors: int = 0) -> bool:
        targets = self.targets()
        if not targets:
            logger.info("Restart notification skipped: OWNER_ID/LOG_CHANNEL_ID not set.")
            return False

        manual_note = ""
        has_reason = self.reason_path.exists()
        if has_reason:
            try:
                raw = self.reason_path.read_text(encoding="utf-8").strip()
                manual_note = " ".join(line.strip("-•* ").strip() for line in raw.splitlines() if line.strip())
            except Exception:
                manual_note = ""

        commit = self._commit_provider().strip()
        prev_state = self._read_state()
        bullets, target_release_id = self._resolve_whats_new(
            prev_state=prev_state, current_build=commit, manual_note=manual_note
        )
        now_ist = self.clock().astimezone(IST)
        content = self._format_message(
            bullets=bullets, build=commit, now_ist=now_ist, recovery_errors=recovery_errors
        )

        delivered = 0
        for chat_id in targets:
            if await self._send_with_retry(chat_id, content):
                delivered += 1
                logger.info("Sent restart notification to %s", chat_id)

        # Only mark announced after at least one target received it; a failed
        # notification is retried on the next restart because state is unchanged.
        if delivered > 0:
            if has_reason:
                try:
                    self.reason_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if commit or target_release_id:
                self._write_state(commit, target_release_id, now_ist)
        return delivered > 0


def build_restart_notifier(bot: Bot, settings) -> RestartNotifier:
    """Build from app Settings, matching Kayi Arena's restart_state_path."""
    from app.config import BRAND_NAME

    root = Path(__file__).resolve().parents[2]
    env_state = os.getenv("RESTART_STATE_PATH", "").strip()
    state_path = getattr(settings, "restart_state_path", None)
    if env_state:
        resolved = Path(env_state)
    elif state_path:
        resolved = Path(state_path)
    else:
        resolved = Path(settings.temp_root) / "restart_state.json"
    return RestartNotifier(
        bot,
        owner_id=settings.owner_id,
        log_channel_id=settings.log_channel_id,
        brand_name=BRAND_NAME,
        state_path=resolved,
        root=root,
    )
