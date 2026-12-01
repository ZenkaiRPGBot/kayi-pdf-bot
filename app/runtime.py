"""Telegram webhook runtime: bounded ingress, workers, and lifecycle tasks."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher
from aiogram.types import Update
from aiohttp import ClientSession, ClientTimeout

from app.bot import AppServices, build_services, create_bot, create_dispatcher
from app.config import APP_NAME, APP_VERSION, Settings
from app.handlers.usage import register_bot_commands
from app.services.restart_notify import build_restart_notifier
from app.services.webhook import IngressStatus, UpdateIngress
from app.utils.logging import get_logger

log = get_logger(__name__)

_ALLOWED_UPDATES = ["message", "callback_query"]
_WEBHOOK_RETRY_MAX = 300.0
_WEBHOOK_RETRY_START = 30.0
_WEBHOOK_CHECK_INTERVAL = 300.0
_SELF_PING_RESTART_DELAY = 5.0


def _detect_commit() -> str:
    """Return the deployed commit when Render provides it, else local HEAD."""
    for name in ("RENDER_GIT_COMMIT", "GIT_COMMIT", "SOURCE_VERSION"):
        value = os.getenv(name, "").strip()
        if value:
            return value[:12]
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return "unknown"


def _valid_ping_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _iso(timestamp: float | None) -> str | None:
    if not timestamp:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


class TelegramRuntime:
    def __init__(self, settings: Settings, services: AppServices | None = None) -> None:
        self.settings = settings
        self.services = services or build_services(settings)
        self.bot: Bot = create_bot(settings)
        self.dispatcher: Dispatcher = create_dispatcher(settings, self.services)
        self.ingress = UpdateIngress(
            queue_size=settings.webhook_queue_size,
            dedup_ttl=settings.update_dedup_ttl,
            dedup_max=settings.update_dedup_max,
        )
        self.started_at = time.monotonic()
        self.ready = False
        self.webhook_registered = False
        self.restart_notifier = build_restart_notifier(self.bot, settings)
        self._stopping = asyncio.Event()
        self._update_semaphore = asyncio.Semaphore(settings.max_concurrent_updates)
        self._update_tasks: set[asyncio.Task[Any]] = set()
        self._background: list[asyncio.Task[Any]] = []

        self._commit = _detect_commit()
        self._ping_url = ""
        self._ping_configured = False
        self._ping_task: asyncio.Task[Any] | None = None
        self._ping_restarts = 0
        self._ping_attempts = 0
        self._ping_successes = 0
        self._ping_failures = 0
        self._last_ping_at: float | None = None
        self._last_ping_status: int | None = None
        self._last_ping_error = ""

        self._webhook_last_checked_at: float | None = None
        self._webhook_last_error = ""

    async def start(self) -> None:
        if not self.settings.bot_token:
            raise RuntimeError("BOT_TOKEN is required to start Kayi PDF Bot")
        removed = self.services.workspaces.cleanup_orphans(max_age_seconds=0)
        if removed:
            log.info("Removed %d stale workspace(s) from a previous run", removed)
        self.started_at = time.monotonic()
        self.ready = True
        self._background.append(
            asyncio.create_task(self._consume_updates(), name="kayi-update-consumer")
        )
        self._background.append(
            asyncio.create_task(
                self._workspace_cleanup_loop(), name="kayi-workspace-cleanup"
            )
        )
        self._background.append(
            asyncio.create_task(
                self._notify_restart(), name="kayi-restart-notification"
            )
        )
        self._background.append(
            asyncio.create_task(
                self._register_commands(), name="kayi-command-register"
            )
        )
        if self.settings.webhook_auto_set and self.settings.public_base_url:
            self._background.append(
                asyncio.create_task(
                    self._webhook_maintenance_loop(),
                    name="kayi-webhook-maintenance",
                )
            )
        elif self.settings.webhook_auto_set:
            log.warning("PUBLIC_BASE_URL is not set; Telegram webhook was not registered")
        if self.settings.enable_self_ping:
            ping_url = self.settings.ping_url
            if not ping_url:
                render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
                if render_url:
                    ping_url = render_url.rstrip("/") + "/health"
                    log.info("PING_URL was empty; using RENDER_EXTERNAL_URL fallback with /health")
            if _valid_ping_url(ping_url):
                self.settings = (
                    self.settings.with_ping_url(ping_url)
                    if hasattr(self.settings, "with_ping_url")
                    else self.settings
                )
                self._ping_url = ping_url
                self._ping_configured = True
                log.info(
                    "Self-ping enabled: %s every %.0fs",
                    ping_url,
                    self.settings.self_ping_interval,
                )
                self._background.append(
                    asyncio.create_task(
                        self._self_ping_supervisor(), name="kayi-self-ping"
                    )
                )
            else:
                self._last_ping_error = "invalid_or_missing_ping_url"
                log.warning(
                    "Self-ping is enabled but PING_URL/RENDER_EXTERNAL_URL is not a valid HTTP URL: %r",
                    ping_url,
                )
        else:
            log.info("Self-ping is disabled by configuration")
        log.info(
            "Kayi PDF Bot runtime started (queue=%d, active_jobs=%d)",
            self.ingress.capacity,
            self.services.jobs.max_active_jobs,
        )

    async def stop(self) -> None:
        if not self.ready:
            return
        self.ready = False
        self._stopping.set()
        for task in self._background:
            task.cancel()
        await asyncio.gather(*self._background, return_exceptions=True)
        self._background.clear()
        tasks = list(self._update_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._update_tasks.clear()
        try:
            await self.services.workspaces.cleanup_all()
        except Exception:
            log.warning("Workspace cleanup during shutdown failed")
        try:
            await self.dispatcher.fsm.close()
        except Exception:
            pass
        try:
            await self.bot.session.close()
        except Exception:
            pass
        log.info("Kayi PDF Bot runtime stopped")

    async def ingest(self, payload: object) -> IngressStatus:
        if self._stopping.is_set() or not self.ready:
            return IngressStatus.FULL
        return self.ingress.ingest(payload)

    def health(self) -> dict[str, Any]:
        ping_task_alive = bool(self._ping_task and not self._ping_task.done())
        return {
            "status": "ok" if self.ready else "starting",
            "service": APP_NAME,
            "version": APP_VERSION,
            "commit": self._commit,
            "uptime_seconds": int(max(0, time.monotonic() - self.started_at)),
            "webhook_registered": self.webhook_registered,
            "webhook": {
                "url": self.settings.webhook_url,
                "registered": self.webhook_registered,
                "last_checked_at": _iso(self._webhook_last_checked_at),
                "last_error": self._webhook_last_error,
            },
            "self_ping": {
                "enabled": self.settings.enable_self_ping,
                "configured": self._ping_configured,
                "url": self._ping_url,
                "task_alive": ping_task_alive,
                "restarts": self._ping_restarts,
                "attempts": self._ping_attempts,
                "successes": self._ping_successes,
                "failures": self._ping_failures,
                "last_attempt_at": _iso(self._last_ping_at),
                "last_status": self._last_ping_status,
                "last_error": self._last_ping_error,
                "interval_seconds": self.settings.self_ping_interval,
            },
            "queue": {
                "size": self.ingress.size,
                "capacity": self.ingress.capacity,
            },
            "jobs": self.services.jobs.stats,
        }

    async def _consume_updates(self) -> None:
        while not self._stopping.is_set():
            try:
                payload = await self.ingress.queue.get()
            except asyncio.CancelledError:
                return
            try:
                await self._update_semaphore.acquire()
            except asyncio.CancelledError:
                self.ingress.queue.task_done()
                return
            try:
                task = asyncio.create_task(self._process_payload(payload))
            except Exception:
                self._update_semaphore.release()
                self.ingress.queue.task_done()
                raise
            self._update_tasks.add(task)
            task.add_done_callback(self._update_tasks.discard)
            self.ingress.queue.task_done()

    async def _process_payload(self, payload: dict) -> None:
        try:
            update = Update.model_validate(payload, context={"bot": self.bot})
            await self.dispatcher.feed_update(self.bot, update)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error(
                "Failed to process a webhook update: %s",
                type(exc).__name__,
                exc_info=exc,
            )
        finally:
            self._update_semaphore.release()

    async def _notify_restart(self) -> None:
        try:
            # Announce operational status only after successful application
            # initialization and recovery: app ready, not stopping, and (when
            # auto-setting) Telegram webhook registration has succeeded.
            if not self.ready or self._stopping.is_set():
                return
            if self.settings.webhook_auto_set and self.settings.public_base_url:
                for _ in range(120):
                    if self.webhook_registered or self._stopping.is_set():
                        break
                    await asyncio.sleep(0.5)
                if not self.webhook_registered:
                    log.warning("Restart notification deferred: webhook not registered yet")
                    return
            await self.restart_notifier.notify_once(recovery_errors=0)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Restart notification task failed")

    async def _register_commands(self) -> None:
        try:
            await register_bot_commands(self.bot, self.settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Command menu registration task failed")

    async def _workspace_cleanup_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                await asyncio.sleep(self.settings.workspace_cleanup_interval)
            except asyncio.CancelledError:
                return
            try:
                pruned = self.services.workspaces.prune_stale()
                orphans = self.services.workspaces.cleanup_orphans(
                    self.settings.stale_workspace_ttl
                )
                if pruned or orphans:
                    log.info(
                        "Workspace cleanup removed %d active and %d orphan director(ies)",
                        pruned,
                        orphans,
                    )
            except Exception as exc:
                log.warning("Workspace cleanup failed: %s", type(exc).__name__)

    async def _webhook_maintenance_loop(self) -> None:
        """Register the webhook and keep it registered.

        Initial failures are retried with backoff. After success the webhook is
        audited periodically so a Telegram-side removal or URL drift is corrected
        without waiting for a process restart.
        """
        expected_url = self.settings.webhook_url
        if not expected_url or not self.settings.webhook_secret:
            log.warning("Webhook URL or secret is not configured; registration skipped")
            return
        delay = _WEBHOOK_RETRY_START
        initialized = False
        while not self._stopping.is_set():
            try:
                if not initialized:
                    await self.bot.set_webhook(
                        url=expected_url,
                        secret_token=self.settings.webhook_secret,
                        allowed_updates=_ALLOWED_UPDATES,
                        drop_pending_updates=self.settings.drop_pending_updates,
                    )
                    initialized = True
                    self.webhook_registered = True
                    self._webhook_last_error = ""
                    log.info("Telegram webhook registered")
                else:
                    info = await self.bot.get_webhook_info()
                    self._webhook_last_checked_at = time.time()
                    if info.last_error_message:
                        self._webhook_last_error = info.last_error_message
                    if info.url != expected_url:
                        # Clear readiness before the repair attempt: if Telegram
                        # keeps rejecting the repair, /ready must not stay 200.
                        self.webhook_registered = False
                        log.warning(
                            "Telegram webhook URL drifted (expected %s, got %s); re-registering",
                            expected_url,
                            info.url or "<empty>",
                        )
                        await self.bot.set_webhook(
                            url=expected_url,
                            secret_token=self.settings.webhook_secret,
                            allowed_updates=_ALLOWED_UPDATES,
                            drop_pending_updates=False,
                        )
                        self.webhook_registered = True
                        self._webhook_last_error = ""
                    else:
                        # Telegram already has the expected URL. This restores
                        # readiness after a repair whose response was lost.
                        self.webhook_registered = True
                delay = _WEBHOOK_CHECK_INTERVAL
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self._webhook_last_error = f"{type(exc).__name__}: {exc}"
                log.warning(
                    "Webhook maintenance failed (%s); retrying in %.0fs",
                    type(exc).__name__,
                    delay,
                )
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            if not self.webhook_registered:
                delay = min(delay * 2, _WEBHOOK_RETRY_MAX)

    async def _self_ping_supervisor(self) -> None:
        """Keep the self-ping loop running even if it exits unexpectedly."""
        while not self._stopping.is_set():
            self._ping_task = asyncio.create_task(
                self._self_ping_loop(), name="kayi-self-ping-worker"
            )
            try:
                await self._ping_task
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self._last_ping_error = f"supervisor: {type(exc).__name__}"
                log.warning("Self-ping task crashed: %s", type(exc).__name__)
            if self._stopping.is_set():
                return
            self._ping_restarts += 1
            log.warning(
                "Self-ping loop stopped unexpectedly; restarting in %.0fs",
                _SELF_PING_RESTART_DELAY,
            )
            try:
                await asyncio.sleep(_SELF_PING_RESTART_DELAY)
            except asyncio.CancelledError:
                return

    async def _self_ping_loop(self) -> None:
        try:
            await asyncio.sleep(self.settings.self_ping_initial_delay)
        except asyncio.CancelledError:
            return
        timeout = ClientTimeout(total=10)
        try:
            async with ClientSession(timeout=timeout) as session:
                while not self._stopping.is_set():
                    self._ping_attempts += 1
                    self._last_ping_at = time.time()
                    try:
                        async with session.get(self._ping_url) as response:
                            self._last_ping_status = response.status
                            if 200 <= response.status < 400:
                                self._ping_successes += 1
                                self._last_ping_error = ""
                            else:
                                self._ping_failures += 1
                                self._last_ping_error = f"HTTP {response.status}"
                            log.info("Self-ping returned HTTP %d", response.status)
                    except asyncio.CancelledError:
                        return
                    except Exception as exc:
                        self._ping_failures += 1
                        self._last_ping_error = type(exc).__name__
                        log.warning("Self-ping failed: %s", type(exc).__name__)
                    try:
                        await asyncio.sleep(self.settings.self_ping_interval)
                    except asyncio.CancelledError:
                        return
        except asyncio.CancelledError:
            return
        except Exception as exc:
            # Session creation or another unexpected failure: let the supervisor
            # restart the loop and record the reason in /health.
            self._last_ping_error = f"loop: {type(exc).__name__}"
            raise
