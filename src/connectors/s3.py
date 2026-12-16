"""S3-compatible connector (MinIO locally, AWS S3 alike).

Credentials come from ``<credentials_env>_ACCESS_KEY`` / ``_SECRET_KEY``
environment variables; they are handed to boto3 and never kept on the
connector or put in messages.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator, Optional

import boto3
from botocore.config import Config

from src.connectors.base import FetchResult, ItemRef


class S3Connector:
    kind = "s3"
    CONFIG_KEYS = {"bucket", "prefix", "endpoint_url", "credentials_env", "region"}

    def __init__(
        self,
        bucket: str,
        prefix: str = "",
        endpoint_url: Optional[str] = None,
        credentials_env: Optional[str] = None,
        region: str = "us-east-1",
    ) -> None:
        self.bucket = bucket
        self.prefix = prefix.lstrip("/")
        if self.prefix and not self.prefix.endswith("/"):
            self.prefix += "/"
        kwargs = {}
        if credentials_env:
            names = (f"{credentials_env}_ACCESS_KEY", f"{credentials_env}_SECRET_KEY")
            missing = [n for n in names if not os.environ.get(n)]
            if missing:
                raise ValueError(f"Missing S3 credentials in environment: {', '.join(missing)}")
            kwargs = {"aws_access_key_id": os.environ[names[0]], "aws_secret_access_key": os.environ[names[1]]}
        self._client = boto3.client(
            "s3", endpoint_url=endpoint_url or None, region_name=region,
            config=Config(retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=5, read_timeout=60),
            **kwargs,
        )

    def list_items(self) -> Iterator[ItemRef]:
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix):
            for obj in page.get("Contents", []):
                full_key = obj["Key"]
                if full_key.endswith("/"):
                    continue  # "folder" marker objects
                key = full_key[len(self.prefix):]
                yield ItemRef(
                    key=key, fingerprint=obj["ETag"].strip('"'), display_name=key.rsplit("/", 1)[-1],
                    uri=f"s3://{self.bucket}/{full_key}", size=obj.get("Size"),
                )

    def fetch(self, item: ItemRef, dest: Path, previous_fingerprint: Optional[str] = None) -> FetchResult:
        response = self._client.get_object(Bucket=self.bucket, Key=self.prefix + item.key)
        with open(dest, "wb") as f:
            for chunk in response["Body"].iter_chunks(1024 * 1024):
                f.write(chunk)
        return FetchResult(fingerprint=response["ETag"].strip('"'))
