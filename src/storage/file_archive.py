"""Immutable, content-addressed copies of ingested files.

Every ingested version keeps its exact bytes at ``<root>/.versions/<sha256><ext>``
so lineage can point at the file a version was built from, even after the
served copy at ``<root>/<doc_name>`` has been replaced or deleted.
"""

import os
import shutil
import uuid
from pathlib import Path

ARCHIVE_DIR = ".versions"


class FileArchive:
    """Content-addressed file store under ``<root>/.versions``."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def path_for(self, sha256: str, ext: str) -> Path:
        return self.root / ARCHIVE_DIR / f"{sha256}{ext}"

    def store(self, src: Path, sha256: str, ext: str) -> Path:
        """Copy ``src`` into the archive unless that content is already there."""
        target = self.path_for(sha256, ext)
        if target.exists():
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp_{uuid.uuid4().hex[:8]}")
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return target
