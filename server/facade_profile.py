"""Appearance fields shared by photo evidence and delivery."""

from house_number_vision import object_schema

TEXT_FIELDS = {"wallColor": 48, "doorStyle": 72, "plateLocation": 100, "recognitionHint": 200, "recognitionHintZh": 120}
NULL_TEXT = {"type": ["string", "null"]}
APPEARANCE_SCHEMA = object_schema({
    **dict.fromkeys(TEXT_FIELDS, NULL_TEXT),
    "storeys": {"type": ["integer", "null"]},
    "fullHeightBox": {"anyOf": [
        {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "integer"}},
        {"type": "null"},
    ]},
    "features": {"type": "array", "maxItems": 2, "items": {"type": "string"}},
})

APPEARANCE_PROMPT = (
    "For each mark describe only fixed, street-visible details of the same frontage, using the color full image. "
    "Set appearance to null if the mark cannot be assigned to a single frontage. Ignore neighboring buildings, "
    "people, vehicles, movable objects, and unrelated text. To count storeys, both the actual top roofline "
    "with visible space above it and the ground at the foot of that same facade must be in the full image. "
    "If the facade continues off the top of the picture, return null for storeys and fullHeightBox, even when "
    "several rows of windows are visible. Otherwise give fullHeightBox from actual roofline to ground as "
    "[left, top, right, bottom] on the FULL image's 0 to 1000 scale, regardless of the mark's view. "
    "Use null for unknown fields and at most two specific fixed features (for example a blue fascia or permanent awning). "
    "Describe the plate location as seen facing the building from the street. Return short phrases in English, "
    "plus one short courier instruction in English (recognitionHint) and Simplified Chinese (recognitionHintZh). Ground both "
    "in the reported features and plate location. Keep the floor count in storeys only, out of the other fields. "
    "Do not infer access, coordinates, or directions along the road."
)


def clean_text(value, limit):
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value if 0 < len(value) <= limit and value.isprintable() else None


def clean_appearance(value):
    if not isinstance(value, dict):
        return None
    result = {key: clean_text(value.get(key), limit) for key, limit in TEXT_FIELDS.items()}
    storeys = value.get("storeys")
    bounds = value.get("fullHeightBox")
    if (type(storeys) is int and 1 <= storeys <= 30 and isinstance(bounds, list) and len(bounds) == 4
            and all(type(axis) is int and 0 <= axis <= 1000 for axis in bounds)
            and bounds[0] < bounds[2] and 20 <= bounds[1] < bounds[3] <= 980):
        result["storeys"] = storeys
    features = value.get("features")
    if isinstance(features, list):
        result["features"] = list(dict.fromkeys(text for item in features[:2] if (text := clean_text(item, 72))))
    if not any(item for key, item in result.items() if key not in {"recognitionHint", "recognitionHintZh"}):
        return None
    return {key: item for key, item in result.items() if item}


def recognition_hint(appearance):
    if not appearance:
        return None
    return appearance.get("recognitionHint") or " · ".join(
        [appearance[key] for key in ("wallColor", "doorStyle", "plateLocation") if appearance.get(key)]
        + appearance.get("features", [])
    ) or None
