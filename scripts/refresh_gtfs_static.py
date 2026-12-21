"""Polite CLI helper to download/index NTA GTFS_Irish_Rail.zip into SQLite.

Respects ETag / Last-Modified (HTTP 304 skips rebuild) and the minimum refresh interval
(24h default) unless --force is passed. Can also ingest a local zip via --from-zip.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from irish_rail_api.config import Settings
from irish_rail_api.gtfs_static import GtfsStaticStore


async def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh NTA GTFS_Irish_Rail.zip into SQLite.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass the local 24h minimum refresh interval (still sends If-None-Match / If-Modified-Since).",
    )
    parser.add_argument(
        "--from-zip",
        type=Path,
        default=None,
        help="Load directly from a local GTFS_Irish_Rail.zip file instead of fetching over HTTP.",
    )
    parser.add_argument("--etag", type=str, default=None, help="Optional ETag when using --from-zip.")
    parser.add_argument(
        "--last-modified",
        type=str,
        default=None,
        help="Optional Last-Modified header when using --from-zip.",
    )
    args = parser.parse_args()

    settings = Settings.from_env()
    store = GtfsStaticStore(settings)

    if args.from_zip:
        status = store.load_from_zip_path(
            args.from_zip, etag=args.etag, last_modified=args.last_modified
        )
        print(json.dumps({"action": "loaded_local_zip", "status": status.model_dump()}, indent=2))
        return

    result = await store.refresh_from_url(force=args.force)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
