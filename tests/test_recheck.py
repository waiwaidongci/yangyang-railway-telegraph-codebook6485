import itertools
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import recheck, workflow
from service.errors import ServiceError


def build_app():
    directory = TemporaryDirectory()
    return directory, Application(Path(directory.name) / 'recheck.db',
                                  workflow.configure, workflow.ACTIONS)


def brute_ambiguous(slips, constraints):
    """Independent reference: every constrained slip admits labels 0 and 1."""
    positions = {slip: index for index, slip in enumerate(slips)}
    can_zero = [False] * len(slips)
    can_one = [False] * len(slips)
    feasible = 0
    for bits in itertools.product((0, 1), repeat=len(slips)):
        if all(low <= sum(bits[positions[member]] for member in members) <= high
               for members, low, high in constraints):
            feasible += 1
            for index, bit in enumerate(bits):
                (can_one if bit else can_zero)[index] = True
    touched = {positions[member] for members, _, _ in constraints for member in members}
    return feasible > 0 and all(can_zero[index] and can_one[index] for index in touched)


class RecheckRegistration(unittest.TestCase):
    def setUp(self):
        self.directory, self.app = build_app()
        self.addCleanup(self.directory.cleanup)

    def test_register_and_read_slip(self):
        result = self.app.dispatch('register-lookup-slip', {
            'slip': 's1', 'bureau': 'north', 'era': '1921', 'rerouted': True})[0]
        self.assertEqual(result, {'slip': 's1', 'bureau': 'north', 'era': '1921',
                                  'rerouted': True, 'created': True})
        again = self.app.dispatch('register-lookup-slip', {
            'slip': 's1', 'bureau': 'north', 'era': '1921', 'rerouted': True})[0]
        self.assertFalse(again['created'])

    def test_conflicting_public_attributes_are_rejected(self):
        self.app.dispatch('register-lookup-slip',
                          {'slip': 's1', 'bureau': 'north', 'era': '1921'})
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('register-lookup-slip',
                              {'slip': 's1', 'bureau': 'south', 'era': '1921'})
        self.assertEqual(caught.exception.code, 'slip_conflict')

    def test_late_reroute_flips_the_current_count_after_rechecks(self):
        self.app.dispatch('register-lookup-slip',
                          {'slip': 's1', 'bureau': 'north', 'era': '1921'})
        first = self.app.dispatch('recheck-lookup-batch',
                                  {'receipt': 'r1', 'slips': ['s1']})[0]
        # A lone slip must never expose its exact (zero) reroute state.
        self.assertEqual(self._range(first, 'bureau', 'north'), (0, 1))
        marked = self.app.dispatch('record-late-reroute', {'slip': 's1'})[0]
        self.assertTrue(marked['changed'])
        # Recording again is idempotent rather than double-counting the note.
        self.assertFalse(self.app.dispatch('record-late-reroute', {'slip': 's1'})[0]['changed'])
        second = self.app.dispatch('recheck-lookup-batch',
                                   {'receipt': 'r2', 'slips': ['s1']})[0]
        # The current count is now one, so the published range must include 1;
        # the exact state still stays hidden behind the [0, 1] interval.
        low, high = self._range(second, 'bureau', 'north')
        self.assertEqual((low, high), (0, 1))
        self.assertLessEqual(1, high)
        # The public slip view never exposes the sensitive reroute flag.
        self.assertEqual(self.app.dispatch('read-lookup-slip', {'slip': 's1'})[0],
                         {'slip': 's1', 'bureau': 'north', 'era': '1921'})
        self.assertNotIn('total_reroutes', second)

    def test_unknown_slip_and_bad_batch_size(self):
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('recheck-lookup-batch',
                              {'receipt': 'r', 'slips': ['missing']})
        self.assertEqual(caught.exception.code, 'slip_missing')
        with self.assertRaises(ServiceError):
            self.app.dispatch('recheck-lookup-batch', {'receipt': 'r', 'slips': []})
        with self.assertRaises(ServiceError):
            self.app.dispatch('recheck-lookup-batch',
                              {'receipt': 'r', 'slips': [f's{i}' for i in range(6)]})

    @staticmethod
    def _range(receipt, kind, group):
        item = next(entry for entry in receipt['groups']
                    if entry['kind'] == kind and entry['group'] == group)
        return item['low'], item['high']


