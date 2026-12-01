# External keep-alive (GitHub Actions) — manual installation

Current `gh` tokens / PATs without the **`workflow`** scope cannot create or update
`.github/workflows/*.yml`. This is why `deploy/keepalive.yml` is committed as a
template instead of being pushed as `.github/workflows/keepalive.yml`. No hosting
change is needed; **keep PDF Bot in its existing separate Render workspace/account.**

## Exact steps

1. **Re-authenticate with `workflow` scope** (choose one):
   - GitHub CLI: `gh auth refresh -h github.com -s workflow,repo` (add `workflow`;
     `repo` is needed to push to the repo). Or `gh auth login -s workflow,repo`.
   - Classic PAT: create a token with `repo` **and `workflow`** scopes at
     `https://github.com/settings/tokens`, then set it as your git credential or
     `GH_TOKEN`. Do not paste the token into chat or commit it.
   - **If you set `GH_TOKEN`, run `gh auth setup-git --hostname github.com`**
     (or install a git credential helper) and use an **HTTPS** remote for the
     push; `GH_TOKEN` alone does not rewrite an existing git credential.
     Keep direct Git-credential installation as the alternative.
   - Fine-grained PAT: grant repository `Contents: Read and write` **and**
     `Workflows: Read and write`.
2. **Copy the template** in your clone:
   ```powershell
   New-Item -ItemType Directory -Force .github/workflows | Out-Null
   Copy-Item deploy/keepalive.yml .github/workflows/keepalive.yml
   ```
   (macOS/Linux: `mkdir -p .github/workflows && cp deploy/keepalive.yml .github/workflows/keepalive.yml`.)
3. **Edit `TARGET_URL`** in `.github/workflows/keepalive.yml` if your Render URL
   differs. Keep `/health` (liveness), not `/ready`. Default for this repo:
   `https://kayi-pdf-bot.onrender.com/health`. Keep `workflow_dispatch`.
4. **Commit and push to `main`** using the workflow-scoped token:
   ```powershell
   git add .github/workflows/keepalive.yml
   git commit -m "chore: add external Render keep-alive"
   git push origin main
   ```
5. **Verify**: `gh workflow list`, then `gh workflow run "Keep Render service awake"`.
   Or GitHub -> Actions -> `Keep Render service awake` -> `Run workflow`.
   Scheduled runs use `*/5 * * * *`; GitHub scheduling can be delayed.

## If you cannot recreate the file with a token

Manually create `.github/workflows/keepalive.yml` in the GitHub UI with the same
contents, or create the scheduled workflow in **Actions -> New workflow**. A
token without `workflow` scope cannot write workflow files via `git push`/API.
