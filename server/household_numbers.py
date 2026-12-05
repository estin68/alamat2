"""Number independently counted, ordered homes between neighbouring physical plate reads."""
from collections import Counter, defaultdict
import re


def bracket_numbers(first, last, count):
    """Return the interior literals, or None when the endpoints cannot bracket this many homes."""
    if not all(isinstance(n, str) and re.fullmatch(r"[1-9][0-9]{0,7}", n) for n in (first, last)):
        return None
    difference = int(last) - int(first)
    if abs(difference) != 2 * (count + 1):
        return None
    step = 2 if difference > 0 else -2
    return [str(int(first) + step * i) for i in range(1, count + 1)]


def number_rows(slots):
    """Input includes unknown spans in physical order. Only direct, located reads are anchors."""
    grouped = defaultdict(list)
    pictured = {}
    pictured_at = defaultdict(set)
    for slot in slots:
        street = slot.get("street")
        grouped[(street, slot["rowId"], slot["branch"], slot["side"], slot["section"])].append(slot)
        numbers = {p["number"] for p in slot.get("plateLeads", [])} | set(slot.get("reviewedNumbers", []))
        pictured[slot["slotId"]] = numbers
        for number in numbers:
            pictured_at[street, number].add(slot["slotId"])
    claimed = Counter((s.get("street"), s["number"]) for s in slots if s["status"] == "verified")
    proposals = []
    for row in grouped.values():
        row.sort(key=lambda s: (s["station"], s["slotId"]))
        left = None
        for i, slot in enumerate(row):
            if slot.get("breakBefore"):
                left = None
            if slot["status"] == "verified" and claimed[slot.get("street"), slot["number"]] > 1:
                slot.update(status="conflict", reason="duplicate_number")
            if slot["status"] in ("gap", "conflict") or not slot.get("countBasis"):
                left = None
                continue
            if slot["status"] != "verified":
                continue
            if left is not None:
                a = row[left]
                interior = row[left + 1:i]
                numbers = bracket_numbers(a["number"], slot["number"], len(interior))
                endpoints = [{k: s[k] for k in ("slotId", "number", "photos")} for s in (a, slot)]
                if numbers is None:
                    for item in interior:
                        item.update(reason="sequence_mismatch", anchors=endpoints)
                elif interior:
                    proposals.append((interior, numbers, endpoints))
            left = i
    predicted = Counter((interior[0].get("street"), n) for interior, numbers, _ in proposals for n in numbers)
    for interior, numbers, endpoints in proposals:
        street = interior[0].get("street")
        collision = any(claimed[street, n] or predicted[street, n] > 1 for n in numbers)
        disputed = {s["slotId"] for s, n in zip(interior, numbers, strict=True)
                    if pictured[s["slotId"]] - {n} or pictured_at[street, n] - {s["slotId"]}}
        for item, n in zip(interior, numbers, strict=True):
            if collision:
                item.update(status="conflict", reason="duplicate_number", anchors=endpoints)
            elif disputed:
                item.update(status="conflict" if item["slotId"] in disputed else "pending",
                            reason="competing_evidence", anchors=endpoints)
            else:
                item.update(status="inferred", number=n, anchors=endpoints, between=len(interior),
                            reason="bracketed")
    return slots


def suggest_brackets(slots):
    """Show a conditional calculation while an endpoint photo still needs a household match."""
    groups = defaultdict(list)
    locations = defaultdict(set)
    for s in slots:
        s.pop("suggestion", None)
        groups[s.get("street"), s["rowId"], s["branch"], s["side"], s["section"]].append(s)
        for number in {s.get("number"), *s.get("reviewedNumbers", []), *(lead["number"] for lead in s.get("plateLeads", []))} - {None}:
            locations[s.get("street"), number].add(s["slotId"])
    proposals = []
    for row in groups.values():
        previous = None
        row.sort(key=lambda s: s["station"])
        for i, s in enumerate(row):
            if s.get("breakBefore"):
                previous = None
            if s["status"] not in ("pending", "verified") or not s.get("countBasis"):
                previous = None
                continue
            leads = s.get("plateLeads", [])
            numbers = {p["number"] for p in leads}
            if s["status"] == "verified":
                numbers.add(s["number"])
            if not numbers:
                continue
            if len(numbers) != 1 or set(s.get("reviewedNumbers", [])) - numbers:
                previous = None
                continue
            number, = numbers
            if len(locations[s.get("street"), number]) != 1:
                previous = None
                continue
            verified = s["status"] == "verified"
            photos = s["photos"] if verified else [lead["photo"] for lead in leads]
            endpoint = {"slotId": s["slotId"], "number": number, "verified": verified, "photos": photos}
            if previous and not (previous[1]["verified"] and verified):
                start, left = previous
                interior = row[start + 1:i]
                values = bracket_numbers(left["number"], number, len(interior))
                distinct_views = any(a.get("pano") and b.get("pano") and a["pano"] != b["pano"]
                                     for a in left["photos"] for b in photos)
                if values and distinct_views and all(
                        not (locations[s.get("street"), n] - {item["slotId"]} or set(item.get("reviewedNumbers", [])) - {n})
                        for item, n in zip(interior, values, strict=True)):
                    proposals.append((interior, values, [left, endpoint]))
            previous = i, endpoint
    proposed = Counter(n for _, values, _ in proposals for n in values)
    for interior, values, anchors in proposals:
        if all(proposed[n] == 1 for n in values):
            for s, n in zip(interior, values, strict=True):
                s["suggestion"] = {"number": n, "anchors": anchors, "between": len(interior)}
