import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from collector import init_db
from matcher import match_all, finance_route, street, load_snapshot, render

PARENT = dict(account_id='parent', name='Bellhaven Senior Living (Parent Account)', parent_id='', status='Active')
LOCATION = dict(source_url='https://example.test/communities/test', name='Bellhaven of Example',
                street='10 West Main Street', city='Example', state='OH', zip='01234',
                care_offerings=['Assisted Living'], administrator='Alex Smith', phone='(555) 123-4567')
ACCOUNT = dict(account_id='a', name='Bellhaven of Example', billing_street='10 W Main St',
               billing_city='Example', billing_state='OH', billing_zip='01234', care_type='Assisted Living',
               parent_id='parent', parent_name=PARENT['name'], status='Active', phone='5551234567',
               lifetime_revenue=0, outstanding_ar=0, chow_current_account='', duplicate_of_account='')


def report(accounts=None, locations=None, contacts=None):
    return match_all(locations or [copy.deepcopy(LOCATION)], [copy.deepcopy(PARENT)] + (accounts or [copy.deepcopy(ACCOUNT)]), contacts or [])


class MatchingTests(unittest.TestCase):
    def test_abbreviations_preserve_units_and_numbers(self):
        self.assertEqual(street('10 Northwest Main Street'), street('10 NW Main St'))
        self.assertNotEqual(street('10 Main St Unit 2'), street('10 Main St Unit 3'))
        self.assertNotEqual(street('10 Main Pk'), street('10 Main Pike'))

    def test_confident_match_needs_no_cosmetic_address_change(self):
        f = report()[0]
        self.assertEqual(f['classification'], 'Confident match')
        self.assertEqual(f['actions'], [])

    def test_same_name_different_state_is_not_match(self):
        a = dict(ACCOUNT, billing_state='CO', billing_city='Other', billing_street='99 Other Rd',
                 phone='5559999999', billing_zip='99999', parent_id='other')
        f = report([a])[0]
        self.assertEqual(f['classification'], 'New account')
        self.assertFalse(f['candidates'][0]['eligible'])

    def test_renamed_facility_matches_address_and_administrator(self):
        a = dict(ACCOUNT, name='Old Manor', phone='')
        contacts = [dict(account_id='a', name='Alex Smith', title='Administrator', is_active=True)]
        f = report([a], contacts=contacts)[0]
        self.assertEqual(f['classification'], 'Field correction')
        self.assertEqual(f['actions'][0]['changes'][0]['field'], 'name')

    def test_chow_preserves_old_fields(self):
        f = report([dict(ACCOUNT, name='Old name', parent_id='other', lifetime_revenue=100, outstanding_ar=20)])[0]
        self.assertEqual(f['classification'], 'CHOW required')
        self.assertEqual(len(f['actions']), 1)
        action = f['actions'][0]
        self.assertEqual(set(action['old_account_patch']), {'chow_current_account'})
        self.assertNotIn('lifetime_revenue', action['create_fields'])
        self.assertNotIn('outstanding_ar', action['create_fields'])

    def test_billing_branches(self):
        for revenue, ar, expected in [(10, 2, 'chow'), (10, 0, 'reparent'), (0, 2, 'reparent'),
                                      (0, 0, 'reparent'), (None, 0, 'blocked'), (10, float('nan'), 'blocked')]:
            with self.subTest(revenue=revenue, ar=ar):
                self.assertEqual(finance_route(dict(lifetime_revenue=revenue, outstanding_ar=ar)), expected)

    def test_invalid_billing_blocks_all_actions(self):
        f = report([dict(ACCOUNT, parent_id='other', lifetime_revenue=None)])[0]
        self.assertEqual(f['classification'], 'Needs investigation')
        self.assertEqual(f['actions'], [])

    def test_zip_typo_with_independent_corroboration(self):
        contacts = [dict(account_id='a', name='Alex Smith', title='Administrator', is_active=True)]
        f = report([dict(ACCOUNT, billing_zip='01243')], contacts=contacts)[0]
        self.assertEqual(f['classification'], 'Field correction')
        self.assertEqual(f['actions'][0]['changes'], [{'field': 'billing_zip', 'before': '01243', 'after': '01234'}])

    def test_zip_conflict_without_corroboration_stays_unresolved(self):
        f = report([dict(ACCOUNT, billing_zip='01243', phone='')])[0]
        self.assertEqual(f['classification'], 'Needs investigation')
        self.assertEqual(f['actions'], [])

    def test_po_box_preserved(self):
        f = report([dict(ACCOUNT, billing_street='PO Box 517')])[0]
        self.assertEqual(f['classification'], 'Matched — review details')
        self.assertEqual(f['actions'], [])

    def test_tied_candidates_do_not_get_arbitrary_survivor(self):
        f = report([dict(ACCOUNT, account_id='a'), dict(ACCOUNT, account_id='b')])[0]
        self.assertEqual(f['classification'], 'Needs investigation')
        self.assertIsNone(f['selected_account_id'])
        self.assertEqual(f['actions'], [])

    def test_stronger_candidate_duplicate_suggestion(self):
        f = report([ACCOUNT, dict(ACCOUNT, account_id='b', phone='5559999999')])[0]
        self.assertEqual(f['selected_account_id'], 'a')
        action = f['actions'][0]
        self.assertEqual(action['type'], 'possible_duplicate')
        self.assertEqual(action['changes'][1]['after'], 'a')

    def test_financial_duplicate_is_not_marked_inactive(self):
        f = report([ACCOUNT, dict(ACCOUNT, account_id='b', phone='', lifetime_revenue=50)])[0]
        self.assertEqual(f['actions'], [])
        self.assertTrue(any('financial history' in n for n in f['notes']))

    def test_existing_chow_record_is_not_reused(self):
        f = report([dict(ACCOUNT, chow_current_account='new', parent_id='old')])[0]
        self.assertEqual(f['classification'], 'Needs investigation')
        self.assertEqual(f['actions'], [])

    def test_absence_does_not_reparent(self):
        absent = dict(ACCOUNT, account_id='absent', name='Other community', billing_city='Away',
                      billing_state='MI', billing_zip='99999', billing_street='900 Other St', phone='')
        f = report([ACCOUNT, absent])[-1]
        self.assertEqual(f['classification'], 'Absent from website')
        self.assertEqual([c['field'] for c in f['actions'][0]['changes']], ['status'])

    def test_many_locations_cannot_share_account(self):
        second = dict(LOCATION, source_url='https://example.test/communities/second')
        fs = report(locations=[LOCATION, second])
        self.assertTrue(all(f['classification'] == 'Needs investigation' and not f['actions'] for f in fs))

    def test_inactive_account_is_not_reactivated(self):
        f = report([dict(ACCOUNT, status='Inactive')])[0]
        self.assertEqual(f['classification'], 'Needs investigation')
        self.assertEqual(f['actions'], [])

    def test_report_is_deterministic_and_escapes_html(self):
        first = report(); second = report()
        self.assertEqual(first, second)
        first[0]['title'] = '<script>alert(1)</script>'
        rendered = render(dict(run_id='test', rule_version='1', summary={}, findings=first))
        self.assertNotIn('<script>', rendered)
        self.assertIn('&lt;script&gt;', rendered)

    def test_latest_failed_run_cannot_silently_use_old_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = init_db(Path(tmp))
            db.execute("INSERT INTO runs(id,started_at,status) VALUES ('old','2026-01-01','complete')")
            db.execute("INSERT INTO runs(id,started_at,status) VALUES ('new','2026-01-02','failed')")
            db.commit(); db.close()
            with self.assertRaises(ValueError): load_snapshot(Path(tmp))


if __name__ == '__main__': unittest.main()
