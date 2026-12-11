"""Branch ballots jointly decide which zones open the shared scan board.

Each branch files one recommendation slip listing the zones it is willing to
bring readers to.  The quota of zones is fixed in advance and the service
selects exactly that many zones out of the nominated pool.  Selection is
independent of submission order and of uniform duplication of every kind of
slip, and it carries the extended justified representation (EJR) guarantee at
the quota's share granularity:

* the number of participating branches divides by the quota, so
  ``share = branches / quota`` branches form one share (一份);
* for every ``t`` from 1 through the quota, any set of branches spanning at
  least ``t`` shares that jointly nominated at least ``t`` zones contains at
  least one branch with ``t`` of its own nominations selected.

Among quota-exact lists that keep the guarantee, the service returns the best
one: ``mode='total'`` first maximises the total number of branch-zone matches
and then the number of branches with a destination; ``mode='coverage'``
reverses that priority.  Remaining ties fall to the sorted zone identifiers, so
reversing the slips changes nothing.  When no quota-exact list can keep the
guarantee (some ballots make it arithmetically impossible), the service
returns the list with the fewest breaches under the same tie-breaks instead of
refusing to decide.

Editions mirror the publication model.  Ballots are collected in an open
edition and a decision freezes them into an immutable plan.  Devices are
installed per edition: a zone issues scan cards only once its device for the
active edition is installed, and otherwise keeps issuing text cards.  A late
install record naming an older edition only makes that older edition ready,
even when the same zone is selected again.  Cards keep the edition that issued
them, so visits registered with the original receipt count at most once and
stay with the issuing edition.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from .editions import identifier, identifiers, integer

MODES = ('total', 'coverage')
MAX_BRANCHES = 200
MAX_ZONES = 30
MAX_QUOTA = 12
ENUMERATION_LIMIT = 2_000_000


def _normalize_ballots(raw):
    """Return sorted ``(branch, zones_tuple)`` rows and the sorted zone pool."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BRANCHES:
        raise ValueError(f'branches must contain 1-{MAX_BRANCHES} ballot objects')
    rows, seen = [], set()
    for position, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f'ballot {position} must be an object')
        branch = identifier(item.get('branch'), 'branch')
        if branch in seen:
            raise ValueError(f'ballot {position} repeats a branch')
        seen.add(branch)
        zones = tuple(sorted(identifiers(item.get('zones'), 'zones')))
        rows.append((branch, zones))
    rows.sort()
    pool = tuple(sorted({zone for _, zones in rows for zone in zones}))
    return rows, pool


def _masks(rows, pool):
    index = {zone: position for position, zone in enumerate(pool)}
    return [sum(1 << index[zone] for zone in zones) for _, zones in rows]


def _hits(masks, chosen_mask):
    return [(mask & chosen_mask).bit_count() for mask in masks]


