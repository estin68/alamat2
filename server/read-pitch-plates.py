"""Read the two fixed photo crops used by the local pitch demo."""

import json
import sys
from pathlib import Path

from PIL import Image

from local_house_ocr import find_local_number

photo_path = Path(__file__).resolve().parent.parent / "pitch" / "taman-gates.jpg"
with Image.open(photo_path) as source:
    photo = source.convert("RGB")

width, height = photo.size
bounds = [(0, 0, width // 2, height), (width // 2, 0, width, height)]
has_second_photo = sys.argv[1] == "full"
readings = []

for index, box in enumerate(bounds):
    if index == 1 and not has_second_photo:
        readings.append({"number": None, "source": "missing"})
        continue
    result = find_local_number(photo.crop(box))
    readings.append({"number": result[0] if result else None, "source": "photo"})

print(json.dumps(readings))
