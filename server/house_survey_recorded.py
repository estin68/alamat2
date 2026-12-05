"""Read the current, mappable address records across Google survey revisions."""

import json
from collections import defaultdict
from contextlib import closing

from shapely import STRtree, get_parts, set_precision, union_all
from shapely.geometry import GeometryCollection, LineString, mapping, shape

from house_survey_geometry import MIN_HOUSE_AREA, SurveyGeometry, coordinate, position
from house_survey_google import compare_literal
from house_survey_preview import saved_outlines
from house_survey_registry import METHOD
from house_survey_store import effective_result
from map_address_registry import list_map_addresses


# A completed revision replaces its family's old layout, including split or merged
# gates. Newer runs contribute as they save readings. Independent selections may
# include the same house ID. A failed camera read can reuse a prior confirmation
# from the settled run's lineage for a surviving frame, up to an explicit withdrawal.
FAMILIES = """
WITH RECURSIVE family(id, root) AS (
    SELECT id, id FROM survey_runs WHERE parent IS NULL AND source='google' AND (:before IS NULL OR created < :before)
    UNION ALL
    SELECT r.id, f.root FROM survey_runs r JOIN family f ON r.parent=f.id WHERE r.source='google' AND (:before IS NULL OR r.created < :before)
)
"""

CURRENT_HOUSES = FAMILIES + """, completed AS (
    SELECT f.root, r.id, r.created AS cutoff,
           ROW_NUMBER() OVER (PARTITION BY f.root ORDER BY r.created DESC, r.id DESC) AS latest
    FROM family f JOIN survey_runs r ON r.id=f.id WHERE r.state='completed'
), settled_history(run, frontier) AS (
    SELECT id, id FROM completed WHERE latest=1
    UNION ALL
    SELECT r.parent, history.frontier
    FROM settled_history history JOIN survey_runs r ON r.id=history.run WHERE r.parent IS NOT NULL
), candidates AS (
    SELECT h.run, h.id, h.seq, f.root, r.created AS observed,
           ROW_NUMBER() OVER (PARTITION BY h.id ORDER BY r.created DESC, r.id DESC) AS priority
    FROM family f JOIN survey_runs r ON r.id=f.id JOIN survey_houses h ON h.run=r.id
    LEFT JOIN completed c ON c.root=f.root AND c.latest=1
    WHERE r.state NOT IN ('cancelled','outlined') AND (c.cutoff IS NULL OR r.created>=c.cutoff OR (
        EXISTS (SELECT 1 FROM survey_houses kept WHERE kept.run=c.id AND kept.id=h.id)
        AND EXISTS (SELECT 1 FROM settled_history history WHERE history.frontier=c.id AND history.run=r.id)))
      AND (h.result IS NOT NULL OR h.read_done=1 OR EXISTS (
          SELECT 1 FROM survey_reviews v WHERE v.run=h.run AND v.house=h.id AND json_extract(v.record,'$.action')<>'located'))
)
SELECT h.run, h.id, h.seq, c.root, c.observed, h.target, h.result, h.entrance, h.read_done,
       (SELECT json_group_array(json_set(record, '$.at', created)) FROM (
           SELECT v.record, v.created FROM survey_reviews v WHERE v.run=h.run AND v.house=h.id ORDER BY v.id
       )) AS reviews
FROM candidates c JOIN survey_houses h ON h.run=c.run AND h.id=c.id
ORDER BY c.priority, c.root, h.seq, h.id
"""

LAYOUTS = FAMILIES + """
SELECT r.id, r.area, f.root FROM family f JOIN survey_runs r ON r.id=f.id
WHERE r.state<>'cancelled' AND (r.state IN ('completed','outlined') OR EXISTS (
    SELECT 1 FROM survey_houses h WHERE h.run=r.id))
ORDER BY r.created DESC, r.id DESC
"""


