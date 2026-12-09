import unittest

from service.domain import semantics


def line(identity, **values):
    data = {'scope': 'moor', 'office': 'west', 'code': 'AB-1', 'station': 'ridge', 'effective': '1918-01-01',
            'expires': '1919-01-01', 'directions': ['dispatch'], 'bulletin': 'Moor telegram 31'}
    return dict(semantics.clean(data | values), id=identity)


class CodeEpochTests(unittest.TestCase):
    def test_fullwidth_and_separator_variants_are_the_same(self):
        self.assertEqual(semantics.normalize('ＡＢ １'), 'ab1')

    def test_same_code_at_independent_offices_is_contextual(self):
        one = line('one')
        two = line('two', office='east', station='plains')
        live = semantics.query({'scope': 'moor', 'code': 'AB-1', 'day': '1918-10-01'})
        self.assertEqual(semantics.search([one, two], live)['outcome'], 'office_context_needed')
        self.assertEqual(semantics.diagnose([one, two])[1], [])

    def test_overlap_is_located_to_its_civil_interval(self):
        one = line('one')
        two = line('two', station='plains', effective='1918-12-30', expires='1919-02-01')
        _, findings = semantics.diagnose([one, two])
        self.assertEqual((findings[0]['from'], findings[0]['until']), ('1918-12-30', '1919-01-01'))

    def test_end_boundary_exits_at_the_first_day_of_replacement(self):
        one = line('one')
        two = line('two', station='plains', effective='1919-01-01', expires='1919-07-01')
        _, findings = semantics.diagnose([one, two])
        self.assertEqual(findings, [])
        request = semantics.query({'scope': 'moor', 'day': '1919-01-01', 'code': 'AB-1'})
        self.assertEqual([row['station'] for row in semantics.search([one, two], request)['matches']], ['plains'])

    def test_relay_and_dispatch_assignments_can_coexist(self):
        _, findings = semantics.diagnose([line('one'), line('two', directions=['relay'], station='plains')])
        self.assertFalse(findings)

    def test_unpublished_day_displays_other_known_epochs(self):
        request = semantics.query({'scope': 'moor', 'day': '1920-01-01', 'code': 'AB-1'})
        result = semantics.search([line('one')], request)
        self.assertEqual(result['outcome'], 'outside_code_epoch')
        self.assertEqual(result['other_epochs'][0]['id'], 'one')
