"""Tests must never write into the real data/uploads directory."""

from pathlib import Path

from src.config import settings


def test_upload_dir_is_isolated_during_tests():
    real = (Path(__file__).resolve().parents[1] / "data" / "uploads").resolve()
    assert Path(settings.upload_dir).resolve() != real