def current_layouts(db, before=None):
    families, selections = set(), set()
    for run in db.execute(LAYOUTS, {'before': before}):
        if run['root'] in families:
            continue
        families.add(run['root'])
        # An independent redraw can start at another vertex of the same selection.
        selection = set_precision(shape(json.loads(run['area'])), 1e-8).normalize().wkb
        if selection in selections:
            continue
        selections.add(selection)
        layout = []
        for row in db.execute('SELECT id, seq, target FROM survey_houses WHERE run=? ORDER BY seq', (run['id'],)):
            target = json.loads(row['target'])
            geometry = target.get('mapGeometry', target.get('geometry'))
            if not geometry:
                continue
            boundary = target.get('gateBoundary') or {}
            layout.append({'id': 'survey:' + row['id'], 'kind': 'outline', 'plate': None,
                           'runId': run['id'], 'houseId': row['id'], 'order': row['seq'], 'street': target.get('street'),
                           'geometry': geometry, 'anchor': target.get('anchor') or coordinate(shape(geometry).representative_point()),
                           'gatePoint': boundary.get('point') if boundary.get('views') else None,
                           'uncertainEdges': boundary.get('uncertainEdges', [])})
        yield layout


def archive_layout(store, path):
    archive = saved_outlines(None, None, str(path.resolve()), review_lookup=store.replay_reviews)
    return [{'id': 'archive:' + home['id'], 'kind': 'confirmed' if home.get('confirmedPlate') else 'outline',
             'plate': home.get('confirmedPlate'), 'anchor': home['anchor'], 'geometry': home['geometry'],
             'street': home['street'], 'frontageReview': home.get('frontageReview', False)} for home in archive['houses']]


def survey_record(row):
    result = json.loads(row['result'] or '{}')
    reviews = json.loads(row['reviews'])
    effective = effective_result({'result': result, 'entrance': json.loads(row['entrance'] or '{}'),
                                  'readDone': bool(row['read_done']), 'reviews': reviews})
    if effective['reason'] == 'confirmed' and effective['plate']:
        kind, plate = 'confirmed', effective['plate']
    elif effective.get('visiblePrefix'):
        kind, plate = 'partial', effective['visiblePrefix']
    else:
        last_decision = next((v['action'] for v in reversed(reviews) if v['action'] != 'located'), None)
        plate = (result.get('prediction') or {}).get('plate')
        if not plate or last_decision == 'rejected':
            return None
        kind = 'predicted'
    target = json.loads(row['target'])
    geometry = target.get('mapGeometry', target.get('geometry'))
    anchor = target.get('anchor') or effective['primary']
    if not anchor and geometry:
        anchor = coordinate(shape(geometry).representative_point())
    if not anchor:
        return None
    boundary = target.get('gateBoundary') or {}
    return {'id': 'survey:' + row['id'], 'houseId': row['id'], 'runId': row['run'], 'order': row['seq'],
            'kind': kind, 'plate': str(plate), 'anchor': anchor, 'geometry': geometry, 'street': target.get('street'),
            'gatePoint': boundary.get('point'), 'uncertainEdges': boundary.get('uncertainEdges', []),
            'observedAt': row['observed']}


def current_numbers(db, before):
    latest, chosen, finished = {}, {}, set()
    for row in db.execute(CURRENT_HOUSES, {'before': before}):
        key = row['id']
        if key in finished:
            continue
        record = survey_record(row)
        if key not in latest:
            latest[key] = row
            chosen[key] = record
        if record and record['kind'] == 'confirmed':
            # An edited polygon may reuse an ID after moving to a different gate.
            previous = record['geometry']
            present = json.loads(latest[key]['target']).get('geometry')
            same = row['run'] == latest[key]['run']
            if not same and previous and present:
                first, second = shape(previous), shape(present)
                same = first.intersection(second).area > max(first.area, second.area) * .6
            if same:
                chosen[key] = record
                finished.add(key)
        if any(review['action'] in ('unreadable', 'rejected') for review in json.loads(row['reviews'])):
            finished.add(key)
    return [chosen[key] for key in sorted(latest, key=lambda key: (latest[key]['root'], latest[key]['seq'], key)) if chosen[key]]


