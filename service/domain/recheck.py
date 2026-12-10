"""Recheck batches of lookup slips while keeping every individual reroute ambiguous.

A slip is a numbered lookup sheet (查号单). Its bureau (局别) and calendar era
(年代) are public; whether the sheet carries a late station-change note
(改站) is sensitive. Late notes can land on a page the earlier recheck did
not copy, so every recheck counts the *current* reroute state rather than a
stale zero.

Two desks ask the service concurrently:

* station staff (站务) group slips by bureau,
* archive staff (馆员) group slips by era.

A receipt (回条) answers each group with an integer range guaranteed to
contain the true reroute count. Exact answers would expose a single slip in
a group of one, and several ranges together can pin a slip down by
constraint propagation. For every group the service therefore publishes the
tightest range that keeps every slip in the connected history free to be
either rerouted or not across all receipts ever issued.

All ranges derive from the full set of published constraints, so combining
receipts never discloses more than each receipt already does: no slip is
ever determined to have changed station, nor not to have changed it.
"""
from collections import defaultdict
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import intake

BATCH_MIN, BATCH_MAX = 1, 5
# A connected component spans the current batch (at most five slips) plus the
# historical receipts those slips already appeared in. The cap keeps the
# exhaustive feasible-labeling enumeration bounded while covering realistic
# repeated rechecks.
COMPONENT_CAP = 40


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS lookup_slip(
        slip_id TEXT PRIMARY KEY, bureau TEXT NOT NULL, era TEXT NOT NULL,
        rerouted INTEGER NOT NULL DEFAULT 0,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS recheck_receipt(
        receipt_id TEXT PRIMARY KEY, digest TEXT NOT NULL, slips TEXT NOT NULL,
        true_reroutes INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS recheck_group(
        receipt_id TEXT NOT NULL REFERENCES recheck_receipt(receipt_id),
        group_key TEXT NOT NULL, kind TEXT NOT NULL,
        low INTEGER NOT NULL, high INTEGER NOT NULL, size INTEGER NOT NULL,
        members TEXT NOT NULL,
        PRIMARY KEY(receipt_id,group_key)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS recheck_membership(
        slip_id TEXT NOT NULL, receipt_id TEXT NOT NULL,
        PRIMARY KEY(slip_id,receipt_id)
    ) WITHOUT ROWID''')
    db.execute(
        'CREATE INDEX IF NOT EXISTS recheck_membership_receipt '
        'ON recheck_membership(receipt_id)')


# ---------------------------------------------------------------------------
# Constraint solver: groups are sum (cardinality) constraints over binary
# slip variables. Generalized arc consistency gives strong propagation:
# given the currently fixed labels in a group, the remaining free labels are
# forced to 0 or 1 whenever the published range leaves no other choice.
# ---------------------------------------------------------------------------

def _propagate(domains, prepared):
    """Apply cardinality-constraint propagation until a fixed point.

    Each prepared constraint is ``(indices, low, high)`` over binary domains
    held as bit masks: bit 0 allows label 1, bit 1 allows label 0, so a domain
    of 3 means "both labels", 1 means "only 1", 2 means "only 0". Returns
    False when a domain empties or a published range can no longer be met.
    """
    changed = True
    while changed:
        changed = False
        for indices, low, high in prepared:
            fixed_ones = free = 0
            for index in indices:
                domain = domains[index]
                if domain == 1:          # only label 1 allowed
                    fixed_ones += 1
                elif domain == 2:        # only label 0 allowed
                    pass
                else:                    # both labels still allowed
                    free += 1
            if fixed_ones > high or fixed_ones + free < low:
                return False
            # All free variables must become 1 to reach the lower bound.
            force_one = fixed_ones + free == low and low > fixed_ones
            # No free variable can become 1 without exceeding the upper bound.
            force_zero = fixed_ones == high and free > 0
            if not (force_one or force_zero):
                continue
            narrowed = 1 if force_one else 2
            for index in indices:
                if domains[index] != 3:
                    continue
                if domains[index] & narrowed == 0:
                    return False
                if domains[index] != narrowed:
                    domains[index] = narrowed
                    changed = True
    return True


def _has_solution(domains, prepared):
    """DFS with propagation; True when at least one full labeling exists."""
    if not _propagate(domains, prepared):
        return False
    index = next((i for i, domain in enumerate(domains) if domain == 3), None)
    if index is None:
        return True
    for label in (1, 2):
        trial = domains.copy()
        trial[index] = label
        if _has_solution(trial, prepared):
            return True
    return False


def stays_ambiguous(variables, constraints, protected=None):
    """True when each protected variable still takes both labels.

    A slip outside ``protected`` (absent from every constraint) is free and
    cannot leak, so its labels are not required. For every protected slip the
    solver proves a feasible labeling with label 0 and another with label 1.
    """
    count = len(variables)
    if protected is None:
        protected = set(range(count))
    else:
        protected = set(protected)
    if not protected:
        return False
    prepared = [(sorted(indices), low, high) for indices, low, high in constraints if indices]
    base = [3] * count  # every variable starts with both labels available
    if not _propagate(base, prepared):
        return False
    for index in protected:
        for label in (1, 2):  # 1 = fixed to label 1, 2 = fixed to label 0
            trial = base.copy()
            trial[index] = label
            if not _has_solution(trial, prepared):
                return False
    return True


def _component(db, seed_slips):
    """Find every receipt and slip connected to the seed batch."""
    connected = set(seed_slips)
    seen_receipts = set()
    frontier = list(seed_slips)
    while frontier:
        slip_id = frontier.pop()
        rows = db.execute('SELECT receipt_id FROM recheck_membership WHERE slip_id=?',
                          (slip_id,)).fetchall()
        for row in rows:
            receipt_id = row['receipt_id']
            if receipt_id in seen_receipts:
                continue
            seen_receipts.add(receipt_id)
            stored = db.execute(
                'SELECT slips FROM recheck_receipt WHERE receipt_id=?',
                (receipt_id,)).fetchone()['slips']
            members = json.loads(stored)
            for member in members:
                if member not in connected:
                    if len(connected) >= COMPONENT_CAP:
                        raise ServiceError(
                            422, 'recheck_history_too_deep',
                            'Connected recheck history is too deep to recheck safely')
                    connected.add(member)
                    frontier.append(member)
    return connected, seen_receipts


def derive_ranges(db, slip_ids, candidates, truth):
    """Return the tightest safe ``(low, high)`` for each candidate group.

    Safety: with all published receipts plus the new ranges, every slip in
    the connected history remains feasible with label 0 and label 1.
    Tightness: no bound can be moved toward the true count without dropping
    a feasible world or fixing a slip's label.
    """
    connected, historical_receipts = _component(db, slip_ids)
    variables = sorted(connected)
    positions = {slip_id: index for index, slip_id in enumerate(variables)}
    count = len(variables)

    historical = []
    history_protected = set()
    if historical_receipts:
        placeholders = ','.join('?' for _ in historical_receipts)
        rows = db.execute(
            f'SELECT g.members,g.low,g.high FROM recheck_group AS g '
            f'WHERE g.receipt_id IN ({placeholders})',
            tuple(sorted(historical_receipts))).fetchall()
        for row in rows:
            indices = [positions[member] for member in json.loads(row['members'])
                       if member in positions]
            historical.append((indices, row['low'], row['high']))
            history_protected.update(indices)

    # The published history must already keep every slip it touched ambiguous.
    if historical_receipts and not stays_ambiguous(
            variables, historical, protected=history_protected):
        raise RuntimeError('Previously published receipts already fixed a slip label')

    candidate_indices = {
        key: [positions[member] for member in members]
        for key, members in candidates.items()
    }
    ordered_keys = sorted(candidates)
    sizes = {key: len(candidates[key]) for key in ordered_keys}
    # Once the new groups join the system, every connected slip participates in
    # at least one new constraint, so the whole component must stay ambiguous.
    protected = set(range(count))

    def safe(bounds):
        trial = historical + [
            (candidate_indices[key], bounds[key][0], bounds[key][1]) for key in ordered_keys
        ]
        return stays_ambiguous(variables, trial, protected=protected)

    # Candidate intervals for each group, every one containing the true count.
    # Phase 1 starts at the exact counts and widens one bound at a time until
    # the joint system is safe. Each widening keeps the true count inside, and
    # [0, group size] imposes no constraint, so the process always terminates.
    chosen = {key: (truth[key], truth[key]) for key in ordered_keys}

    def single_widenings(bounds):
        for key in ordered_keys:
            low, high = bounds[key]
            size = sizes[key]
            if high < size:
                yield key, (low, high + 1)
            if low > 0:
                yield key, (low - 1, high)

    if not safe(chosen):
        while not safe(chosen):
            progressed = False
            for key, interval in single_widenings(chosen):
                trial = dict(chosen)
                trial[key] = interval
                if safe(trial):
                    chosen = trial
                    progressed = True
                    break
            if progressed:
                continue
            # No single move restores ambiguity yet; force one widening so the
            # search keeps moving toward the unconstrained [0, size] bounds.
            forced = next(single_widenings(chosen), None)
            if forced is None:
                raise RuntimeError('Failed to construct an ambiguous recheck receipt')
            key, interval = forced
            chosen[key] = interval

    # Phase 2: coordinate tightening. Every accepted move narrows exactly one
    # group while every other group keeps its published interval, and both the
    # truth containment and the ambiguity invariant are re-checked. The fixed
    # point therefore reports no number that could have been removed without
    # widening another group — the precise "do not over-report" rule.
    def tighten():
        for key in ordered_keys:
            low, high = chosen[key]
            true_value = truth[key]
            for next_low, next_high in ((low + 1, high), (low, high - 1)):
                if not (next_low <= true_value <= next_high and next_low <= next_high):
                    continue
                trial = dict(chosen)
                trial[key] = (next_low, next_high)
                if safe(trial):
                    return key, trial
        return None

    while True:
        move = tighten()
        if move is None:
            break
        chosen = move[1]
    if not safe(chosen):
        raise RuntimeError('Tightening violated the ambiguity invariant')
    for key in ordered_keys:
        if not chosen[key][0] <= truth[key] <= chosen[key][1]:
            raise RuntimeError('Tightening excluded the true reroute count')
    return chosen


# ---------------------------------------------------------------------------
# Input validation and durable actions.
# ---------------------------------------------------------------------------

def _group_key(kind, value):
    return f'{kind}:{intake.identifier(value, kind)}'


def _load_batch(db, raw_slips):
    if not isinstance(raw_slips, list) or not BATCH_MIN <= len(raw_slips) <= BATCH_MAX:
        raise ValueError(f'slips must contain {BATCH_MIN}–{BATCH_MAX} unique identifiers')
    ordered = [intake.identifier(value, 'slip') for value in raw_slips]
    if len(set(ordered)) != len(ordered):
        raise ValueError('slips must not repeat within a recheck batch')
    records = {}
    for slip_id in ordered:
        row = db.execute('SELECT slip_id,bureau,era,rerouted FROM lookup_slip WHERE slip_id=?',
                         (slip_id,)).fetchone()
        if row is None:
            raise ServiceError(404, 'slip_missing', f'Lookup slip {slip_id} was not registered')
        records[slip_id] = dict(row)
    return ordered, records


def register_slip(db, data):
    slip_id = intake.identifier(data.get('slip'), 'slip')
    bureau = intake.identifier(data.get('bureau'), 'bureau')
    era = intake.identifier(data.get('era'), 'era')
    rerouted = 1 if data.get('rerouted', False) else 0
    former = db.execute('SELECT bureau,era,rerouted FROM lookup_slip WHERE slip_id=?',
                        (slip_id,)).fetchone()
    if former:
        if tuple(former) != (bureau, era, rerouted):
            raise ServiceError(409, 'slip_conflict',
                               'This slip already carries other public attributes')
        return {'slip': slip_id, 'bureau': bureau, 'era': era,
                'rerouted': bool(former['rerouted']), 'created': False}
    db.execute('INSERT INTO lookup_slip(slip_id,bureau,era,rerouted) VALUES(?,?,?,?)',
               (slip_id, bureau, era, rerouted))
    return {'slip': slip_id, 'bureau': bureau, 'era': era,
            'rerouted': bool(rerouted), 'created': True}


def record_late_reroute(db, data):
    """Admit a station-change note arriving on a previously uncopied page."""
    slip_id = intake.identifier(data.get('slip'), 'slip')
    row = db.execute('SELECT rerouted FROM lookup_slip WHERE slip_id=?', (slip_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'slip_missing',
                           'Register the lookup slip before recording its station change')
    already = bool(row['rerouted'])
    if not already:
        db.execute('UPDATE lookup_slip SET rerouted=1 WHERE slip_id=?', (slip_id,))
    return {'slip': slip_id, 'rerouted': True, 'changed': not already}


def _group_candidates(records, ordered_slips):
    grouped = defaultdict(list)
    for slip_id in ordered_slips:
        record = records[slip_id]
        grouped[_group_key('bureau', record['bureau'])].append(slip_id)
        grouped[_group_key('era', record['era'])].append(slip_id)
    truth = {key: sum(records[member]['rerouted'] for member in members)
             for key, members in grouped.items()}
    return grouped, truth


def recheck(db, data):
    ordered_slips, records = _load_batch(db, data.get('slips'))
    candidates, truth = _group_candidates(records, ordered_slips)
    ranges = derive_ranges(db, ordered_slips, candidates, truth)

    receipt_id = intake.identifier(data.get('receipt'), 'receipt')
    true_total = sum(records[slip_id]['rerouted'] for slip_id in ordered_slips)
    former = db.execute('SELECT slips FROM recheck_receipt WHERE receipt_id=?',
                        (receipt_id,)).fetchone()
    if former:
        if json.loads(former['slips']) != ordered_slips:
            raise ServiceError(409, 'receipt_conflict',
                               'Receipt identifier already certifies another slip batch')
        stored = {row['group_key']: (row['low'], row['high'])
                  for row in db.execute(
                      'SELECT group_key,low,high FROM recheck_group WHERE receipt_id=?',
                      (receipt_id,)).fetchall()}
        if stored != ranges:
            raise ServiceError(409, 'receipt_conflict',
                               'Receipt identifier already certifies other group ranges')
        return read_receipt(db, {'receipt': receipt_id}) | {'created': False}

    digest = payload_hash({'slips': ordered_slips, 'ranges': ranges})
    db.execute('''INSERT INTO recheck_receipt(receipt_id,digest,slips,true_reroutes)
        VALUES(?,?,?,?)''', (receipt_id, digest, encode(ordered_slips), true_total))
    for group_key in sorted(candidates):
        low, high = ranges[group_key]
        kind, value = group_key.split(':', 1)
        members = candidates[group_key]
        db.execute('''INSERT INTO recheck_group(receipt_id,group_key,kind,low,high,size,members)
            VALUES(?,?,?,?,?,?,?)''',
                   (receipt_id, group_key, kind, low, high, len(members), encode(members)))
        for member in members:
            db.execute('INSERT OR IGNORE INTO recheck_membership(slip_id,receipt_id) VALUES(?,?)',
                       (member, receipt_id))
    response = read_receipt(db, {'receipt': receipt_id})
    response['created'] = True
    return response


def _group_payload(rows):
    return [{'group': row['group_key'].split(':', 1)[1], 'kind': row['kind'],
             'size': row['size'], 'low': row['low'], 'high': row['high']}
            for row in rows]


def read_receipt(db, data):
    receipt_id = intake.identifier(data.get('receipt'), 'receipt')
    row = db.execute('SELECT receipt_id,digest,slips FROM recheck_receipt WHERE receipt_id=?',
                     (receipt_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'receipt_missing', 'Recheck receipt was not found')
    all_groups = db.execute('''SELECT group_key,kind,low,high,size FROM recheck_group
        WHERE receipt_id=? ORDER BY group_key''', (receipt_id,)).fetchall()
    payload = _group_payload(all_groups)
    return {
        'receipt': receipt_id,
        'digest': row['digest'],
        'slips': json.loads(row['slips']),
        'bureau_groups': [item for item in payload if item['kind'] == 'bureau'],
        'era_groups': [item for item in payload if item['kind'] == 'era'],
        'groups': payload,
    }


def slip_status(db, data):
    """Public slip attributes only; the reroute flag is never disclosed."""
    slip_id = intake.identifier(data.get('slip'), 'slip')
    row = db.execute('SELECT slip_id,bureau,era FROM lookup_slip WHERE slip_id=?',
                     (slip_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'slip_missing', 'Lookup slip was not registered')
    return {'slip': slip_id, 'bureau': row['bureau'], 'era': row['era']}
