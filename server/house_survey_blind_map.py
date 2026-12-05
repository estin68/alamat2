"""Fetch the single Google hybrid map for the held-out street inventory at native scale."""

import argparse
from pathlib import Path

from house_survey_blind_capture import load, persist, retry
from house_survey_google import GoogleSurvey, lng_lat, world
from house_survey_store import atomic_bytes


def base_map(root):
    cases = load(root / "trial" / "cases.json")
    xs, ys = zip(*(world(c["point"]["lng"], c["point"]["lat"]) for c in cases))
    center = lng_lat((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
    zoom = 18
    while (max(xs) - min(xs)) * 2 / 2 ** (20 - zoom) > 1120 or (max(ys) - min(ys)) * 2 / 2 ** (
        20 - zoom
    ) > 1120:
        zoom -= 1
    provider = GoogleSurvey(lambda _: None)
    data = retry(
        lambda: provider.request(
            "staticmap",
            provider.map_key,
            {
                "center": f"{center[1]:.8f},{center[0]:.8f}",
                "zoom": zoom,
                "size": "640x640",
                "scale": 2,
                "maptype": "hybrid",
                "format": "png",
            },
            "blind_result_map",
        )
    )
    atomic_bytes(root / "report" / "google-map.png", data)
    persist(
        root / "report" / "map-config.json",
        {"center": center, "zoom": zoom, "scale": 2, "width": 1280, "height": 1280},
    )


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv(Path.cwd() / ".env.local")
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("work", type=Path)
    base_map(p.parse_args().work)
