"""Read one explicit public source in temporary storage; no production records or schedules."""

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from marketradar.models import AccountInput, SourceInput
from marketradar.service import Radar
from marketradar.store import Store


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--kind", choices=["greenhouse", "lever", "rss"], required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--account-domain", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="marketradar-smoke-") as directory:
        radar = Radar(Store(Path(directory) / "smoke.sqlite3"))
        account = radar.upsert_account(
            AccountInput(domain=args.account_domain, name="Explicit smoke-test account")
        )
        source = radar.add_source(
            SourceInput(
                name="Public source smoke test",
                account_id=account.id,
                kind=args.kind,
                url=args.url,
                signal_type="news" if args.kind == "rss" else "hiring",
            )
        )
        run = await radar.run_source(source.id)
        print(
            json.dumps(
                {"source_kind": args.kind, "temporary_storage": True, "run": run.model_dump(mode="json")}
            )
        )
        raise SystemExit(0 if run.status == "succeeded" else 1)


if __name__ == "__main__":
    asyncio.run(main())
