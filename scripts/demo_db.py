"""Demo helpers that need Python: reset the demo data, and make the 'status renamed' spec.

Usage (via scripts/demo.sh):
  uv run python scripts/demo_db.py reset
  uv run python scripts/demo_db.py rename-status <openapi.yaml> <out.yaml>
"""

import asyncio
import sys
from pathlib import Path

import psycopg
import yaml

from app.config import Settings
from app.db import with_ca_bundle

TABLES = "notifications, chunks, change_impacts, api_changes, contract_versions, services"


async def reset() -> None:
    settings = Settings()
    url = settings.database_url_unpooled or settings.database_url
    async with await psycopg.AsyncConnection.connect(with_ca_bundle(url), autocommit=True) as conn:
        await conn.execute(f"TRUNCATE {TABLES} CASCADE")  # type: ignore[arg-type]
    host = psycopg.conninfo.conninfo_to_dict(url).get("host")
    print(f"Demo data cleared on {host}.")


def rename_status(src: str, dst: str) -> None:
    spec = yaml.safe_load(Path(src).read_text())
    shipment = spec["components"]["schemas"]["Shipment"]
    shipment["properties"]["shipmentStatus"] = shipment["properties"].pop("status")
    shipment["required"] = ["shipmentStatus" if r == "status" else r for r in shipment.get("required", [])]
    Path(dst).write_text(yaml.safe_dump(spec, sort_keys=False))


if __name__ == "__main__":
    if sys.argv[1:2] == ["reset"]:
        asyncio.run(reset())
    elif sys.argv[1:2] == ["rename-status"] and len(sys.argv) == 4:
        rename_status(sys.argv[2], sys.argv[3])
    else:
        sys.exit(__doc__)