def _cohesive_groups(rows, quota, t):
    """Common ``t``-zone sets that at least ``t`` shares of branches tick together.

    A group is *cohesive* at level ``t`` when every member ticked all ``t``
    zones of a common set and the group spans at least ``t`` shares of the
    branches.  Every such common set is a ``t``-subset of some ballot, so
    ballots are the only places worth looking.  Returns ``(common, members)``
    pairs with ``common`` a sorted tuple and ``members`` ballot positions.
    """
    branches = len(rows)
    threshold = -(-t * branches // quota)
    seen, groups = set(), []
    for _, zones in rows:
        if len(zones) < t:
            continue
        for common in _subsets(zones, t):
            if common in seen:
                continue
            key = frozenset(common)
            members = [position for position, (_, ballot) in enumerate(rows)
                       if key <= set(ballot)]
            if len(members) >= threshold:
                seen.add(common)
                groups.append((common, members))
    return groups


def _subsets(values, size):
    if size == 0:
        yield ()
        return
    for position in range(len(values) - size + 1):
        for rest in _subsets(values[position + 1:], size - 1):
            yield (values[position],) + rest


def _breach_levels(groups, quota, chosen_mask, masks):
    """Return the set of ``t`` levels whose cohesive groups stay unsatisfied."""
    hits = _hits(masks, chosen_mask)
    found = set()
    for t in range(1, quota + 1):
        for _, members in groups[t]:
            if all(hits[position] < t for position in members):
                found.add(t)
                break
    return found


def _group_table(rows, quota):
    return {t: _cohesive_groups(rows, quota, t) for t in range(1, quota + 1)}


def _key(chosen_mask, masks, mode):
    hits = _hits(masks, chosen_mask)
    total, covered = sum(hits), sum(1 for value in hits if value)
    return (total, covered) if mode == 'total' else (covered, total)


def _tuple(pool, chosen_mask):
    return tuple(zone for position, zone in enumerate(pool) if chosen_mask >> position & 1)


def _combinations(count, quota):
    """Iterate quota-bit masks over ``count`` positions in ascending order."""

    def walk(start, left, mask):
        if left == 0:
            yield mask
            return
        for position in range(start, count - left + 1):
            yield from walk(position + 1, left - 1, mask | 1 << position)

    yield from walk(0, quota, 0)


def _count_combinations(count, quota):
    result = 1
    for step in range(quota):
        result = result * (count - step) // (step + 1)
    return result


def _pav(rows, quota, pool, mode, masks):
    """Proportional approval voting fallback; it always keeps EJR.

    Each pick maximises the summed ``1/(1 + hit)``-style incremental approval,
    so a group of size ``s`` is served after about ``quota * s / branches``
    picks, which is exactly the share granularity the guarantee needs.
    """
    chosen = 0
    for _ in range(quota):
        best = None
        for position in range(len(pool)):
            bit = 1 << position
            if chosen & bit:
                continue
            gain = 0.0
            for mask in masks:
                if mask & bit:
                    gain += 1.0 / (1 + _hits([mask], chosen)[0])
            candidate = chosen | bit
            rank = _key(candidate, masks, mode)
            if best is None or gain > best[0] or (gain == best[0] and rank > best[1]):
                best = (gain, rank, position)
        if best is None:
            break
        chosen |= 1 << best[2]
    return chosen


def allocate(ballots, quota, mode='total'):
    """Select exactly ``quota`` zones from the nominated pool."""
    quota = integer(quota, 'quota', 1, MAX_QUOTA)
    if mode not in MODES:
        raise ValueError(f'mode must be one of {", ".join(MODES)}')
    rows, pool = _normalize_ballots(ballots)
    branches = len(rows)
    if branches % quota:
        raise ValueError('the number of branches must be divisible by the quota')
    if len(pool) < quota:
        raise ValueError('the nominated zones must be at least the quota')
    masks = _masks(rows, pool)
    groups = _group_table(rows, quota)
    if _count_combinations(len(pool), quota) <= ENUMERATION_LIMIT:
        best = None
        for candidate in _combinations(len(pool), quota):
            breaches = len(_breach_levels(groups, quota, candidate, masks))
            rank = _key(candidate, masks, mode)
            order = _tuple(pool, candidate)
            # Prefer fewer breaches, then the mode's objective, then the
            # sorted zone list (lower tuple wins), so ties never depend on
            # the slip order.
            score = (breaches, -rank[0], -rank[1], order)
            if best is None or score < best[0]:
                best = (score, candidate)
        chosen = best[1]
    else:
        chosen = _pav(rows, quota, pool, mode, masks)
    return _report(rows, pool, quota, mode, chosen, masks, groups)


def _report(rows, pool, quota, mode, chosen, masks, groups=None):
    branches = len(rows)
    groups = groups or _group_table(rows, quota)
    hits = _hits(masks, chosen)
    selected = set(_tuple(pool, chosen))
    total, covered = sum(hits), sum(1 for value in hits if value)
    breaches = sorted(_breach_levels(groups, quota, chosen, masks))
    return {
        'quota': quota,
        'mode': mode,
        'branches': branches,
        'share': branches // quota,
        'pool': list(pool),
        'open_zones': list(_tuple(pool, chosen)),
        'total_matches': total,
        'covered': covered,
        'satisfied': not breaches,
        'breaches': [{'t': t} for t in breaches],
        'checks': [{'t': t, 'threshold': t * branches // quota,
                    'satisfied': t not in breaches}
                   for t in range(1, quota + 1)],
        'rows': [{'branch': branch, 'zones': list(zones), 'matches': hit,
                  'matched_zones': [zone for zone in zones if zone in selected]}
                 for (branch, zones), hit in zip(rows, hits)],
    }


# ---------------------------------------------------------------------------
# Persistence: editions, frozen decisions, per-edition device readiness
# ---------------------------------------------------------------------------

def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS zone_edition(
        scope TEXT NOT NULL, name TEXT NOT NULL, head INTEGER NOT NULL DEFAULT 0,
        mode TEXT NOT NULL, quota INTEGER NOT NULL, at INTEGER NOT NULL,
        PRIMARY KEY(scope, name)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS zone_ballot(
        scope TEXT NOT NULL, edition TEXT NOT NULL, branch TEXT NOT NULL,
        zones TEXT NOT NULL, at INTEGER NOT NULL,
        PRIMARY KEY(scope, edition, branch)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS zone_decision(
        scope TEXT NOT NULL, edition TEXT NOT NULL, plan TEXT NOT NULL, at INTEGER NOT NULL,
        PRIMARY KEY(scope, edition)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS zone_device(
        scope TEXT NOT NULL, edition TEXT NOT NULL, zone TEXT NOT NULL, at INTEGER NOT NULL,
        PRIMARY KEY(scope, edition, zone)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS zone_card(
        card TEXT PRIMARY KEY, scope TEXT NOT NULL, edition TEXT NOT NULL,
        branch TEXT NOT NULL, zone TEXT NOT NULL, kind TEXT NOT NULL,
        at INTEGER NOT NULL, receipt TEXT NOT NULL UNIQUE
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS zone_visit(
        receipt TEXT PRIMARY KEY, card TEXT NOT NULL REFERENCES zone_card(card),
        event TEXT NOT NULL UNIQUE, at INTEGER NOT NULL, received INTEGER NOT NULL
    )''')


def _edition(db, scope, name):
    row = db.execute('SELECT * FROM zone_edition WHERE scope=? AND name=?', (scope, name)).fetchone()
    return dict(row) if row else None


def _ballots(db, scope, edition):
    return [{'branch': row['branch'], 'zones': json.loads(row['zones'])}
            for row in db.execute('SELECT branch, zones FROM zone_ballot WHERE scope=? AND edition=? '
                                  'ORDER BY branch', (scope, edition))]


def _decision(db, scope, edition):
    row = db.execute('SELECT plan FROM zone_decision WHERE scope=? AND edition=?',
                     (scope, edition)).fetchone()
    return json.loads(row['plan']) if row else None


def _head(db, scope):
    row = db.execute('SELECT name FROM zone_edition WHERE scope=? AND head=1', (scope,)).fetchone()
    return row['name'] if row else None


def _serving(db, scope):
    """The newest edition that already froze a zone list.

    Opening a new edition moves the head at once so ballots can be filed, but
    the previous complete plan keeps serving until the new one is decided.  A
    reader therefore always sees one whole edition, never a half-built one.
    """
    row = db.execute('''SELECT e.name FROM zone_edition e JOIN zone_decision d
        ON d.scope=e.scope AND d.edition=e.name
        WHERE e.scope=? ORDER BY e.at DESC, e.rowid DESC LIMIT 1''', (scope,)).fetchone()
    return row['name'] if row else None


def open_edition(db, data):
    """Open a new edition of the ballot and switch the head to it."""
    scope = identifier(data['scope'], 'scope')
    name = identifier(data['name'], 'name')
    mode = data.get('mode', 'total')
    if mode not in MODES:
        raise ValueError(f'mode must be one of {", ".join(MODES)}')
    quota = integer(data['quota'], 'quota', 1, MAX_QUOTA)
    at = integer(data['at'], 'at')
    current = _head(db, scope)
    if current == name:
        return {'scope': scope, 'edition': name, 'quota': quota, 'mode': mode, 'changed': False}
    existing = _edition(db, scope, name)
    if existing is not None:
        raise ServiceError(409, 'edition_exists', 'A closed edition keeps its ballots')
    db.execute('UPDATE zone_edition SET head=0 WHERE scope=? AND head=1', (scope,))
    db.execute('INSERT INTO zone_edition VALUES(?,?,?,?,?,?)', (scope, name, 1, mode, quota, at))
    return {'scope': scope, 'edition': name, 'quota': quota, 'mode': mode, 'changed': True}


def file_ballot(db, data):
    """File one branch's recommendation slip for the open edition."""
    scope = identifier(data['scope'], 'scope')
    edition = identifier(data['edition'], 'edition')
    branch = identifier(data['branch'], 'branch')
    zones = sorted(identifiers(data['zones'], 'zones'))
    at = integer(data['at'], 'at')
    record = _edition(db, scope, edition)
    if record is None:
        raise ServiceError(404, 'unknown_edition', 'Open the edition before filing ballots')
    if record['head'] != 1:
        raise ServiceError(409, 'edition_closed', 'This edition already froze its zone list')
    if _decision(db, scope, edition) is not None:
        raise ServiceError(409, 'edition_closed', 'This edition already froze its zone list')
    previous = db.execute('SELECT zones FROM zone_ballot WHERE scope=? AND edition=? AND branch=?',
                          (scope, edition, branch)).fetchone()
    encoded = encode(zones)
    if previous is not None and previous['zones'] != encoded:
        raise ServiceError(409, 'ballot_changed', 'A branch files one slip per edition')
    if previous is None:
        db.execute('INSERT INTO zone_ballot VALUES(?,?,?,?,?)', (scope, edition, branch, encoded, at))
    return {'scope': scope, 'edition': edition, 'branch': branch, 'zones': zones,
            'reused': previous is not None}


def decide(db, data):
    """Freeze the open edition's ballots into the immutable zone list."""
    scope = identifier(data['scope'], 'scope')
    edition = identifier(data.get('edition', _head(db, scope) or ''), 'edition')
    at = integer(data['at'], 'at')
    record = _edition(db, scope, edition)
    if record is None:
        raise ServiceError(404, 'unknown_edition', 'Open the edition before deciding')
    plan = _decision(db, scope, edition)
    if plan is not None:
        return {**plan, 'reused': True}
    ballot = _ballots(db, scope, edition)
    try:
        result = allocate(ballot, record['quota'], record['mode'])
    except ValueError as exc:
        raise ServiceError(422, 'unsuitable_ballots', str(exc)) from exc
    plan = {'scope': scope, 'edition': edition, 'at': at, **result}
    db.execute('INSERT INTO zone_decision VALUES(?,?,?,?)', (scope, edition, encode(plan), at))
    return {**plan, 'reused': False}


def read_decision(db, data):
    scope = identifier(data['scope'], 'scope')
    edition = data.get('edition')
    name = identifier(edition, 'edition') if edition is not None else _serving(db, scope)
    if name is None:
        raise ServiceError(404, 'no_decision', 'Decide an edition before reading its zone list')
    plan = _decision(db, scope, name)
    if plan is None:
        raise ServiceError(404, 'no_decision', 'Decide the edition before reading its zone list')
    return plan


def install_device(db, data):
    """Record that a zone's device for one edition is installed.

    The edition named in the request is authoritative: an old install record
    only ever marks that old edition ready, even if the zone is selected again
    in a later edition.
    """
    scope = identifier(data['scope'], 'scope')
    edition = identifier(data['edition'], 'edition')
    zone = identifier(data['zone'], 'zone')
    at = integer(data['at'], 'at')
    if _edition(db, scope, edition) is None:
        raise ServiceError(404, 'unknown_edition', 'Open the edition before installing devices')
    plan = _decision(db, scope, edition)
    if plan is None:
        raise ServiceError(409, 'no_decision', 'Decide the edition before installing devices')
    if zone not in plan['open_zones']:
        raise ServiceError(409, 'zone_not_open', 'Only a selected zone gets a device')
    existing = db.execute('SELECT at FROM zone_device WHERE scope=? AND edition=? AND zone=?',
                          (scope, edition, zone)).fetchone()
    if existing is not None:
        return {'scope': scope, 'edition': edition, 'zone': zone, 'installed': True,
                'ready': True, 'reused': True}
    db.execute('INSERT INTO zone_device VALUES(?,?,?,?)', (scope, edition, zone, at))
    return {'scope': scope, 'edition': edition, 'zone': zone, 'installed': True,
            'ready': True, 'reused': False}


def _ready(db, scope, edition, zone):
    return db.execute('SELECT 1 FROM zone_device WHERE scope=? AND edition=? AND zone=?',
                      (scope, edition, zone)).fetchone() is not None


def readiness(db, data):
    scope = identifier(data['scope'], 'scope')
    chosen = data.get('edition')
    edition = identifier(chosen, 'edition') if chosen is not None else _serving(db, scope)
    if edition is None:
        raise ServiceError(404, 'no_decision', 'Decide an edition before reading readiness')
    plan = _decision(db, scope, edition)
    if plan is None:
        raise ServiceError(404, 'no_decision', 'Decide the edition before reading readiness')
    zones = {zone: _ready(db, scope, edition, zone) for zone in plan['open_zones']}
    return {'scope': scope, 'edition': edition, 'head': _head(db, scope),
            'open_zones': plan['open_zones'], 'ready': sorted(z for z, ok in zones.items() if ok),
            'pending': sorted(z for z, ok in zones.items() if not ok)}


def issue_card(db, data):
    """Issue a scan card in an open zone, else a text card.

    Scan cards are only issued once the device for the *active* edition is
    installed.  The card records that edition, which is what later visit
    readback attributes to.
    """
    scope = identifier(data['scope'], 'scope')
    receipt = identifier(data['receipt'], 'receipt')
    branch = identifier(data['branch'], 'branch')
    zone = identifier(data['zone'], 'zone')
    at = integer(data['at'], 'at')
    previous = db.execute('SELECT * FROM zone_card WHERE receipt=?', (receipt,)).fetchone()
    if previous is not None:
        if (previous['scope'], previous['branch'], previous['zone']) != (scope, branch, zone):
            raise ServiceError(409, 'receipt_collision', 'Receipt was used for another card')
        return {'card': previous['card'], 'scope': scope, 'edition': previous['edition'],
                'branch': branch, 'zone': zone, 'kind': previous['kind'], 'reused': True}
    edition = _serving(db, scope)
    if edition is None:
        raise ServiceError(409, 'no_edition', 'Decide an edition before issuing cards')
    plan = _decision(db, scope, edition)
    selected = zone in plan['open_zones']
    # A card is only upgraded to scan once the device for this *serving* edition
    # is installed.  If a later edition reopens the zone, cards issued between
    # decisions stay text cards and belong to the edition they were issued in.
    kind = 'scan' if selected and _ready(db, scope, edition, zone) else 'text'
    card = payload_hash({'scope': scope, 'edition': edition, 'receipt': receipt})
    db.execute('INSERT INTO zone_card VALUES(?,?,?,?,?,?,?,?)',
               (card, scope, edition, branch, zone, kind, at, receipt))
    return {'card': card, 'scope': scope, 'edition': edition, 'branch': branch, 'zone': zone,
            'kind': kind, 'reused': False}


def record_visit(db, data):
    """Register an arrival against the original card receipt, once per receipt."""
    receipt = identifier(data['receipt'], 'receipt')
    event = identifier(data['event'], 'event')
    at = integer(data['at'], 'at')
    received = integer(data['received'], 'received')
    if received < at:
        raise ValueError('received must not precede at')
    card = db.execute('SELECT * FROM zone_card WHERE receipt=?', (receipt,)).fetchone()
    if card is None:
        raise ServiceError(404, 'unknown_receipt', 'Receipt does not exist')
    known = db.execute('SELECT * FROM zone_visit WHERE receipt=? OR event=?', (receipt, event)).fetchone()
    if known is not None:
        if (known['receipt'], known['event']) != (receipt, event):
            raise ServiceError(409, 'outcome_clash', 'Only the first visit is accepted')
        return {'recorded': False, 'edition': card['edition'], 'zone': card['zone'],
                'kind': card['kind'], 'card': card['card']}
    db.execute('INSERT INTO zone_visit VALUES(?,?,?,?,?)', (receipt, card['card'], event, at, received))
    return {'recorded': True, 'edition': card['edition'], 'zone': card['zone'],
            'kind': card['kind'], 'card': card['card']}


def card_readback(db, data):
    scope = identifier(data['scope'], 'scope')
    chosen = data.get('edition')
    edition = identifier(chosen, 'edition') if chosen is not None else _serving(db, scope)
    if edition is None:
        raise ServiceError(404, 'no_decision', 'Decide an edition before reading cards')
    rows = db.execute('''SELECT c.card, c.branch, c.zone, c.kind, c.receipt, v.event, v.at
        FROM zone_card c LEFT JOIN zone_visit v ON v.receipt=c.receipt
        WHERE c.scope=? AND c.edition=? ORDER BY c.at, c.card''', (scope, edition))
    cards = [dict(row) for row in rows]
    return {'scope': scope, 'edition': edition, 'cards': cards,
            'scan': sorted(row['card'] for row in cards if row['kind'] == 'scan'),
            'text': sorted(row['card'] for row in cards if row['kind'] == 'text'),
            'visited': sorted(row['receipt'] for row in cards if row['event'] is not None)}


ACTIONS = {
    'open-zone-edition': open_edition,
    'file-zone-ballot': file_ballot,
    'decide-open-zones': decide,
    'read-open-zones': read_decision,
    'install-zone-device': install_device,
    'zone-readiness': readiness,
    'issue-zone-card': issue_card,
    'record-zone-visit': record_visit,
    'read-zone-cards': card_readback,
}

REPLAY_ACTIONS = {'file-zone-ballot', 'install-zone-device', 'issue-zone-card', 'record-zone-visit'}

# Volatile readback served from a deferred snapshot so concurrent readers never
# queue behind writers mid-changeover.
READ_ACTIONS = {'read-open-zones', 'zone-readiness', 'read-zone-cards'}
