# Reliability & Render Free Tier Notes

## Current findings (evidence-based)

PDF Bot and File to Link Bot run in **separate Render workspaces/accounts**. Each
workspace has its **own** 750 free instance-hour allowance, so one bot cannot
consume the other's hours. The earlier "shared 750-hour pool" explanation was
incorrect and has been removed.

Live probes showed:

- `https://kayi-pdf-bot.onrender.com/health` first timed out (cold start) and
  then answered with `uptime_seconds` around 47. Self-ping had **not** kept the
  service awake.
- `https://kayi-stream-bot.onrender.com/health` answered immediately with the
  expected deployed commit and a multi-hour uptime.

A self-ping can only run **while the process is already awake**. Once Render
spins the service down, the in-process loop is gone and cannot wake it. In-app
self-ping therefore reduces idle spin-downs but is not a guarantee, and it
cannot recover a service that has already slept.

**Confirmed root cause:** the PDF instance was spun down (cold start observed).
**Contributing/unconfirmed:** whether the deployed service is Blueprint-managed
and auto-deploying, and whether `ENABLE_SELF_PING`/`PING_URL` are set in the
live environment. The dashboard and deploy logs are not accessible from here.

## What was fixed

- **External keep-alive workflow template (best effort).**
  `deploy/keepalive.yml` pings `/health` every 5 minutes from GitHub Actions.
  It is committed as a template because GitHub only accepts workflow files
  pushed by a token with the `workflow` scope; copy it to
  `.github/workflows/keepalive.yml` with such a token (or recreate the schedule
  in the Actions UI). Unlike the in-process loop it also runs while the service
  is asleep, so it can wake it. It retries three times with a 100 s timeout to
  cover Render's ~1 minute cold start. GitHub can delay or drop scheduled runs;
  if a gap exceeds 15 minutes Render can still spin down, so do not rule out
  spin-down when diagnosing an offline bot.
- **Self-ping is now supervised.** If the loop task crashes (for example while
  creating its `ClientSession`), a supervisor restarts it and records the event
  in `/health` instead of silently dying.
- **`/health` exposes production diagnostics:** deployed `commit`
  (`RENDER_GIT_COMMIT`), self-ping configuration/target/liveness/last result,
  and webhook state. This makes "is the deployed code current?" answerable
  without dashboard access.
- **`/health` is liveness only.** It returns `503` before startup but stays
  `200` once running, even if the webhook is still registering, so a Telegram
  outage cannot put Render into a restart loop.
- **`/ready` is readiness.** When `WEBHOOK_AUTO_SET=true`, it returns `503`
  until Telegram accepts the webhook.
- **Webhook maintenance.** After registration the runtime periodically calls
  `getWebhookInfo`, re-registers if the URL drifted or Telegram dropped it, and
  reports the last check/error in `/health`.
- **Regression tests** cover the liveness/readiness split and the
  webhook-disabled configuration.

## Verified locally

- Full suite: `391 passed` (`.venv\Scripts\python -m pytest`).
- Simulation: the self-ping loop repeatedly requested `/health` and never
  `/ping` against a local HTTP server.

## Render free tier limits (December 2026)

Source: <https://render.com/docs/free>

- Free web services **spin down after 15 minutes without inbound traffic** and
  take about **one minute to spin back up**.
- Each **workspace** gets **750 free instance hours per calendar month**. The
  allowance is per workspace; the two bots are in different workspaces, so they
  do not share it.
- An always-on service consumes roughly 720â€“744 hours per month, so a single
  service plus deploys/restarts can approach its own workspace's cap.
- Free instances have **512 MB RAM**, a fractional CPU, **no persistent disk**,
  and **may be restarted at any time**. Render states free instances are not for
  production use.
- Blueprint-managed environment variables and `healthCheckPath` take effect only
  after the Blueprint is synced (or the equivalent settings are entered in the
  dashboard).

## Why the bot can still appear offline

1. **Self-ping cannot wake a sleeping service.** Any gap in external traffic
   longer than 15 minutes causes a spin-down. The GitHub Actions workflow is a
   best-effort mitigation: GitHub can delay or drop scheduled runs, so a long
   enough gap can still allow a spin-down.