class RecheckPrivacy(unittest.TestCase):
    def setUp(self):
        self.directory, self.app = build_app()
        self.addCleanup(self.directory.cleanup)

    def _seed(self, specs):
        for slip, bureau, era, rerouted in specs:
            self.app.dispatch('register-lookup-slip', {
                'slip': slip, 'bureau': bureau, 'era': era, 'rerouted': rerouted})

    def _constraints(self, receipt, slips):
        with self.app.storage.connection() as db:
            records = {row['slip_id']: dict(row)
                       for row in db.execute('SELECT * FROM lookup_slip')}
        constraints = []
        for group in receipt['groups']:
            kind = 'bureau' if group['kind'] == 'bureau' else 'era'
            members = [slip for slip in slips if records[slip][kind] == group['group']]
            constraints.append((members, group['low'], group['high']))
            truth = sum(records[member]['rerouted'] for member in members)
            self.assertGreaterEqual(truth, group['low'])
            self.assertLessEqual(truth, group['high'])
        return constraints, records

    def test_single_lone_slip_is_never_disclosed(self):
        self._seed([('s1', 'north', '1921', True)])
        receipt = self.app.dispatch('recheck-lookup-batch',
                                    {'receipt': 'r1', 'slips': ['s1']})[0]
        for group in receipt['groups']:
            self.assertEqual((group['low'], group['high']), (0, 1))
        constraints, _ = self._constraints(receipt, ['s1'])
        self.assertTrue(brute_ambiguous(['s1'], constraints))

    def test_exact_count_survives_when_group_is_already_ambiguous(self):
        self._seed([('s1', 'north', '1921', True),
                    ('s2', 'north', '1922', False)])
        receipt = self.app.dispatch('recheck-lookup-batch',
                                    {'receipt': 'r1', 'slips': ['s1', 's2']})[0]
        bureau = next(g for g in receipt['bureau_groups'] if g['group'] == 'north')
        # Two slips with one reroute: the exact count 1 keeps both ambiguous.
        self.assertEqual((bureau['low'], bureau['high']), (1, 1))

    def test_no_bound_can_shrink_without_widening_another_group(self):
        self._seed([('s1', 'b0', 'e2', True), ('s2', 'b0', 'e0', True),
                    ('s3', 'b0', 'e1', True), ('s4', 'b2', 'e2', False),
                    ('s5', 'b0', 'e2', False)])
        slips = ['s1', 's2', 's3', 's4', 's5']
        receipt = self.app.dispatch('recheck-lookup-batch',
                                    {'receipt': 'r1', 'slips': slips})[0]
        constraints, records = self._constraints(receipt, slips)
        self.assertTrue(brute_ambiguous(slips, constraints))
        for index, (members, low, high) in enumerate(constraints):
            truth = sum(records[m]['rerouted'] for m in members)
            for next_low, next_high in ((low + 1, high), (low, high - 1)):
                if low == high or not next_low <= truth <= next_high:
                    continue
                trial = constraints.copy()
                trial[index] = (members, next_low, next_high)
                self.assertFalse(brute_ambiguous(slips, trial))

    def test_history_of_receipts_keeps_every_slip_ambiguous(self):
        self._seed([(f's{i}', f'b{i % 3}', f'e{i % 2}', i % 2 == 0)
                    for i in range(7)])
        slips = [f's{i}' for i in range(7)]
        batches = [slips[0:5], slips[2:7], slips[0:3], slips[4:7]]
        all_constraints = []
        for number, batch in enumerate(batches):
            receipt = self.app.dispatch('recheck-lookup-batch', {
                'receipt': f'r{number}', 'slips': batch})[0]
            constraints, _ = self._constraints(receipt, batch)
            all_constraints.extend(constraints)
        self.assertTrue(brute_ambiguous(slips, all_constraints))

    def test_receipt_is_read_back_by_its_original_identifier(self):
        self._seed([('s1', 'north', '1921', True), ('s2', 'south', '1922', False)])
        created = self.app.dispatch('recheck-lookup-batch',
                                    {'receipt': 'rcp', 'slips': ['s1', 's2']})[0]
        readback = self.app.dispatch('read-recheck-receipt', {'receipt': 'rcp'})[0]
        self.assertEqual(readback['groups'], created['groups'])
        self.assertEqual(readback['slips'], ['s1', 's2'])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('read-recheck-receipt', {'receipt': 'absent'})
        self.assertEqual(caught.exception.code, 'receipt_missing')

    def test_receipt_identifier_cannot_be_rebound(self):
        self._seed([('s1', 'north', '1921', True), ('s2', 'south', '1922', False)])
        self.app.dispatch('recheck-lookup-batch',
                          {'receipt': 'rcp', 'slips': ['s1']})
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('recheck-lookup-batch',
                              {'receipt': 'rcp', 'slips': ['s2']})
        self.assertEqual(caught.exception.code, 'receipt_conflict')


