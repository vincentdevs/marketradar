from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from pathlib import Path

from .models import utcnow
from .service import Radar
from .store import Store


def database_path() -> Path:
    return Path(os.environ.get("MARKETRADAR_DB", str(Path.cwd() / "data" / "radar.sqlite3")))


async def worker(radar: Radar, once=False):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def heartbeat():
        while not stop.is_set():
            radar.store.set_setting("worker_heartbeat", utcnow().isoformat())
            try:
                await asyncio.wait_for(stop.wait(), timeout=30)
            except TimeoutError:
                pass

    pulse = asyncio.create_task(heartbeat())
    try:
        while not stop.is_set():
            runs = await radar.run_due(max_sources=10)
            for run in runs:
                logging.info(
                    "collection %s source=%s status=%s inserted=%d error=%s",
                    run.id,
                    run.source_id,
                    run.status,
                    run.inserted,
                    run.error_code,
                )
            if once:
                return runs
            try:
                await asyncio.wait_for(stop.wait(), timeout=30)
            except TimeoutError:
                pass
    finally:
        stop.set()
        await pulse
        radar.store.set_setting("worker_heartbeat", None)


def main():
    parser = argparse.ArgumentParser(prog="marketradar", description="Marketing signals over MCP")
    parser.add_argument("--db", type=Path, default=database_path())
    sub = parser.add_subparsers(dest="command", required=True)
    server = sub.add_parser("serve", help="Run the MCP server; stdout is reserved for protocol messages")
    server.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    server.add_argument("--port", type=int, default=8741, choices=range(1024, 65536), metavar="1024..65535")
    worker_parser = sub.add_parser(
        "worker", help="Execute persistent cron schedules independently of agent sessions"
    )
    worker_parser.add_argument("--once", action="store_true")
    sub.add_parser("status", help="Print the current service state as JSON")
    args = parser.parse_args()
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "serve":
        from .http_auth import HttpOAuthConfig
        from .server import build_server

        try:
            auth = HttpOAuthConfig.from_env() if args.transport == "streamable-http" else None
        except ValueError as exc:
            server.error(str(exc))
        build_server(Radar(Store(args.db)), port=args.port, http_auth=auth).run(transport=args.transport)
        return

    radar = Radar(Store(args.db))
    if args.command == "status":
        print(radar.health().model_dump_json(indent=2))
    else:
        # One scheduler per database. MCP manual collections share SQLite's per-source run leases.
        import fcntl

        lock_path = radar.store.path.with_suffix(".worker.lock")
        with lock_path.open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(json.dumps({"ok": False, "error": {"code": "WORKER_ALREADY_RUNNING"}}), file=sys.stderr)
                raise SystemExit(1) from None
            runs = asyncio.run(worker(radar, args.once))
            if args.once:
                print(json.dumps({"ok": True, "runs": [r.model_dump(mode="json") for r in runs]}))


if __name__ == "__main__":
    main()
