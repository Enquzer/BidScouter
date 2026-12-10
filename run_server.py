"""
BidScouter - Server entry point
Run: python run_server.py
"""
import sys
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Ensure project root is on path
sys.path.insert(0, BASE_DIR)

# Load .env if present (for server deployment / local config)
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
except Exception:
    pass

# When running under pythonw.exe (no console), stdout/stderr are None.
# Redirect them to a log file so uvicorn/logging don't crash on startup.
if sys.stdout is None or sys.stderr is None:
    log_dir = os.path.join(BASE_DIR, "logs")
    os.makedirs(log_dir, exist_ok=True)
    _log_path = os.path.join(log_dir, "server.log")
    _log = open(_log_path, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log
    if sys.stderr is None:
        sys.stderr = _log

import uvicorn

if __name__ == "__main__":
    host = os.environ.get("BIDSCOUTER_HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", os.environ.get("BIDSCOUTER_PORT", "7800")))
    uvicorn.run(
        "backend.main:app",
        host=host,
        port=port,
        log_level="info",
        reload=False,
    )
