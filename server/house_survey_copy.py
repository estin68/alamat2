"""English presentation text for previously saved survey evidence."""

import json
from pathlib import Path


_ARCHIVED_COPY = json.loads((Path(__file__).with_name("data") / "survey-archive-english.json").read_text(encoding="utf-8"))
_GENERATED_FIELDS = {"cue", "pairingCue", "divider", "technique", "obstruction", "viewChange", "observation", "reason", "message"}


def _english_phrase(value):
    if value in _ARCHIVED_COPY:
        return _ARCHIVED_COPY[value]
    parts = [part.strip() for part in value.split("；")]
    if len(parts) > 1 and all(part in _ARCHIVED_COPY for part in parts):
        return ". ".join(_ARCHIVED_COPY[part] for part in parts)
    return value


def english_archive(record):
    """Translate known generated captions while keeping original notes and evidence."""
    if isinstance(record, dict):
        return {key: _english_phrase(value) if key in _GENERATED_FIELDS and isinstance(value, str) else english_archive(value)
                for key, value in record.items()}
    if isinstance(record, list):
        return [english_archive(item) for item in record]
    return record