2. **Blueprint not synced / manual service.** `kayi-image-bot` was found to be
   manually created and not auto-deploying. If PDF Bot is also manual, pushing
   to GitHub does not update the live service. Deploy from the dashboard or
   re-sync the Blueprint.
3. **Deployed commit drift.** Compare the `commit` field in `/health` with the
   matching prefix of the full `git rev-parse HEAD` hash (the field is not
   always the same length as `git rev-parse --short`). If they differ, the
   live service is stale.
4. **Cold start.** Any request after a spin-down waits about a minute; the
   workflow retries to absorb this.
5. **Webhook misconfiguration.** Check `webhook.last_error` and the `/ready`
   status. Registration failures are retried with backoff and re-audited.

## Owner deployment checklist

1. In the Render dashboard, confirm the service is Blueprint-managed and run a
   **Blueprint sync** (or set the values manually under Environment).
2. Verify: `ENABLE_SELF_PING=true`, `PING_URL=https://kayi-pdf-bot.onrender.com/health`,
   `SELF_PING_INTERVAL=600`, `WEBHOOK_AUTO_SET=true`, and
   `healthCheckPath=/health`.
3. Deploy the latest commit and open `/health`; it should return `200` with a
   `commit` that matches the first characters of `git rev-parse HEAD`,
   `self_ping.task_alive: true`, and `webhook_registered: true`.
4. Publish the keep-alive workflow: copy `deploy/keepalive.yml` to
   `.github/workflows/keepalive.yml` using a token/account with the GitHub
   `workflow` scope (or recreate the schedule in the Actions UI), then confirm
   **Keep Render service awake** is succeeding. Scheduled workflows are disabled
   automatically after 60 days without repository activity.
5. Check **Billing â†’ Included usage** for the workspace's remaining hours.
6. If hours are tight, keep only the more important service externally pinged
   and let the other sleep. The fix does not depend on both being awake.

## Realistic free alternatives (no migration without owner approval)

- Keep the GitHub Actions keep-alive running. Requests have no separate
  instance-hour charge, but keeping an otherwise idle service awake does
  increase usage toward continuous operation (~720â€“744 h/month) because Render
  counts running time and excludes spun-down time. Stay within the workspace's
  own 750 h allowance.
- An always-free VM (for example Oracle Cloud Always Free) or an existing
  home/office server can host the bot continuously without Render's idle
  spin-down, at the cost of maintenance.
- Render Starter ($7/month per service) removes spin-down; this requires owner
  approval and is intentionally not enabled here.

## Intelligent restart notifications

Kayi Arena-style branded HTML restart card: bold-serif + small-caps typography, `WHAT'S NEW` blockquote, `SECTION_SEPARATOR` = `──────── ✦ ────────`, ◆ bullets, 🟢 Operational / 🟡 Degraded, `⚙️ <code>commit</code> · <i>IST timestamp</i>`. Recipients: `OWNER_ID` + `LOG_CHANNEL_ID`. Per-process dedup + persisted `last_announced_build`/`last_announced_release_id`; no notify before app init + webhook recovery; failed delivery retries and does not mark announced; no new updates => `◆ No new updates in this restart.`. Versioned manifest `data/release_notes.json`; skipped releases aggregated; no runtime AI or GitHub API. `RESTART_STATE_PATH`.

**Duplicate /restart**: durable `claim_restart_update` (`RESTART_DEDUP_PATH`; default tmp). A redelivered same chat/message update is ignored.

**Render durability limitation**: PDF Bot has no built-in durable stream DB. On free Render, local `restart_state.json`/`restart_dedup.json` in `temp_root` are ephemeral. Set `RESTART_STATE_PATH`/`RESTART_DEDUP_PATH` to a persistent disk for guaranteed cross-restart durability; otherwise best effort. Kayi File to Link additionally snapshots restart state in `stream.db`. No paid infrastructure is required for normal restart notifications; persistent disk is optional.
