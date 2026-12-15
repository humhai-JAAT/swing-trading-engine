"""One-shot trading cycle for EXTERNAL scheduling (GitHub Actions / cron-job.org).

The in-app APScheduler (engine/scheduler.py) runs these same two cycles
continuously while the Streamlit app is awake. On Streamlit Community Cloud the
app hibernates without traffic, which stops that scheduler. This script runs one
cycle and exits, so an always-on external trigger keeps the bot trading
regardless of the dashboard's sleep state.

DB + broker creds come from env vars (same names app.py bridges from st.secrets):
  DATABASE_URL, ANGELONE_{1,2}_{CLIENT_CODE,PASSWORD,TOTP_SECRET,API_KEY},
  GROWW_{1,2}_{API_KEY,API_SECRET,TOTP_SECRET}

Usage: python -m scripts.run_cycle --cycle scan|manage|both   (default: both)

Both cycles self-guard market hours/holidays/weekends and the dashboard's
stop flag, so it is safe to fire on a fixed schedule — closed-market runs are
no-ops. The scan's freshness / first-fire / used-arm-cycle gates make repeat
scans of the same 1H candle idempotent (no duplicate entries), so firing more
often than hourly is harmless.
"""

import argparse
import json
import sys


def main() -> int:
    ap = argparse.ArgumentParser(description="Run one STE trading cycle and exit.")
    ap.add_argument("--cycle", choices=("scan", "manage", "both"), default="both")
    args = ap.parse_args()

    # Import after arg parse so --help works without a DB/env.
    from engine import config, db, scheduler

    db.init_db()
    if db.get_setting("scheduler_stopped") == "1":
        print(json.dumps({"status": "skipped", "reason": "scheduler_stopped (dashboard)"}))
        return 0

    settings = config.load_settings()
    out: dict = {}
    failed = False

    # Manage first: never manage a position the same run that just opened it.
    if args.cycle in ("manage", "both"):
        try:
            out["manage"] = scheduler.run_position_management_cycle(settings)
        except Exception as e:  # one cycle's crash must not mask the other
            out["manage"] = {"status": "error", "error": str(e)}
            failed = True

    if args.cycle in ("scan", "both"):
        try:
            out["scan"] = scheduler.run_full_scan_cycle(settings)
        except Exception as e:
            out["scan"] = {"status": "error", "error": str(e)}
            failed = True

    print(json.dumps(out, default=str))
    return 1 if failed else 0  # non-zero => red run in Actions, so failures are visible


if __name__ == "__main__":
    sys.exit(main())
