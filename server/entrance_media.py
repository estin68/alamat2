"""Approved entrance photo metadata and storage."""

import os
import re
from pathlib import Path

KEY = re.compile(r"[A-Za-z0-9_-]{1,80}")
ROUTE = re.compile(r"/v1/claim/entrance-media/([A-Za-z0-9_-]{1,80})")
MAX_BYTES = 4 * 1024 * 1024


def photo_metadata(value):
    if (not isinstance(value, dict) or set(value) != {"assetKey", "kind", "visibility"}
            or not isinstance(value["assetKey"], str) or not KEY.fullmatch(value["assetKey"])
            or value["kind"] != "photo" or value["visibility"] not in ("public", "resident")):
        raise ValueError("Entrance media requires an approved photo key and explicit visibility.")
    return value


def photo_path(key):
    directory = os.environ.get("ALAMAT_ENTRANCE_MEDIA_DIR")
    if not directory or not KEY.fullmatch(key):
        return None
    try:
        root = Path(directory).resolve(strict=True)
        path = (root / f"{key}.webp").resolve(strict=True)
        if path.parent == root and path.is_file():
            return path
    except (OSError, RuntimeError):
        pass
    return None


def read_photo(key):
    path = photo_path(key)
    if path is not None:
        try:
            with path.open("rb") as source:
                data = source.read(MAX_BYTES + 1)
            if 12 < len(data) <= MAX_BYTES and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                return data
        except OSError:
            pass
    return None
