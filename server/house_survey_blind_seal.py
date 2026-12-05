"""Resolve a reference plaque in the original Google viewer before unblinding the trial."""

import argparse
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore

from house_survey_blind_capture import load, memo, parallel, persist, retry
from house_survey_camera import reframe
from house_survey_geometry import image_box
from house_survey_google import GoogleSurvey, compare_literal, plate_literal
from house_survey_store import atomic_bytes
from street_view_geometry import SIZE, image_ray, make_pose

REVIEW_LOCK = BoundedSemaphore(3)
FIXED = {"gatepost", "gate", "door", "wall", "fixed_mailbox"}


def native_review(root, k, home, by_frame, provider):
    root_ref = root / "reference" / k
    path = root_ref / "proof" / home["id"]
    dest = root_ref / "review" / home["id"]
    choices = sorted(home["observations"], key=lambda v: (not bool(v["sign"]), v["angle"]))[:2]
    for i, obs in enumerate(choices, 1):
        recorded = path / f"mounted-{i}.json"
        if not recorded.exists():
            continue
        frame = by_frame[obs["frame"]]
        pose = frame["pose"]
        box = obs["sign"]
        if not box:
            gate = obs["box"]
            heading, pitch = image_ray(
                pose, (gate[0] + gate[2]) * SIZE / 2000, (gate[1] + gate[3]) * SIZE / 2000
            )
            pose = make_pose(pose, heading, pitch + 4, 62)
            box = image_box(load(path / f"find-{i}.json").get("box"))
        if not box or not (narrow := reframe(pose, box, 18)):
            continue
        pose, focus = narrow
        photo = dest / f"native-{i}.jpg"
        if not photo.exists():
            with REVIEW_LOCK:
                result = provider.native_frame(pose)
            if result is None:
                continue
            atomic_bytes(photo, result[1])
        raw = photo.read_bytes()
        mark = memo(
            dest / f"localize-{i}.json", lambda: retry(lambda: provider.read_mounted_marker(raw, focus))
        )
        plate = plate_literal(mark.get("literal"))
        actual = image_box(mark.get("box"))
        if not plate or not actual or mark.get("mount") not in FIXED:
            continue

        def crop():
            read, data = retry(lambda: provider.blind_read(raw, actual))
            atomic_bytes(dest / f"crop-{i}.png", data)
            return read

        read = memo(dest / f"read-{i}.json", crop)
        if compare_literal(plate) != compare_literal(plate_literal(read.get("number"))):
            continue
        reference = (root / frame["file"]).read_bytes()
        owner = memo(
            dest / f"owner-{i}.json",
            lambda: retry(
                lambda: provider.verify_plate_house(
                    raw,
                    actual,
                    "Inspect the marked permanent fixture.",
                    reference,
                    f"The target entrance gate is at {obs['box']} in this image. Compare the physical attachments.",
                )
            ),
        )
        if owner.get("sameHouse"):
            return {
                "plate": plate,
                "reason": "native_reference",
                "context": frame["file"],
                "detail": str(photo.relative_to(root)),
                "crop": str((dest / f"crop-{i}.png").relative_to(root)),
                "gate": obs["box"],
                "sign": actual,
                "pano": pose["pano"],
            }
    return {"plate": None, "reason": "native_unresolved"}


def seal(root, street):
    branch = root / "reference" / street
    contract = root / "trial" / "contract.json"
    if contract.is_file() and (root / "trial" / "arms").exists():
        stamp = branch / "seal.json"
        expected = load(contract)["inputs"][f"reference/{street}/seal.json"]
        if (
            sha256(stamp.read_bytes()).hexdigest() != expected
            or sha256((branch / "sealed-truth.json").read_bytes()).hexdigest() != load(stamp)["sha256"]
        ):
            raise ValueError("The sealed answers do not match the active trial")
        return
    audit = load(root / "gate-audit.json")["decisions"]
    reviews = load(root / "reference-audit.json") if (root / "reference-audit.json").exists() else {}
    base = {v["id"]: v for v in load(branch / "truth.json") if v["id"] not in audit}
    homes = {v["id"]: v for v in load(branch / "gates.json")}
    frames = {v["id"]: v for v in load(root / "cameras" / street / "frames.json")}
    provider = GoogleSurvey(lambda _: None)

    def inspect(key):
        row = base[key]
        needs_review = key in reviews and not (reviews[key].get("address") or reviews[key].get("unscorable"))
        if (not row["plate"] or needs_review) and list((branch / "proof" / key).glob("mounted-*")):
            result = memo(
                branch / "review" / key / "result.json",
                lambda: native_review(root, street, homes[key], frames, provider),
            )
            if result["plate"] or key in reviews:
                row.update(result)
        if key in reviews and reviews[key].get("unscorable"):
            row.update(plate=None, reason="independent_literal_uncertain")
        elif key in reviews and reviews[key].get("address") and row.get("plate"):
            row.update(
                inscription=row["plate"],
                plate=reviews[key]["address"],
                streetMarking=reviews[key].get("streetMarking"),
            )

    parallel(base, inspect, 4)
    output = branch / "sealed-truth.json"
    persist(output, list(base.values()))
    persist(
        branch / "seal.json",
        {
            "sha256": sha256(output.read_bytes()).hexdigest(),
            "gates": len(base),
            "known": sum(bool(v["plate"]) for v in base.values()),
        },
    )
    print("sealed", street, load(branch / "seal.json"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("street", choices=["12", "13"])
    args = parser.parse_args()
    from dotenv import load_dotenv

    load_dotenv(Path.cwd() / ".env.local")
    seal(args.work, args.street)
