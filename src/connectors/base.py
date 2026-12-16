"""Connector interface and document naming rules."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional, Protocol

_NAME_RE = re.compile(r"^[a-z0-9-]{1,40}$")


@dataclass(frozen=True)
class ItemRef:
    """One item at a source. ``fingerprint`` is cheap to get without downloading
    the content; an empty fingerprint means "unknown until fetched" (web)."""

    key: str
    fingerprint: str
    display_name: str
    uri: str
    size: Optional[int] = None


@dataclass(frozen=True)
class FetchResult:
    fingerprint: str
    not_modified: bool = False


class Connector(Protocol):
    kind: str

    def list_items(self) -> Iterator[ItemRef]: ...

    def fetch(self, item: ItemRef, dest: Path, previous_fingerprint: Optional[str] = None) -> FetchResult: ...


def validate_name(name: str) -> str:
    """Connector names are part of document names: ``[a-z0-9-]{1,40}``."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError("Connector name must match [a-z0-9-]{1,40}.")
    return name


def doc_name_for(connector_name: str, key: str) -> str:
    """Flat, collision-free document name for an item: ``<connector>__<key with / -> __>``."""
    key = unicodedata.normalize("NFC", key).strip("/")
    parts = key.split("/")
    if not key or any(p in ("", ".", "..") for p in parts) or any(ord(ch) < 32 for ch in key):
        raise ValueError(f"Unsafe item key: {key!r}")
    return unicodedata.normalize("NFC", f"{validate_name(connector_name)}__{'__'.join(parts)}")
