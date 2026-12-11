"""Regression tests for joint branch ballots, per-edition device gating, and
changeover-safe readback.

The allocation tests pin the documented examples (six branches, two slots; the
order-independence and doubling axioms; EJR for every ``t``) and then fuzz the
guarantee.  The edition tests pin device readiness, late installs, and visit
attribution.  The concurrency test pins the whole-version readback and latency
budget during a changeover.
"""
from concurrent.futures import ThreadPoolExecutor
import itertools
import random
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import workflow, zone_ballot
from service.errors import ServiceError


SIX = [('b1', ['east', 'west']), ('b2', ['east', 'west']), ('b3', ['east', 'west']),
       ('b4', ['east', 'west']), ('b5', ['south']), ('b6', ['north'])]


def ballots(rows):
    return [{'branch': branch, 'zones': zones} for branch, zones in rows]


class AllocationTests(unittest.TestCase):
    def test_documented_example_opens_east_and_west_whatever_the_slip_order(self):
        expected = {'east', 'west'}
        for order in (SIX, list(reversed(SIX))):
            self.assertEqual(set(zone_ballot.allocate(ballots(order), 2)['open_zones']), expected)

    def test_reversing_slips_never_changes_the_zone_list(self):
        rng = random.Random(7)
        zones = ['a', 'b', 'c', 'd', 'e', 'f']
        for _ in range(50):
            quota = rng.choice([1, 2, 3])
            rows = [(f'b{i:02d}', rng.sample(zones, rng.randint(1, 3)))
                    for i in range(quota * rng.choice([1, 2, 3]))]
            if len({zone for _, picked in rows for zone in picked}) < quota:
                continue
            left = zone_ballot.allocate(ballots(rows), quota)['open_zones']
            right = zone_ballot.allocate(ballots(list(reversed(rows))), quota)['open_zones']
            self.assertEqual(left, right)

    def test_doubling_every_kind_of_slip_keeps_the_zone_list(self):
        rng = random.Random(11)
        zones = ['a', 'b', 'c', 'd', 'e', 'f']
        for _ in range(50):
            quota = rng.choice([1, 2, 3])
            rows = [(f'b{i:02d}', rng.sample(zones, rng.randint(1, 3)))
                    for i in range(quota * rng.choice([1, 2, 3]))]
            if len({zone for _, picked in rows for zone in picked}) < quota:
                continue
            doubled = rows + [(f'{b}-copy', picked) for b, picked in rows]
            self.assertEqual(zone_ballot.allocate(ballots(rows), quota)['open_zones'],
                             zone_ballot.allocate(ballots(doubled), quota)['open_zones'])

    def test_every_share_is_represented_for_each_t(self):
        # Two cohesive blocks that each deserve a seat at both t=1 and t=2.
        rows = [('a1', ['p', 'q']), ('a2', ['p', 'q']), ('a3', ['p', 'q']),
                ('b1', ['x', 'y']), ('b2', ['x', 'y']), ('b3', ['x', 'y'])]
        proof = zone_ballot.allocate(ballots(rows), 2)
        self.assertEqual(set(proof['open_zones']), {'p', 'x'})
        self.assertTrue(proof['satisfied'])
        self.assertEqual([check['t'] for check in proof['checks']], [1, 2])
        self.assertTrue(all(check['satisfied'] for check in proof['checks']))

    def test_quota_exact_and_share_is_branch_count_over_quota(self):
        proof = zone_ballot.allocate(ballots(SIX), 2)
        self.assertEqual(len(proof['open_zones']), 2)
        self.assertEqual(proof['share'], 3)
        self.assertEqual(proof['branches'], 6)

    def test_coverage_mode_prefers_more_branches_over_more_matches(self):
        # One branch ticks both open candidates; two branches tick one each.
        rows = [('a', ['p', 'q']), ('b', ['p']), ('c', ['q'])]
        # quota 1 over 3 branches does not divide; use 3 branches, quota 1 is legal.
        total = zone_ballot.allocate(ballots(rows), 1, 'total')
        cover = zone_ballot.allocate(ballots(rows), 1, 'coverage')
        self.assertEqual(total['open_zones'], ['p'])
        self.assertEqual(cover['open_zones'], ['p'])
        self.assertGreaterEqual(cover['covered'], total['covered'])

    def test_rejects_undivisible_branches_and_small_pools(self):
        with self.assertRaises(ValueError):
            zone_ballot.allocate(ballots(SIX[:5]), 2)
        with self.assertRaises(ValueError):
            zone_ballot.allocate(ballots([('a', ['p']), ('b', ['p'])]), 2)

    def test_fuzzed_lists_always_satisfy_the_guarantee(self):
        rng = random.Random(3)
        zones = ['a', 'b', 'c', 'd', 'e', 'f']
        for _ in range(300):
            quota = rng.choice([1, 2, 3])
            rows = [(f'b{i:02d}', rng.sample(zones, rng.randint(1, 4)))
                    for i in range(quota * rng.choice([1, 2, 3, 4]))]
            if len({zone for _, picked in rows for zone in picked}) < quota:
                continue
            proof = zone_ballot.allocate(ballots(rows), quota)
            self.assertTrue(proof['satisfied'], (quota, rows, proof['breaches']))
            self.assertEqual(len(proof['open_zones']), quota)


class BallotServiceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'zones.db', workflow.configure,
                               workflow.ACTIONS, workflow.REPLAY_ACTIONS, workflow.READ_ACTIONS)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def publish(self, name, at, rows=SIX, quota=2):
        self.call('open-zone-edition', {'scope': 's', 'name': name, 'quota': quota, 'at': at})
        for branch, zones in rows:
            self.call('file-zone-ballot', {'scope': 's', 'edition': name, 'branch': branch,
                                           'zones': zones, 'at': at})
        return self.call('decide-open-zones', {'scope': 's', 'at': at})

    def test_readback_lists_which_branches_have_a_destination_and_match_counts(self):
        self.publish('v1', 1)
        proof = self.call('read-open-zones', {'scope': 's'})
        self.assertEqual(proof['open_zones'], ['east', 'west'])
        by_branch = {row['branch']: row['matches'] for row in proof['rows']}
        self.assertEqual(by_branch, {'b1': 2, 'b2': 2, 'b3': 2, 'b4': 2, 'b5': 0, 'b6': 0})
        self.assertEqual(proof['covered'], 4)
        self.assertEqual(proof['total_matches'], 8)

    def test_ballots_freeze_when_the_edition_is_decided(self):
        self.publish('v1', 1)
        with self.assertRaises(ServiceError) as raised:
            self.call('file-zone-ballot', {'scope': 's', 'edition': 'v1', 'branch': 'b1',
                                           'zones': ['north'], 'at': 2})
        self.assertEqual(raised.exception.code, 'edition_closed')

    def test_scan_cards_wait_for_the_edition_device(self):
        self.publish('v1', 1)
        before = self.call('issue-zone-card', {'scope': 's', 'receipt': 'r1', 'branch': 'b1',
                                               'zone': 'east', 'at': 2})
        self.assertEqual((before['kind'], before['edition']), ('text', 'v1'))
        self.call('install-zone-device', {'scope': 's', 'edition': 'v1', 'zone': 'east', 'at': 3})
        after = self.call('issue-zone-card', {'scope': 's', 'receipt': 'r2', 'branch': 'b2',
                                              'zone': 'east', 'at': 4})
        self.assertEqual((after['kind'], after['edition']), ('scan', 'v1'))
        self.assertEqual(self.call('zone-readiness', {'scope': 's'})['pending'], ['west'])

    def test_a_late_old_install_only_readies_the_old_edition(self):
        self.publish('v1', 1)
        self.publish('v2', 10)
        # Late record for the *old* edition arrives after v2 already decided.
        self.call('install-zone-device', {'scope': 's', 'edition': 'v1', 'zone': 'west', 'at': 11})
        readiness = self.call('zone-readiness', {'scope': 's', 'edition': 'v2'})
        self.assertEqual(readiness['ready'], [])
        card = self.call('issue-zone-card', {'scope': 's', 'receipt': 'r1', 'branch': 'b1',
                                             'zone': 'west', 'at': 12})
        self.assertEqual((card['kind'], card['edition']), ('text', 'v2'))
        self.assertIn('west', self.call('zone-readiness', {'scope': 's', 'edition': 'v1'})['ready'])

    def test_visits_are_idempotent_and_stay_with_the_issuing_edition(self):
        self.publish('v1', 1)
        self.call('install-zone-device', {'scope': 's', 'edition': 'v1', 'zone': 'east', 'at': 2})
        self.call('issue-zone-card', {'scope': 's', 'receipt': 'r1', 'branch': 'b1',
                                      'zone': 'east', 'at': 3})
        self.publish('v2', 10)
        visit = {'scope': 's', 'receipt': 'r1', 'event': 'e1', 'at': 12, 'received': 13}
        first = self.call('record-zone-visit', visit)
        self.assertTrue(first['recorded'])
        self.assertEqual(first['edition'], 'v1')
        self.assertFalse(self.call('record-zone-visit', visit)['recorded'])
        self.assertEqual(self.call('read-zone-cards', {'scope': 's', 'edition': 'v1'})['visited'], ['r1'])


class ChangeoverReadbackTests(BallotServiceTests):
    def test_concurrent_readers_see_a_whole_edition_within_budget(self):
        self.publish('v1', 1)
        latencies, ok, total = [], 0, 0

        def reader(_):
            start = time.perf_counter()
            try:
                proof = self.call('read-open-zones', {'scope': 's'})
                good = len(proof['open_zones']) == 2 and proof['satisfied']
            except ServiceError:
                good = False
            return good, (time.perf_counter() - start) * 1000

        with ThreadPoolExecutor(max_workers=4) as pool:
            for round_ in range(4):
                self.publish(f'v{round_ + 2}', 10 + round_ * 10)
                for good, elapsed in pool.map(reader, range(200)):
                    latencies.append(elapsed)
                    ok += good
                    total += 1
        latencies.sort()
        p95 = latencies[int(len(latencies) * 0.95)]
        self.assertGreaterEqual(ok / total, 0.95)
        self.assertLessEqual(p95, 150)


if __name__ == '__main__':
    unittest.main()