DOOR_EVIDENCE_ORDER = {'confirmed': 3, 'registered': 3, 'partial': 2, 'predicted': 1}


def same_street(a, b):
    return not a.get('street') or not b.get('street') or a['street'].casefold() == b['street'].casefold()


def same_gate(geo, first, second):
    a, left = first
    b, right = second
    if left is None or right is None or not same_street(a, b):
        return False
    if a.get('runId') and a['runId'] == b.get('runId') and a['id'] != b['id']:
        return False
    overlap = left.intersection(right).area
    if a.get('gatePoint') and b.get('gatePoint'):
        return overlap > .65 * min(left.area, right.area) and (
            geo.local_point(a['gatePoint']).distance(geo.local_point(b['gatePoint'])) <= 4)
    return (overlap > .6 * max(left.area, right.area)
            and left.covers(geo.local_point(b['anchor'])) and right.covers(geo.local_point(a['anchor'])))


def outdated_archive_label(geo, entry, observed):
    item, polygon = entry
    if not item['id'].startswith('archive:') or polygon is None or not item.get('street'):
        return False
    # A former replay can have a different gate order for the same terrace.
    # Preserve its review, but defer its map label if the overlapping new plan
    # assigns a different number here and photographs this number next door.
    if not any(same_gate(geo, entry, current) and compare_literal(current[0]['plate']) != compare_literal(item['plate'])
               for current in observed):
        return False
    return any(record['kind'] in ('confirmed', 'registered') and record.get('street') and same_street(item, record)
               and compare_literal(item['plate']) == compare_literal(record['plate'])
               and frame is not None and polygon.distance(frame) <= 2 and polygon.centroid.distance(frame.centroid) <= 12
               and not same_gate(geo, entry, (record, frame)) for record, frame in observed)


def numbered_groups(geo, readings):
    # Keep the most recent evidence at the strongest reading status. An independent
    # drawing can have a new ID for the same documented entrance.
    groups = []
    ordered = sorted(readings, key=lambda entry: (
        DOOR_EVIDENCE_ORDER[entry[0]['kind']], entry[0].get('observedAt', 0)), reverse=True)
    observed = [entry for entry in ordered if entry[0].get('runId') or entry[0].get('addressId')]
    for entry in ordered:
        if outdated_archive_label(geo, entry, observed):
            continue
        item, _ = entry
        matches = []
        for group in groups:
            owner, _ = group[0]
            if DOOR_EVIDENCE_ORDER[owner['kind']] == DOOR_EVIDENCE_ORDER[item['kind']] == 3 and (
                    compare_literal(owner['plate']) != compare_literal(item['plate'])):
                continue
            if all(same_gate(geo, existing, entry) for existing in group):
                matches.append(group)
        if len(matches) == 1:
            matches[0].append(entry)
        else:
            groups.append([entry])
    return groups


def legacy_matches(geo, home, legacy):
    # Older wall surveys have roof-centred pins. A current photographed gate
    # must touch the older frame, and most of the existing frame must agree.
    item, partial = home
    saved, full = legacy
    return (item.get('gatePoint') and not saved.get('frontageReview') and same_street(item, saved)
            and full.covers(geo.local_point(item['anchor'])) and full.distance(geo.local_point(item['gatePoint'])) <= 1.25
            and partial.intersection(full).area > .7 * partial.area)


def preferred_frame(geo, group, nearby):
    owner, footprint = group[0]
    if footprint is None:
        return group[0]
    candidates = [entry for entry in group if entry[1] is not None]
    candidates.extend(other for other in nearby if same_gate(geo, group[0], other))
    competing = []
    gate = owner.get('gatePoint')
    if gate and owner.get('uncertainEdges'):
        entrance = geo.local_point(gate)
        competing = [entry for entry in nearby if entry[0]['id'].startswith('archive:')
                     and same_street(owner, entry[0]) and not entry[0].get('frontageReview')
                     and 1.15 * footprint.area < entry[1].area < 3.25 * footprint.area
                     and entry[1].distance(entrance) <= 1.25
                     and entry[1].intersection(footprint).area > .25 * footprint.area]
        older = [entry for entry in competing if legacy_matches(geo, group[0], entry)
                 and not any(other.get('runId') == owner.get('runId') and other['id'] != owner['id']
                             and legacy_matches(geo, (other, other_polygon), entry)
                             for other, other_polygon in nearby if other.get('runId'))]
        if len(older) == 1 and older[0][1].area > 1.25 * footprint.area:
            candidates.append(older[0])
    best = max(candidates, key=lambda entry: (
        not (entry[0].get('uncertainEdges') or entry[0].get('frontageReview')), entry[1].area))
    if len(competing) > 1 and best[0].get('uncertainEdges'):
        return None
    return best


