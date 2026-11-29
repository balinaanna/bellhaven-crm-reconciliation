import copy
import json
from pathlib import Path
import tempfile
import unittest

from app import create_app
from collector import init_db
from review import ReviewError, business, connect, decide, sync
from test_matcher import ACCOUNT, LOCATION, PARENT


class FakeCRM:
    def __init__(self, accounts):
        self.accounts = {a['account_id']: copy.deepcopy(a) for a in accounts}
        self.writes = []
        self.lose_create = False
        self.fail_link = False
        self.lose_patch = False

    def get(self, key): return copy.deepcopy(self.accounts[key])
    def all_accounts(self): return list(copy.deepcopy(self.accounts).values())
    def create(self, fields):
        self.writes.append(('POST', fields.copy()))
        a = dict(fields, account_id='new', lifetime_revenue=0, outstanding_ar=0,
                 chow_current_account='', duplicate_of_account='', created_by_candidate=True)
        self.accounts['new'] = a
        if self.lose_create: raise ReviewError('Lost response')
        return a
    def patch(self, key, fields):
        if self.fail_link and 'chow_current_account' in fields: raise ReviewError('Link unavailable')
        self.writes.append(('PATCH', key, fields.copy()))
        self.accounts[key].update(fields)
        if self.lose_patch: raise ReviewError('Lost patch response')
        return self.get(key)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
    def tearDown(self): self.temp.cleanup()

    def seed(self, accounts, locations=None, run='1'):
        db = init_db(self.root)
        db.execute('INSERT INTO runs(id,started_at,status) VALUES (?,?,?)', (run, run, 'complete'))
        src = db.execute('INSERT INTO sources(run_id,url,captured_at,file_path,sha256) VALUES (?,?,?,?,?)',
                         (run,'https://example.test','today','unused','unused')).lastrowid
        for kind, rows in [('account', [PARENT]+accounts), ('location', locations if locations is not None else [LOCATION])]:
            for i, record in enumerate(rows):
                db.execute('INSERT INTO observations VALUES (?,?,?,?,?)',(run,kind,str(i),src,json.dumps(record)))
        db.commit(); db.close(); sync(self.root)
        with connect(self.root) as db:
            return [dict(r) for r in db.execute('SELECT * FROM proposals WHERE current=1 AND action_json IS NOT NULL')]

    def test_rejection_survives_same_scan_and_new_scan(self):
        a = dict(ACCOUNT, name='Old name'); key = self.seed([a])[0]['id']
        crm = FakeCRM([PARENT,a])
        decide(self.root,key,'reject','Anna','Keep billing convention',crm)
        self.seed([a],run='2')
        with connect(self.root) as db:
            rows = db.execute('SELECT * FROM proposals WHERE action_json IS NOT NULL').fetchall()
            self.assertEqual(len(rows),1); self.assertEqual(rows[0]['decision'],'rejected')
        self.assertEqual(crm.writes,[])

    def test_approval_verified_and_double_click_cannot_repeat(self):
        a = dict(ACCOUNT,name='Old name'); key=self.seed([a])[0]['id']; crm=FakeCRM([PARENT,a])
        decide(self.root,key,'approve','Anna','Name confirmed',crm)
        self.assertEqual(crm.accounts['a']['name'],LOCATION['name'])
        with self.assertRaises(ReviewError): decide(self.root,key,'approve','Anna','',crm)
        self.assertEqual(len(crm.writes),1)
        with connect(self.root) as db:
            self.assertEqual(db.execute('SELECT execution FROM proposals WHERE id=?',(key,)).fetchone()[0],'applied')

    def test_stale_finances_prevent_reparent(self):
        a=dict(ACCOUNT,parent_id='other',lifetime_revenue=10);key=self.seed([a])[0]['id'];crm=FakeCRM([PARENT,a])
        crm.accounts['a']['outstanding_ar']=1
        with self.assertRaises(ReviewError): decide(self.root,key,'approve','Anna','',crm)
        self.assertEqual(crm.writes,[])

    def test_chow_preserves_old_account(self):
        a=dict(ACCOUNT,parent_id='other',lifetime_revenue=10,outstanding_ar=1);key=self.seed([a])[0]['id'];crm=FakeCRM([PARENT,a])
        decide(self.root,key,'approve','Anna','Confirmed',crm)
        self.assertEqual(business(crm.accounts['a']),dict(business(a),chow_current_account='new'))
        self.assertEqual(crm.accounts['new']['parent_id'],'parent')
        self.assertEqual(crm.accounts['new']['lifetime_revenue'],0)

    def test_chow_resume_after_failed_link_creates_only_once(self):
        a=dict(ACCOUNT,parent_id='other',lifetime_revenue=10,outstanding_ar=1);key=self.seed([a])[0]['id'];crm=FakeCRM([PARENT,a]);crm.fail_link=True
        with self.assertRaises(ReviewError): decide(self.root,key,'approve','Anna','Confirmed',crm)
        crm.fail_link=False
        decide(self.root,key,'resume','Anna','',crm)
        self.assertEqual(len([w for w in crm.writes if w[0]=='POST']),1)
        self.assertEqual(crm.accounts['a']['chow_current_account'],'new')

    def test_lost_create_response_reconciles_marker(self):
        key=self.seed([])[0]['id'];crm=FakeCRM([PARENT]);crm.lose_create=True
        with self.assertRaises(ReviewError): decide(self.root,key,'approve','Anna','',crm)
        decide(self.root,key,'resume','Anna','',crm)
        self.assertEqual(len(crm.writes),1)

    def test_uncertain_create_without_marker_never_reposts(self):
        key=self.seed([])[0]['id'];crm=FakeCRM([PARENT]);crm.lose_create=True
        with self.assertRaises(ReviewError): decide(self.root,key,'approve','Anna','',crm)
        del crm.accounts['new']
        with self.assertRaises(ReviewError): decide(self.root,key,'resume','Anna','',crm)
        self.assertEqual(len(crm.writes),1)

    def test_lost_patch_response_reconciles_without_second_patch(self):
        a=dict(ACCOUNT,name='Old name');key=self.seed([a])[0]['id'];crm=FakeCRM([PARENT,a]);crm.lose_patch=True
        with self.assertRaises(ReviewError): decide(self.root,key,'approve','Anna','',crm)
        decide(self.root,key,'resume','Anna','',crm)
        self.assertEqual(len(crm.writes),1)

    def test_new_account_arriving_after_scan_blocks_creation(self):
        key=self.seed([])[0]['id'];crm=FakeCRM([PARENT,ACCOUNT])
        with self.assertRaises(ReviewError): decide(self.root,key,'approve','Anna','',crm)
        self.assertEqual(crm.writes,[])

    def test_duplicate_actions_independently_approvable(self):
        a=dict(ACCOUNT,note='Existing note'); b=dict(ACCOUNT,account_id='b',phone='',note='Do not lose this'); c=dict(b,account_id='c')
        rows=self.seed([a,b,c]);crm=FakeCRM([PARENT,a,b,c])
        self.assertEqual(len(rows),2)
        for row in rows: decide(self.root,row['id'],'approve','Anna','Same facility confirmed',crm)
        self.assertTrue(crm.accounts['b']['note'].startswith('Do not lose this\n'))
        self.assertEqual(crm.accounts['b']['duplicate_of_account'],'a')
        self.assertEqual(crm.accounts['c']['status'],'Inactive')

    def test_ui_is_read_only_until_post_with_csrf(self):
        a=dict(ACCOUNT,name='Old name');key=self.seed([a])[0]['id'];crm=FakeCRM([PARENT,a])
        app=create_app(self.root,crm=crm);app.testing=True;client=app.test_client()
        response=client.get('/')
        self.assertEqual(response.status_code,200)
        self.assertIn(b'Approve and apply',response.data)
        self.assertNotIn(b'name="reviewer"',response.data)
        self.assertEqual(crm.writes,[])
        self.assertEqual(client.post('/decision/'+key,data={'choice':'approve','reviewer':'Anna'}).status_code,400)
        with client.session_transaction() as sess: csrf=sess['csrf']
        client.post('/decision/'+key,data={'choice':'reject','csrf':csrf})
        with connect(self.root) as db:
            self.assertEqual(db.execute('SELECT decision FROM proposals WHERE id=?',(key,)).fetchone()[0],'pending')
        response=client.post('/decision/'+key,data={'choice':'reject','reason':'Not convinced','csrf':csrf},follow_redirects=True)
        self.assertEqual(response.status_code,200);self.assertEqual(crm.writes,[])

    def test_ui_approval_without_name_or_reason(self):
        a=dict(ACCOUNT,name='Old name');key=self.seed([a])[0]['id'];crm=FakeCRM([PARENT,a])
        client=create_app(self.root,crm=crm).test_client()
        client.get('/')
        with client.session_transaction() as sess: csrf=sess['csrf']
        response=client.post('/decision/'+key,data={'choice':'approve','csrf':csrf},follow_redirects=True)
        self.assertEqual(response.status_code,200)
        with connect(self.root) as db:
            row=db.execute('SELECT reviewer,decision,execution FROM proposals WHERE id=?',(key,)).fetchone()
            self.assertEqual(tuple(row),('Local reviewer','approved','applied'))

    def test_host_header_rejected(self):
        self.seed([ACCOUNT]);client=create_app(self.root).test_client()
        self.assertEqual(client.get('/',headers={'Host':'evil.example'}).status_code,400)

    def test_refresh_after_applied_does_not_reopen(self):
        a=dict(ACCOUNT,name='Old name');key=self.seed([a])[0]['id'];crm=FakeCRM([PARENT,a])
        decide(self.root,key,'approve','Anna','',crm)
        sync(self.root)
        with connect(self.root) as db:
            self.assertEqual(db.execute('SELECT decision FROM proposals WHERE id=?',(key,)).fetchone()[0],'approved')


if __name__=='__main__': unittest.main()
