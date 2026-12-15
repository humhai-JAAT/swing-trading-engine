# External scheduler (always-on, no server)

The trading cycle runs on **GitHub Actions** (always-on compute), triggered by an
external cron (**cron-job.org**). This decouples the bot from the Streamlit
dashboard: the app can hibernate and the bot keeps trading, because the scan +
position-management cycles no longer depend on the in-app APScheduler.

- Entry point: [`scripts/run_cycle.py`](scripts/run_cycle.py) — runs one cycle and exits.
- Workflow: [`.github/workflows/trade_cycle.yml`](.github/workflows/trade_cycle.yml).
- Repo is **public** → Actions minutes are unlimited/free.

Both cycles self-guard market hours, weekends, NSE holidays, and the dashboard's
stop flag (`scheduler_stopped`), so closed-market triggers are harmless no-ops.
The scan is idempotent per 1H candle (freshness / first-fire / used-arm-cycle
gates), so extra scans never double-enter.

---

## One-time setup

### 1. Add repo secrets (Settings → Secrets and variables → Actions → New repository secret)

Copy the **same values** from the Streamlit Cloud app's secrets (Manage app → Secrets).
Add each as a separate secret, same name:

```
DATABASE_URL            <- the Supabase POOLER url (same one Streamlit uses)
ANGELONE_1_CLIENT_CODE
ANGELONE_1_PASSWORD
ANGELONE_1_TOTP_SECRET
ANGELONE_1_API_KEY
ANGELONE_2_CLIENT_CODE   (only if you run a 2nd AngelOne account)
ANGELONE_2_PASSWORD
ANGELONE_2_TOTP_SECRET
ANGELONE_2_API_KEY
GROWW_1_API_KEY
GROWW_1_API_SECRET
GROWW_1_TOTP_SECRET
GROWW_2_API_KEY          (only if you run a 2nd Groww account)
GROWW_2_API_SECRET
GROWW_2_TOTP_SECRET
```

At minimum `DATABASE_URL` + one broker account. Secrets are safe on a public repo
(never printed in logs, never exposed to fork PRs).

### 2. Test the workflow manually (before wiring cron)

Actions tab → **trade-cycle** → Run workflow → cycle `both`. Check the
"Run cycle" step prints JSON like `{"manage": {...}, "scan": {...}}` and the run
is green. (Outside market hours you'll see `closed_hours` / `closed_weekend` —
that's correct.)

### 3. Create a GitHub token for cron-job.org

Settings → Developer settings → **Fine-grained personal access tokens** → Generate:
- Repository access: only `humhai-JAAT/swing-trading-engine`
- Permissions → Repository → **Contents: Read and write** (required to call the dispatch API)
- Copy the token (`github_pat_…`).

### 4. Create the cron-job.org jobs (free account)

Both jobs POST to the GitHub dispatch API. Common settings for each job:

- **URL:** `https://api.github.com/repos/humhai-JAAT/swing-trading-engine/dispatches`
- **Method:** `POST`
- **Request headers:**
  ```
  Accept: application/vnd.github+json
  Authorization: Bearer github_pat_…YOUR_TOKEN…
  X-GitHub-Api-Version: 2022-11-28
  User-Agent: ste-cron
  ```
- **Timezone:** Asia/Kolkata

**Job A — entry scan (hourly):**
- Body: `{"event_type":"scan"}`
- Schedule: minute **16**, hours **9,10,11,12,13,14,15**, days **Mon–Fri**
  (fires 09:16–15:16 IST, 1 min after each hourly candle close).

**Job B — position management (frequent):**
- Body: `{"event_type":"manage"}`
- Schedule: **every 5 minutes**, hours **9–15**, days **Mon–Fri**.

A successful dispatch returns HTTP **204** (empty body) — cron-job.org will show
the job as OK. Then watch the Actions tab: each POST starts a `trade-cycle` run.

---

## Notes / limits

- **GitHub `schedule` backup:** the workflow also has a best-effort GitHub cron for
  the *scan* only (`46 3-9 * * 1-5` UTC). If cron-job.org ever misses, entries are
  still covered; exits (manage) rely on cron-job.org.
- **Broker login per run:** each Actions run is a fresh process, so it logs in to
  the broker(s) every cycle (no session reuse across runs). Fine at scan-hourly +
  manage-5min. `ponytail:` if a broker starts rate-limiting logins, cache the
  session token in the DB and reuse it across runs — upgrade only if it bites.
- **Turn the bot off:** set `scheduler_stopped=1` from the dashboard (Danger Zone)
  — `run_cycle.py` honors it and skips, same as the in-app scheduler.
- The old `keep_awake.yml` / `wake_streamlit.py` (Playwright app-waker) is now
  optional — keep it only if you still want the dashboard reachable without a
  manual visit. The bot no longer depends on it.