def visible_frame(geo, item, polygon, occupied):
    if not occupied:
        return item, polygon
    covered = union_all(occupied)
    if polygon.intersection(covered).area < .05:
        return item, polygon
    anchor = geo.local_point(item['anchor'])
    if not polygon.buffer(.02).covers(anchor):
        # A registered arrival pin may lie immediately outside the house.
        anchor = polygon.representative_point()
    parts = [p for p in get_parts(polygon.difference(covered)) if p.geom_type == 'Polygon' and p.buffer(.02).covers(anchor)
             and p.area > max(MIN_HOUSE_AREA, polygon.area * .55)]
    if not parts:
        return None, None
    kept = max(parts, key=lambda p: p.area)
    # Edges introduced by joining independent surveys need their own visual cue.
    earlier_edges = [geo.local(LineString(edge)) for edge in (item.get('uncertainEdges') or ()) if len(edge) >= 2]
    uncertain = union_all([covered.boundary, *earlier_edges]).buffer(.02)
    edges = [list(geo.geographic(edge).coords) for edge in get_parts(kept.boundary.intersection(uncertain))
             if edge.geom_type == 'LineString']
    return {**item, 'geometry': mapping(geo.geographic(kept)), 'uncertainEdges': edges}, kept


def map_polygon(item):
    if not item.get('geometry'):
        return None
    polygon = shape(item['geometry'])
    return polygon if polygon.geom_type in ('Polygon', 'MultiPolygon') and polygon.is_valid and not polygon.is_empty else None


def recorded_map(records, layouts):
    pieces = [(item, geom) for layout in layouts for item in layout if (geom := map_polygon(item)) is not None]
    reading_shapes = [(item, map_polygon(item)) for item in records]
    total = [geom for _, geom in pieces + reading_shapes if geom is not None]
    if not total:
        return {'records': [{**item, 'geometry': None} for item in records], 'outlines': []}
    geo = SurveyGeometry(GeometryCollection(total))
    # Snap in local metres before clipping. Inverse projection of near-coincident
    # edges can otherwise turn a very thin new sliver into a self-intersection.
    parcels = [(item, set_precision(geo.local(geom), .01)) for item, geom in pieces]
    readings = [(item, set_precision(geo.local(geom), .01) if geom is not None else None) for item, geom in reading_shapes]
    catalog = STRtree([footprint for _, footprint in parcels])
    displayed, occupied, used = {}, [], set()
    for group in numbered_groups(geo, readings):
        item, footprint = group[0]
        used.update(reading['id'] for reading, _ in group)
        # The directory keeps one pin per matched gate, while its photo gallery
        # can still open the evidence of each survey linked to that gate.
        sources = [{key: reading[key] for key in ('runId', 'houseId', 'order')}
                   for reading, _ in group if reading.get('runId')]
        if len(sources) > 1:
            item = {**item, 'evidenceHouses': sources}
        if footprint is None:
            displayed[item['id']] = {**item, 'geometry': None}
            continue
        nearby = [parcels[i] for i in catalog.query(footprint, predicate='intersects')]
        for entry in group[1:]:
            if entry[0].get('addressId') and compare_literal(entry[0]['plate']) == compare_literal(item['plate']):
                item = {**item, 'addressId': item.get('addressId') or entry[0]['addressId']}
        chosen = preferred_frame(geo, group, nearby)
        if chosen is None:
            displayed[item['id']] = {**item, 'geometry': None, 'frontageReview': True, 'anchor': item['gatePoint']}
            continue
        source, outline = chosen
        used.add(source['id'])
        # Keep the reading's ID, source survey and photos even when another saved
        # record supplies the shape. The label follows the chosen geometry.
        item = {**item, 'geometry': source['geometry'], 'anchor': source['anchor'],
                'street': item.get('street') or source.get('street'), 'uncertainEdges': source.get('uncertainEdges', []),
                'frontageReview': source.get('frontageReview', False)}
        frame, polygon = visible_frame(geo, item, outline, [p for p in occupied if p.intersects(outline)])
        if polygon is not None:
            occupied.append(polygon)
        else:
            # An incompatible footprint leaves the saved number and entrance available.
            item = {**item, 'geometry': None, 'frontageReview': True, 'anchor': item.get('gatePoint') or item['anchor']}
        displayed[item['id']] = frame or item

    outlines = []
    for item, geom in parcels:
        if item['id'] in used or item.get('plate'):
            continue
        used.add(item['id'])
        frame, polygon = visible_frame(geo, item, geom, [p for p in occupied if p.intersects(geom)])
        if frame is not None:
            occupied.append(polygon)
            outlines.append(frame)

    return {'records': [displayed[i['id']] for i in records if i['id'] in displayed], 'outlines': outlines}


