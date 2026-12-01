# Reliability & Render Free Tier Notes

## What was fixed

- **Keep-alive now targets the readiness endpoint.** `PING_URL` and the
  `RENDER_EXTERNAL_URL` fallback both point at `/health` instead of `/ping`.
  `/ping` always returned `200`, so it could not detect a broken webhook.
- **`/health` reflects real readiness.** It returns `503` until the runtime is
  started, and — when `WEBHOOK_AUTO_SET=true` — until the Telegram webhook has
  been registered successfully. A service with a failed webhook no longer
  reports healthy while ignoring every update.
- **Regression tests** cover the webhook-readiness gate, the unavailable state,
  and the webhook-disabled configuration.

## Verified locally

- Full suite: `390 passed` (`.venv\Scripts\python -m pytest`).
- Simulation: the self-ping loop repeatedly requested `/health` and never
  `/ping` against a local HTTP server.

## Render free tier limits (December 2026)

Source: <https://render.com/docs/free>

- Free web services **spin down after 15 minutes without inbound traffic** and
  take about **one minute to spin back up**.
- Each workspace gets **750 free instance hours per calendar month**, shared by
  **all** free web services. An always-on service consumes roughly 720–744
  hours per month.
- If the workspace exhausts 750 hours, Render **suspends every free web service
  in the workspace until the next month**.
- Free instances have **512 MB RAM**, a fractional CPU, **no persistent disk**,
  and **may be restarted at any time**. Render states free instances are not for
  production use.
- Blueprint-managed environment variables and `healthCheckPath` take effect only
  after the Blueprint is synced (or the equivalent settings are entered in the
  dashboard).

## Why the bot can still appear offline

1. **Instance-hour exhaustion.** Keeping both Kayi bots (PDF Bot and File to
   Link Bot) awake 24/7 needs roughly twice the workspace allowance. Render then
   suspends all free services until the monthly reset. This is the most likely
   cause of repeated multi-day outages.
2. **Blueprint not synced.** If `render.yaml` changes were never applied, the
   old `/ping` target or a missing `ENABLE_SELF_PING` value may still be live.
3. **Cold start.** Any request after a spin-down waits about a minute.
4. **Webhook misconfiguration.** An invalid token or public URL keeps `/health`
   at `503`; the logs show the registration retry messages.

## Owner deployment checklist

1. In the Render dashboard, confirm the service is Blueprint-managed and run a
   **Blueprint sync** (or set the values manually under Environment).
2. Verify: `ENABLE_SELF_PING=true`, `PING_URL=https://kayi-pdf-bot.onrender.com/health`,
   `SELF_PING_INTERVAL=600`, `WEBHOOK_AUTO_SET=true`, and
   `healthCheckPath=/health`.
3. Deploy the latest commit and open `/health`; it should return `200` with
   `"webhook_registered": true`.
4. Check **Billing → Included usage** for remaining free instance hours.
5. Do not keep both free services awake unless the workspace has enough hours.
   Letting the less-used service sleep is the cheapest reliable option.

## Realistic free alternatives (no migration without owner approval)

- Keep only the more important bot always awake and accept cold starts on the
  other.
- Use an external monitor/pinger sparingly; it does not create instance hours,
  but the service still consumes them while awake.
- An always-free VM (for example Oracle Cloud Always Free) or an existing
  home/office server can host the bots continuously without Render's idle
  spin-down, at the cost of maintenance.
- Render Starter ($7/month per service) removes spin-down; this requires owner
  approval and is intentionally not enabled here.
