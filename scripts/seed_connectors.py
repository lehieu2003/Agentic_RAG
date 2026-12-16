"""Declare the demo document sources through the API (safe to run repeatedly).

    python scripts/seed_connectors.py                    # API on http://localhost:8000
    python scripts/seed_connectors.py --api http://host:8000

Creates, unless a connector of that name already exists:
  - demo-folder:  ./data/sources/demo (mounted read-only at /sources in compose), manual
  - s3-docs:      bucket `rag-docs` on the compose S3 store (SeaweedFS), every 15 minutes;
                  credentials come from S3_ACCESS_KEY / S3_SECRET_KEY in the API and worker env
  - fastapi-docs: up to 20 pages of the FastAPI docs sitemap, every 60 minutes

The API checks each source once on creation, so the S3 store must be up (and the site reachable).
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List

import httpx

API_PREFIX = "/api/v1"

DEMO_CONNECTORS: List[Dict[str, Any]] = [
    {
        "name": "demo-folder",
        "kind": "folder",
        "config": {"path": "demo", "allow_empty": True},
    },
    {
        "name": "s3-docs",
        "kind": "s3",
        "config": {
            "bucket": "rag-docs",
            "endpoint_url": "http://s3:8333",
            "credentials_env": "S3",
            "allow_empty": True,
        },
        "schedule_minutes": 15,
    },
    {
        "name": "fastapi-docs",
        "kind": "web",
        "config": {
            "sitemap_url": "https://fastapi.tiangolo.com/sitemap.xml",
            "max_pages": 20,
            "min_interval_s": 1.0,
        },
        "schedule_minutes": 60,
    },
]


class SeedError(RuntimeError):
    pass


def seed(client: Any) -> List[str]:
    """Create the missing demo connectors; return the names created by this call.

    `client` is anything with httpx-style ``get``/``post`` bound to the API base URL
    (an ``httpx.Client`` or FastAPI's ``TestClient``).
    """
    r = client.get(f"{API_PREFIX}/connectors")
    if r.status_code != 200:
        raise SeedError(f"Listing connectors failed ({r.status_code}): {r.text}")
    existing = {c["name"] for c in r.json()}
    created: List[str] = []
    for spec in DEMO_CONNECTORS:
        if spec["name"] in existing:
            continue
        r = client.post(f"{API_PREFIX}/connectors", json=spec)
        if r.status_code == 409:  # created concurrently: still idempotent
            continue
        if r.status_code != 201:
            raise SeedError(f"Creating {spec['name']} failed ({r.status_code}): {r.text}")
        created.append(spec["name"])
    return created


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default="http://localhost:8000", help="API base URL")
    parser.add_argument("--api-key", default=None, help="X-API-Key header, if the API requires one")
    args = parser.parse_args(argv)
    headers = {"X-API-Key": args.api_key} if args.api_key else {}
    with httpx.Client(base_url=args.api, headers=headers, timeout=120) as client:
        try:
            created = seed(client)
        except (SeedError, httpx.HTTPError) as e:
            print(f"Seed failed: {e}", file=sys.stderr)
            return 1
    print("Created: " + (", ".join(created) if created else "nothing (all demo connectors exist)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