def recorded_addresses(store, registry_path, *, for_survey=None, confirmations_only=False):
    with closing(store.connect()) as db:
        db.execute('BEGIN')
        reference = store.run_row(db, for_survey) if for_survey else None
        before = reference['created'] if reference else None
        records = current_numbers(db, None)
        layouts = [] if confirmations_only and not reference else list(current_layouts(db, before))

    reference_layouts = []
    selection = shape(json.loads(reference['area'])) if reference else None
    if reference:
        for layout in layouts:
            homes = [item for item in layout if selection.covers(position(item['anchor']))]
            if homes and all(item['gatePoint'] for item in homes):
                reference_layouts.append(homes)

    by_house = {record['houseId']: record for record in records}
    by_number = defaultdict(list)
    for record in records:
        if record['kind'] != 'partial' and record['geometry']:
            by_number[compare_literal(record['plate'])].append(record)
    for address in list_map_addresses({}, registry_path, area=selection)['records']:
        number = address['houseNumber']
        proof = address.get('surveyProof') or {}
        linked = by_house.get(proof.get('houseId')) if proof.get('method') == METHOD else None
        if not linked:
            # A number repeats on other streets. A unique containing footprint and
            # matching literal can link an older registration without a survey ID.
            gate = position(address['entrance'])
            streets = {s.casefold() for s in (address['street'], address.get('surveyStreet')) if s}
            matches = [item for item in by_number[compare_literal(number)]
                       if (not item['street'] or item['street'].casefold() in streets)
                       and shape(item['geometry']).covers(gate)]
            if len(matches) == 1:
                linked = matches[0]
        if linked and compare_literal(linked['plate']) == compare_literal(number) and not linked.get('addressId'):
            linked.update(addressId=address['id'], street=address['street'])
            if linked['kind'] != 'confirmed':
                linked.update(kind='registered', plate=number)
        else:
            records.append({'id': 'address:' + address['id'], 'addressId': address['id'], 'kind': 'registered',
                            'plate': number, 'street': address['street'], 'geometry': address.get('footprint'),
                            'anchor': address['entrance']})
    if reference or confirmations_only:
        # The drawing preview already supplies legacy outlines. Here only numbered
        # evidence and earlier witnessed layouts are needed for the active selection.
        confirmed = [item for item in records if item['kind'] in ('registered', 'confirmed')
                     and (not reference or selection.covers(position(item['anchor'])))]
        return {'records': confirmed, 'outlines': [], 'referenceLayouts': reference_layouts}

    archive = archive_layout(store, registry_path)
    records.extend(item for item in archive if item['plate'])
    return recorded_map(records, [*layouts, archive])
