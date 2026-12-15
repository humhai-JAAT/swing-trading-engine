# Keep the Streamlit app awake (reliable, no DB/broker creds)

The bot's scheduler runs **inside** the Streamlit app. Streamlit Community Cloud
hibernates the app after inactivity, which stops the scheduler. A plain HTTP
`curl`/GET does **not** keep it awake — the app counts a real browser session, so
`.github/workflows/keep_awake.yml` loads the page in a headless browser
(Playwright, `scripts/wake_streamlit.py`) 4×/day.

The only unreliable part was the **trigger**: GitHub's `schedule:` cron is
best-effort and was dropping runs (~1/day instead of 4). Fix = trigger the same
workflow from a **reliable external cron (cron-job.org)**. No database or broker
credentials are involved — this only opens the page.

## One-time setup

### 1. GitHub token (only credential needed)
Settings → Developer settings → **Fine-grained personal access tokens** → Generate:
- Repository access: only `humhai-JAAT/swing-trading-engine`
- Permissions → Repository → **Contents: Read and write** (needed to call the dispatch API)
- Copy the token (`github_pat_…`).

### 2. cron-job.org job (free account)
- **URL:** `https://api.github.com/repos/humhai-JAAT/swing-trading-engine/dispatches`
- **Method:** `POST`
- **Request headers:**
  ```
  Accept: application/vnd.github+json
  Authorization: Bearer github_pat_…YOUR_TOKEN…
  X-GitHub-Api-Version: 2022-11-28
  User-Agent: ste-keepawake
  ```
- **Request body:** `{"event_type":"wake"}`
- **Schedule (IST):** 4×/day — e.g. 02:00, 08:00, 14:00, 20:00 (every 6 h).
- A successful dispatch returns HTTP **204** (empty). Then the Actions tab shows a
  `keep-streamlit-awake` run each time.

That's it. The GitHub `schedule:` cron stays as a backup; cron-job.org is primary.

### Test now
Actions tab → **keep-streamlit-awake** → Run workflow (manual `workflow_dispatch`),
or just wait for the first cron-job.org fire. Green run = app loaded/awake.
