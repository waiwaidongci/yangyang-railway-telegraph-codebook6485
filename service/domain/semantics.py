"""Decode telegram addresses across office transfers and codebook epochs."""
from collections import defaultdict
from datetime import date
import re
import unicodedata

INVARIANT = 'one_station_per_office_code_day'
CODE = re.compile(r'[a-z0-9]{2,8}\Z')
DIRECTIONS = ('dispatch', 'receive', 'relay')


def normalize(value):
    from .intake import text
    name = unicodedata.normalize('NFKC', text(value, 'code', 24)).casefold()
    output = ''.join(char for char in name if char not in '- .')
    if not CODE.fullmatch(output):
        raise ValueError('code must normalize to 2–8 ASCII glyphs')
    return output


def rail_scope(data):
    from .intake import identifier
    return identifier(data.get('scope'), 'rail division')


def scope(data):
    return data['scope']


def clean(data):
    from .intake import calendar, identifier, text
    start = calendar(data.get('effective'), 'effective')
    end = calendar(data.get('expires'), 'expires')
    if end <= start:
        raise ValueError('codebook window is empty or reversed')
    directions = data.get('directions', ['dispatch', 'receive'])
    if not isinstance(directions, list) or not directions or any(item not in DIRECTIONS for item in directions):
        raise ValueError('directions must describe dispatch, receive or relay')
    return {'scope': rail_scope(data), 'office': identifier(data.get('office'), 'office'),
            'code': normalize(data.get('code')), 'station': identifier(data.get('station'), 'station'),
            'effective': start.isoformat(), 'expires': end.isoformat(), 'directions': sorted(set(directions)),
            'bulletin': text(data.get('bulletin'), 'bulletin')}


def query(data):
    from .intake import calendar, identifier
    direction = data.get('direction', 'dispatch')
    if direction not in DIRECTIONS:
        raise ValueError('unknown direction')
    office = data.get('office')
    return {'scope': rail_scope(data), 'day': calendar(data.get('day'), 'day').isoformat(),
            'code': normalize(data.get('code')), 'direction': direction,
            'office': identifier(office, 'office') if office is not None else None}


def search(rows, criteria):
    split = []
    hits = []
    offices = set()
    for row in rows:
        if row['code'] != criteria['code'] or criteria['direction'] not in row['directions']:
            continue
        if criteria['office'] and row['office'] != criteria['office']:
            continue
        if row['effective'] <= criteria['day'] < row['expires']:
            hits.append(row)
            offices.add(row['office'])
        else:
            split.append({'id': row['id'], 'effective': row['effective'], 'expires': row['expires']})
    targets = {row['station'] for row in hits}
    hits.sort(key=lambda row: (row['office'], row['effective'], row['id']))
    if not hits:
        outcome = 'outside_code_epoch' if split else 'unknown_code'
    elif len(targets) == 1:
        outcome = 'origin_located'
    else:
        outcome = 'conflicting_office_assignments' if criteria['office'] else 'office_context_needed'
    return {'outcome': outcome, 'matches': hits, 'code': criteria['code'], 'day': criteria['day'], 'other_epochs': split, 'observed_offices': sorted(offices)}


def slices(rows):
    events = defaultdict(list)
    for row in rows:
        events[row['effective']].append((1, row))
        events[row['expires']].append((-1, row))
    days = sorted(events)
    active = {}
    for start, end in zip(days, days[1:]):
        for effect, node in sorted(events[start], key=lambda item: item[0]):
            if effect < 0:
                active.pop(node['id'], None)
            else:
                active[node['id']] = node
        yield start, end, sorted(active.values(), key=lambda row: row['id'])


def diagnose(rows):
    lanes = defaultdict(list)
    for row in rows:
        for direction in row['directions']:
            lanes[(row['office'], row['code'], direction)].append(row)
    checked, issues = 0, []
    for (office, code, direction), records in sorted(lanes.items()):
        for start, end, active in slices(records):
            checked += (date.fromisoformat(end) - date.fromisoformat(start)).days
            targets = sorted({node['station'] for node in active})
            if len(targets) > 1:
                issues.append({'location': f'{office}/{code}/{direction}/{start}', 'from': start, 'until': end,
                               'stations': targets, 'record_ids': [node['id'] for node in active],
                               'suspected_cause': 'overlapping_office_transfer_effective_dates'})
    return checked, issues


def office_coverage(db, data):
    from .intake import identifier
    from .projection import generation, view
    division = rail_scope(data)
    office = identifier(data.get('office'), 'office')
    code = normalize(data.get('code'))
    number = generation(db, data.get('generation'))
    rows = [row for row in view(db, number, division) if row['office'] == office and row['code'] == code]
    coverage = []
    for beginning, ending, items in slices(rows):
        states = sorted({value['station'] for value in items})
        coverage.append({'beginning': beginning, 'ending': ending, 'stations': states,
                         'covered_days': (date.fromisoformat(ending) - date.fromisoformat(beginning)).days,
                         'sources': sorted({value['bulletin'] for value in items})})
    return {'generation': number, 'scope': division, 'office': office, 'code': code, 'coverage': coverage}


def find_retired_offices(db, data):
    from .intake import calendar
    from .projection import generation, view
    scope_name = rail_scope(data)
    cutoff = calendar(data.get('day'), 'day').isoformat()
    number = generation(db, data.get('generation'))
    office_expiry = {}
    for row in view(db, number, scope_name):
        office = row['office']
        office_expiry[office] = max(row['expires'], office_expiry.get(office, ''))
    retired = [{'office': office, 'last_valid_until': day} for office, day in sorted(office_expiry.items()) if day <= cutoff]
    return {'scope': scope_name, 'generation': number, 'retired': retired}
