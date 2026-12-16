#!/usr/bin/env python3
"""Ping BidScouter on Render periodically to keep the service warm.

Usage:
  python scripts/keep_alive.py
  python scripts/keep_alive.py --url https://bidscouter.onrender.com/ --interval 600
  python scripts/keep_alive.py --once
"""

from __future__ import annotations

import argparse
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


DEFAULT_URL = "https://bidscouter.onrender.com/"
DEFAULT_INTERVAL_SECONDS = 10 * 60


def ping(url: str, timeout: float) -> tuple[bool, str]:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "BidScouter-KeepAlive/1.0 (+https://bidscouter.onrender.com/)"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            # Read a small amount to complete the request; avoid downloading large bodies.
            response.read(1024)
            return 200 <= int(status) < 400, f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe a URL every N minutes to keep it active.")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"URL to probe (default: {DEFAULT_URL})")
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL_SECONDS,
        help=f"Seconds between probes (default: {DEFAULT_INTERVAL_SECONDS}, i.e. 10 minutes)",
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="Request timeout in seconds (default: 60)")
    parser.add_argument("--once", action="store_true", help="Send a single probe and exit")
    args = parser.parse_args(argv)

    if args.interval < 1:
        parser.error("--interval must be >= 1")
    if args.timeout <= 0:
        parser.error("--timeout must be > 0")

    print(f"Keep-alive target: {args.url}")
    print(f"Interval: {args.interval}s ({args.interval / 60:.2f} min)")
    if args.once:
        print("Mode: once")
    else:
        print("Mode: continuous (Ctrl+C to stop)")

    failures = 0
    while True:
        started = time.monotonic()
        ts = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        ok, detail = ping(args.url, args.timeout)
        status = "OK" if ok else "FAIL"
        print(f"[{ts}] {status} {detail} url={args.url}", flush=True)
        if not ok:
            failures += 1

        if args.once:
            return 0 if ok else 1

        elapsed = time.monotonic() - started
        sleep_for = max(0, args.interval - elapsed)
        try:
            time.sleep(sleep_for)
        except KeyboardInterrupt:
            print(f"\nStopped. Failed probes: {failures}")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
