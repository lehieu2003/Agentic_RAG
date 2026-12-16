"""Folder connector: a directory under ``settings.sources_root`` (mounted read-only in compose)."""

from __future__ import annotations

import shutil
import unicodedata
from pathlib import Path
from typing import Iterator, Optional

from src.config import settings
from src.connectors.base import FetchResult, ItemRef


class FolderConnector:
    kind = "folder"

    def __init__(self, path: str) -> None:
        root = Path(settings.sources_root).resolve()
        rel = Path(path)
        target = (root / rel).resolve()
        if rel.is_absolute() or not target.is_relative_to(root):
            raise ValueError(f"Folder path must stay under the sources root: {path!r}")
        self.root = target

    @staticmethod
    def _fingerprint(p: Path) -> str:
        st = p.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"

    def list_items(self) -> Iterator[ItemRef]:
        if not self.root.is_dir():
            raise FileNotFoundError(f"Source folder not found: {self.root}")
        for p in sorted(self.root.rglob("*")):
            rel = p.relative_to(self.root)
            if not p.is_file() or any(part.startswith(".") for part in rel.parts):
                continue
            key = unicodedata.normalize("NFC", rel.as_posix())
            yield ItemRef(key=key, fingerprint=self._fingerprint(p), display_name=unicodedata.normalize("NFC", p.name),
                          uri=f"file://{p}", size=p.stat().st_size)

    def fetch(self, item: ItemRef, dest: Path, previous_fingerprint: Optional[str] = None) -> FetchResult:
        src = self._resolve(item.key)
        fingerprint = self._fingerprint(src)
        shutil.copyfile(src, dest)
        return FetchResult(fingerprint=fingerprint)

    def _resolve(self, key: str) -> Path:
        direct = self.root / key
        if direct.is_file():
            return direct
        # The key is NFC; the file on disk may be NFD (macOS).
        for p in self.root.rglob("*"):
            if p.is_file() and unicodedata.normalize("NFC", p.relative_to(self.root).as_posix()) == key:
                return p
        raise FileNotFoundError(key)
