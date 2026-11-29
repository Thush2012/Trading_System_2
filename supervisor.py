import json
import logging
import os
import subprocess
import sys
import time
from urllib import request as urllib_request

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] (Supervisor) %(message)s",
)
log = logging.getLogger("Supervisor")

EXECUTOR_SCRIPT = "executor.py"
BASE_BACKOFF_SEC = 5
MAX_BACKOFF_SEC = 60
HEALTHY_UPTIME_RESET_SEC = 300.0
CRASH_LOOP_THRESHOLD = 3

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")


def send_supervisor_alert(message: str) -> None:
    """Sends a non-blocking alert to Telegram if credentials are configured."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = json.dumps({"chat_id": TELEGRAM_CHAT_ID, "text": message}).encode("utf-8")
        req = urllib_request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib_request.urlopen(req, timeout=4.0):
            pass
    except Exception as exc:
        log.warning(f"Failed to send Telegram supervisor alert: {exc}")


def run_supervisor() -> None:
    log.info("Institutional Trading Supervisor initialized (Watchdog + Backoff Mode).")
    backoff_sec = BASE_BACKOFF_SEC
    consecutive_fast_crashes = 0

    while True:
        if not os.path.exists(EXECUTOR_SCRIPT):
            log.error(f"Target script '{EXECUTOR_SCRIPT}' not found in directory: {os.getcwd()}")
            time.sleep(10)
            continue

        log.info(f"Launching Institutional Executor ({EXECUTOR_SCRIPT}) using active virtual environment...")
        start_ts = time.monotonic()

        try:
            process = subprocess.Popen([sys.executable, EXECUTOR_SCRIPT])
            returncode = process.wait()
            uptime_sec = time.monotonic() - start_ts

            if returncode == 0:
                log.info("Executor process exited cleanly (code 0).")
                backoff_sec = BASE_BACKOFF_SEC
                consecutive_fast_crashes = 0
            else:
                log.warning(
                    f"Executor process exited with code {returncode} after {uptime_sec:.1f}s uptime."
                )
                if uptime_sec >= HEALTHY_UPTIME_RESET_SEC:
                    backoff_sec = BASE_BACKOFF_SEC
                    consecutive_fast_crashes = 0
                else:
                    consecutive_fast_crashes += 1
                    backoff_sec = min(backoff_sec * 2, MAX_BACKOFF_SEC)

                if consecutive_fast_crashes >= CRASH_LOOP_THRESHOLD:
                    alert_msg = (
                        f"⚠️ Supervisor Crash Loop Alert: {EXECUTOR_SCRIPT} crashed "
                        f"{consecutive_fast_crashes} times rapidly (exit code {returncode}). "
                        f"Backing off for {backoff_sec}s."
                    )
                    log.error(alert_msg)
                    send_supervisor_alert(alert_msg)

        except KeyboardInterrupt:
            log.info("Supervisor interrupted by user. Shutting down...")
            break
        except Exception as exc:
            uptime_sec = time.monotonic() - start_ts
            consecutive_fast_crashes = 0 if uptime_sec >= HEALTHY_UPTIME_RESET_SEC else consecutive_fast_crashes + 1
            backoff_sec = BASE_BACKOFF_SEC if uptime_sec >= HEALTHY_UPTIME_RESET_SEC else min(backoff_sec * 2, MAX_BACKOFF_SEC)
            log.error(f"Executor process crashed with exception: {exc}")

        log.warning(f"Restarting executor sequence in {backoff_sec} seconds...")
        try:
            time.sleep(backoff_sec)
        except KeyboardInterrupt:
            log.info("Supervisor interrupted during backoff. Shutting down...")
            break


if __name__ == "__main__":
    run_supervisor()