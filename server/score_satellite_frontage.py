"""Score a saved satellite-only GeoJSON prediction against held-out frontage lines."""

import argparse
import json
import re
from itertools import pairwise
from pathlib import Path

from shapely.geometry import Polygon, shape
from shapely.ops import unary_union

from frontage_references import frontage_review_rows


def matched_indices(options):
    """Maximum one-to-one matching among pairs above the IoU threshold."""
    owners = {}

    def assign(guess, seen):
        for ref in options[guess]:
            if ref in seen:
                continue
            seen.add(ref)
            if ref not in owners or assign(owners[ref], seen):
                owners[ref] = guess
                return True
        return False

    for guess in range(len(options)):
        assign(guess, set())
    return owners


def score(guesses, references):
    zone = unary_union(references)
    scored = [(index, guess) for index, guess in enumerate(guesses, 1)
              if guess.intersection(zone).area >= .25 * guess.area]
    intersections = [[guess.intersection(reference).area for reference in references] for _, guess in scored]
    touched = [[row[column] >= .25 * reference.area for row in intersections]
               for column, reference in enumerate(references)]
    options = [[i for i, (ref, area) in enumerate(zip(references, row, strict=True))
                if area / (guess.area + ref.area - area) >= .5]
               for (_, guess), row in zip(scored, intersections, strict=True)]
    pairs = matched_indices(options)
    return {
        "referenceHouses": len(references),
        "streetPredictions": len(guesses),
        "predictionsInReferenceArea": len(scored),
        "missedReferenceHouses": [i for i, hits in enumerate(touched, 1) if not any(hits)],
        "splitReferenceHouses": [i for i, hits in enumerate(touched, 1) if sum(hits) > 1],
        "predictionsCrossingNeighbors": [i for (i, guess), row in zip(scored, intersections, strict=True)
                                        if sum(area >= .20 * guess.area for area in row) > 1],
        "iouAtLeastHalf": len(pairs),
        "matchedPairs": [{"reference": ref + 1, "prediction": scored[guess][0]}
                         for ref, guess in sorted(pairs.items())],
    }


def prediction_houses(document, street, single_street_export=False):
    """Select model-owned cells before opening any held-out reference lines."""
    if not isinstance(document, dict):
        raise ValueError("Expected a prediction FeatureCollection.")
    collection = document.get("geometry", document)
    if not isinstance(collection, dict):
        raise ValueError("Invalid prediction geometry.")
    tagged = collection.get("frontageSource") == "satellite"
    if collection.get("type") != "FeatureCollection" or not isinstance(collection.get("features"), list):
        raise ValueError("Expected a prediction FeatureCollection.")
    if "geometry" in document:
        if (document.get("status") != "ready" or document.get("kind") not in ("locality", "street")
                or not isinstance(document.get("satelliteScan"), dict) or "frontageReview" in document):
            raise ValueError("Only satellite scan responses can be scored.")
        if document.get("street") not in (street, None):
            raise ValueError("The prediction belongs to a different street.")
        tagged = True
    if "frontageSource" in collection and collection["frontageSource"] != "satellite":
        raise ValueError("Expected satellite predictions.")
    if collection.get("street") not in (None, street):
        raise ValueError("The prediction belongs to a different street.")
    guesses = []
    owners = set()
    for item in collection["features"]:
        if not isinstance(item, dict) or not isinstance(item.get("properties"), dict):
            raise ValueError("Invalid prediction feature.")
        props = item["properties"]
        if "draftId" in props or "registered" in props or "reference" in props:
            raise ValueError("The export includes manual or reference geometry.")
        kind = props.get("kind")
        owner = props.get("street")
        row = props.get("rowId", "")
        row_origin = re.fullmatch(r"([^/]+)/row-\d+--?1-\d+-\d+", row) if isinstance(row, str) else None
        # A historical scan with no usable pixels exported just <street>/road
        # and the gray areas. The explicit single-street option cannot override it.
        road_origin = re.fullmatch(r"([^/]+)/road", str(props.get("id", ""))) if kind == "road" else None
        origin = row_origin or road_origin
        if origin:
            if owner and owner != origin[1]:
                raise ValueError("Conflicting street ownership in the prediction.")
            owner = origin[1]
        if kind in ("row", "unresolved", "road", "missing-imagery"):
            if single_street_export and owner:
                owners.add(owner)
            continue
        # Older frozen, untagged exports have a producer-specific ID for each cell.
        native = (kind == "house" and props.get("estimated") is True and row_origin
                  and re.fullmatch(re.escape(row) + r"/[1-9]\d*", str(props.get("id", ""))))
        legacy = (props.get("kind") == "house" and str(props.get("id", "")).startswith("satellite-")
                  and str(row).startswith("satellite-"))
        external = (props.get("source") == "SamGeo + SAM 3"
                    or (props.get("kind") is None and "class" in props and isinstance(props.get("score"), (float, int))))
        scoped = (tagged and props.get("kind") == "house" and "street" in props) or native
        if not scoped and not (single_street_export and not tagged and (legacy or external)):
            raise ValueError("Expected satellite predictions with street ownership; for a single-street model export use --single-street-export.")
        if scoped or owner:
            owners.add(owner)
            if owner != street:
                continue
        outline = shape(item["geometry"])
        if outline.geom_type not in ("Polygon", "MultiPolygon") or outline.is_empty or not outline.is_valid:
            raise ValueError("Invalid prediction polygon.")
        guesses.append(outline)
    if not tagged and ((owners and street not in owners) or
                       (not owners and not guesses and not single_street_export)):
        raise ValueError("The export does not identify predictions for this street.")
    return guesses


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("street")
    parser.add_argument("prediction", type=Path)
    parser.add_argument("--single-street-export", action="store_true",
                        help="the input is an older satellite, SAM 3 or HOT single-street prediction without street labels")
    args = parser.parse_args()
    predictions = json.loads(args.prediction.read_text())
    try:
        guesses = prediction_houses(predictions, args.street, args.single_street_export)
    except (KeyError, TypeError, ValueError) as error:
        parser.error(str(error))
    references = [Polygon([*left, *reversed(right)])
                  for row in frontage_review_rows(args.street)
                  for group in row["properties"].get("estimatedSections", ())
                  for left, right in pairwise(group)]
    if not references:
        parser.error("The street has no held-out reference divisions.")
    print(json.dumps(score(guesses, references), indent=2))


if __name__ == "__main__":
    main()