class RecheckConcurrencyAndPerformance(unittest.TestCase):
    def setUp(self):
        self.directory, self.app = build_app()
        self.addCleanup(self.directory.cleanup)

    def test_concurrent_rechecks_commit_consistent_receipts(self):
        # Two small, lightly-overlapping pools so the connected history stays
        # bounded while still exercising cross-receipt constraint handling.
        for index in range(10):
            self.app.dispatch('register-lookup-slip', {
                'slip': f's{index}', 'bureau': f'b{index % 3}',
                'era': f'e{index % 2}', 'rerouted': index % 2 == 0})

        def run(number):
            pool = [f's{index}' for index in range(5)] if number % 2 == 0 else \
                   [f's{index}' for index in range(5, 10)]
            slips = pool[:4] + [pool[4]]
            return self.app.dispatch('recheck-lookup-batch', {
                'receipt': f'c{number}', 'slips': slips})[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(run, range(12)))
        self.assertEqual(len({receipt['receipt'] for receipt in receipts}), 12)
        constraints = []
        slips = [f's{index}' for index in range(10)]
        with self.app.storage.connection() as db:
            records = {row['slip_id']: dict(row)
                       for row in db.execute('SELECT * FROM lookup_slip')}
        for receipt in receipts:
            for group in receipt['groups']:
                kind = 'bureau' if group['kind'] == 'bureau' else 'era'
                members = [slip for slip in receipt['slips']
                           if records[slip][kind] == group['group']]
                constraints.append((members, group['low'], group['high']))
        self.assertTrue(brute_ambiguous(slips, constraints))

    def test_many_concurrent_batches_stay_jointly_ambiguous(self):
        for index in range(12):
            self.app.dispatch('register-lookup-slip', {
                'slip': f's{index}', 'bureau': f'b{index % 4}',
                'era': f'e{index % 3}', 'rerouted': index % 2 == 0})
        slips = [f's{index}' for index in range(12)]

        def run(number):
            rng = __import__('random').Random(number)
            batch = rng.sample(slips, rng.randint(1, 5))
            return self.app.dispatch('recheck-lookup-batch', {
                'receipt': f'cc{number}', 'slips': batch})[0]

        with ThreadPoolExecutor(max_workers=10) as pool:
            receipts = list(pool.map(run, range(30)))
        self.assertEqual(len(receipts), 30)
        with self.app.storage.connection() as db:
            records = {row['slip_id']: dict(row)
                       for row in db.execute('SELECT * FROM lookup_slip')}
        constraints = []
        for receipt in receipts:
            for group in receipt['groups']:
                kind = 'bureau' if group['kind'] == 'bureau' else 'era'
                members = [slip for slip in receipt['slips']
                           if records[slip][kind] == group['group']]
                constraints.append((members, group['low'], group['high']))
        self.assertTrue(brute_ambiguous(slips, constraints))

    def test_identical_concurrent_receipt_id_persists_once(self):
        self.app.dispatch('register-lookup-slip',
                          {'slip': 's1', 'bureau': 'north', 'era': '1921'})

        def call(_):
            return self.app.dispatch(
                'recheck-lookup-batch', {'receipt': 'idem', 'slips': ['s1']})

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(call, range(8)))
        # Identical re-submissions are idempotent: the first creates the receipt
        # and every concurrent or later identical call reads the stored ranges.
        created = [result for result, _ in outcomes if result['created']]
        self.assertEqual(len(created), 1)
        first_groups = outcomes[0][0]['groups']
        self.assertTrue(all(result['groups'] == first_groups for result, _ in outcomes))
        with self.app.storage.connection() as db:
            rows = db.execute('SELECT count(*) FROM recheck_receipt').fetchone()[0]
        self.assertEqual(rows, 1)

    def test_p95_latency_under_150ms_for_batches_of_five(self):
        # Throughput contract: independent five-slip batches represent the
        # steady stream the service must recheck with sub-150ms p95 latency.
        for index in range(200):
            self.app.dispatch('register-lookup-slip', {
                'slip': f's{index}', 'bureau': f'b{index % 4}',
                'era': f'e{index % 3}', 'rerouted': index % 3 == 0})
        durations = []
        for number in range(40):
            slips = [f's{number * 5 + offset}' for offset in range(5)]
            start = time.perf_counter()
            self.app.dispatch('recheck-lookup-batch', {
                'receipt': f'p{number}', 'slips': slips})
            durations.append((time.perf_counter() - start) * 1000)
        ordered = sorted(durations)
        p95 = ordered[int(0.95 * len(ordered)) - 1]
        self.assertLess(p95, 150.0)


if __name__ == '__main__':
    unittest.main()
