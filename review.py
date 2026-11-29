"""Durable local review queue and approval-gated CRM writes."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3

import requests
from collector import BASE, now, session
from matcher import candidate, finance_route, load_snapshot, match_all


class ReviewError(Exception):
    pass


@contextmanager
def locked(root):
    with (root / 'review.lock').open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReviewError('Another review or refresh is running. Try again shortly.')
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def connect(root):
    db = sqlite3.connect(root / 'bellhaven.sqlite3', timeout=15)
    db.row_factory = sqlite3.Row
    db.executescript('''
      CREATE TABLE IF NOT EXISTS proposals (
        id TEXT PRIMARY KEY, subject TEXT NOT NULL, run_id TEXT NOT NULL,
        finding_json TEXT NOT NULL, action_json TEXT, expected_json TEXT NOT NULL,
        current INTEGER NOT NULL DEFAULT 1, decision TEXT NOT NULL DEFAULT 'pending',
        reviewer TEXT, reason TEXT, decided_at TEXT, execution TEXT NOT NULL DEFAULT 'waiting',
        error TEXT, result_id TEXT);
      CREATE TABLE IF NOT EXISTS write_steps (
        proposal_id TEXT NOT NULL, step TEXT NOT NULL, method TEXT NOT NULL,
        account_id TEXT, payload_json TEXT NOT NULL, before_json TEXT,
        state TEXT NOT NULL, result_id TEXT, verified_at TEXT,
        PRIMARY KEY(proposal_id, step));
    ''')
    try:
        with db:
            yield db
    finally:
        db.close()


def semantic_action(action):
    if not action: return None
    result = dict(action)
    if 'changes' in result:
        result['changes'] = {c['field']: c['after'] for c in result['changes']}
    return result


def sync(root):
    """Read-only CRM operation: local queue update; decided proposals never reopen."""
    with locked(root):
        run_id, data = load_snapshot(root)
        findings = match_all(data['location'], data['account'], data['contact'])
        expected = {a['account_id']: a for a in data['account']}
        with connect(root) as db:
            db.execute('UPDATE proposals SET current=0')
            for f in findings:
                for action in f['actions'] or [None]:
                    identity = {'subject': f['subject'], 'action': semantic_action(action)}
                    if not action: identity['classification'] = f['classification']
                    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
                    relevant = set()
                    if f.get('selected_account_id'): relevant.add(f['selected_account_id'])
                    if action:
                        target = action.get('account_id', action.get('old_account_id'))
                        if target: relevant.add(target)
                        fields = action.get('create_fields', action.get('fields', {}))
                        if fields.get('parent_id'): relevant.add(fields['parent_id'])
                        for c in action.get('changes', []):
                            if c['field'] in ('parent_id', 'duplicate_of_account') and c['after']: relevant.add(c['after'])
                    snapshots = {k: expected[k] for k in relevant if k in expected}
                    row = db.execute('SELECT decision FROM proposals WHERE id=?', (key,)).fetchone()
                    if row:
                        db.execute('UPDATE proposals SET current=1 WHERE id=?', (key,))
                        if row['decision'] == 'pending':
                            db.execute('UPDATE proposals SET run_id=?,finding_json=?,action_json=?,expected_json=? WHERE id=?',
                                (run_id, json.dumps(f), json.dumps(action) if action else None, json.dumps(snapshots), key))
                    else:
                        decision = 'no_change' if f['classification'] == 'Confident match' else 'pending'
                        db.execute('INSERT INTO proposals(id,subject,run_id,finding_json,action_json,expected_json,decision) VALUES (?,?,?,?,?,?,?)',
                            (key, f['subject'], run_id, json.dumps(f), json.dumps(action) if action else None, json.dumps(snapshots), decision))
        return run_id


def business(record):
    return {k: v for k, v in record.items() if not k.startswith('_') and k not in ('updated_at', 'parent_name')}


def append_note(existing, text):
    return (existing.rstrip() + '\n' if existing else '') + text


class CRM:
    def __init__(self, token):
        if not token: raise ReviewError('Start the app with a CRM token to enable approval and writes.')
        self.client = session(token)
        self.writer = requests.Session()
        self.writer.headers['Authorization'] = f'Bearer {token}'

    def request(self, method, path, payload=None):
        try:
            client = self.client if method == 'GET' else self.writer
            r = client.request(method, BASE + '/api/v1' + path, json=payload,
                                    timeout=(10, 25), allow_redirects=False)
        except requests.RequestException:
            raise ReviewError('CRM connection failed. A write may have succeeded; use Check / resume to reconcile it.')
        if r.status_code not in (200, 201):
            raise ReviewError(f'CRM returned HTTP {r.status_code}. No automatic write retry was made.')
        try:
            return r.json()
        except ValueError:
            raise ReviewError('CRM returned an unreadable response. Check / resume before retrying.')

    def get(self, account_id):
        value = self.request('GET', '/accounts/' + account_id)
        result = value.get('data', value)
        if not isinstance(result, dict) or result.get('account_id') != account_id:
            raise ReviewError('Unexpected CRM account response.')
        return result

    def all_accounts(self):
        records, total = [], None
        for page in range(1, 1001):
            value = self.request('GET', f'/accounts?page={page}&page_size=50')
            if total is not None and total != value.get('total'): raise ReviewError('CRM changed while checking accounts. Try again.')
            total = value.get('total')
            rows = value.get('data')
            if not isinstance(total, int) or not isinstance(rows, list): raise ReviewError('Invalid CRM pagination.')
            records.extend(rows)
            if len({r['account_id'] for r in records}) != len(records): raise ReviewError('Repeated CRM records during checking.')
            if len(records) == total: return records
            if not rows or len(records) > total: break
        raise ReviewError('Could not read the full CRM account list.')

    def create(self, fields): return self.request('POST', '/accounts', fields)
    def patch(self, account_id, fields): return self.request('PATCH', '/accounts/' + account_id, fields)


def record_step(db, key, step, method, target, payload, before=None):
    db.execute('INSERT OR IGNORE INTO write_steps VALUES (?,?,?,?,?,?,?,?,?)',
        (key, step, method, target, json.dumps(payload), json.dumps(before) if before else None, 'prepared', None, None))
    db.commit()
    return db.execute('SELECT * FROM write_steps WHERE proposal_id=? AND step=?', (key, step)).fetchone()


def mark_step(db, key, step, state, result_id=None):
    db.execute('UPDATE write_steps SET state=?,result_id=?,verified_at=? WHERE proposal_id=? AND step=?',
        (state, result_id, now() if state == 'verified' else None, key, step))
    db.commit()


def verify_patch(current, before, payload):
    wanted = dict(business(before), **payload)
    if business(current) != wanted:
        raise ReviewError('CRM result differs from the approved fields or an unrelated field changed. Inspect before continuing.')


def patch_step(db, crm, key, step, target, payload, before):
    row = record_step(db, key, step, 'PATCH', target, payload, before)
    saved = json.loads(row['payload_json']); baseline = json.loads(row['before_json'])
    current = crm.get(target)
    if business(current) == dict(business(baseline), **saved):
        mark_step(db, key, step, 'verified', target); return target
    if row['state'] == 'verified': raise ReviewError('A previously verified account has changed. Inspect the CRM.')
    if business(current) != business(baseline): raise ReviewError('CRM account changed since review. No further writes made.')
    # Recheck SOP even when resuming a saved plan.
    if 'parent_id' in saved and saved['parent_id'] != current.get('parent_id') and finance_route(current) != 'reparent':
        raise ReviewError('Billing SOP prevents direct re-parenting. Refresh and review a new proposal.')
    mark_step(db, key, step, 'sent')  # Persist intent before sending; survives process interruption.
    crm.patch(target, saved)
    verify_patch(crm.get(target), baseline, saved)
    mark_step(db, key, step, 'verified', target)
    return target


def create_step(db, crm, key, fields, finding, exclude_ids=()):
    marker = f'[bellhaven-review:{key}]'
    payload = dict(fields, note=append_note(fields.get('note', ''), marker))
    row = record_step(db, key, 'create', 'POST', None, payload)
    payload = json.loads(row['payload_json'])
    accounts = crm.all_accounts()
    matches = [a for a in accounts if marker in (a.get('note') or '')]
    if len(matches) > 1: raise ReviewError('Multiple accounts have the creation marker. Inspect manually; no new account created.')
    if matches:
        account_id = matches[0]['account_id']
    elif row['state'] != 'prepared':
        raise ReviewError('Previous creation has an uncertain outcome and no matching marker is visible. Do not retry POST; inspect the CRM manually.')
    else:
        for a in accounts:
            if a['account_id'] in exclude_ids: continue
            c = candidate(finding['location'], a, [])
            if c and (c['eligible'] or c['uncertain'] or (c['historical'] and c['full_address'])):
                raise ReviewError('A possible existing account is now present. Refresh and review before creating another.')
        mark_step(db, key, 'create', 'sent')
        result = crm.create(payload)
        record = result.get('data', result)
        account_id = record.get('account_id') if isinstance(record, dict) else None
        if not account_id: raise ReviewError('Create response has no account ID. Check / resume will search for its marker.')
        mark_step(db, key, 'create', 'sent', account_id)
    current = crm.get(account_id)
    if any(current.get(k) != v for k, v in payload.items()): raise ReviewError('Created account does not match approved values.')
    if current.get('lifetime_revenue', 0) != 0 or current.get('outstanding_ar', 0) != 0:
        raise ReviewError('New account unexpectedly has financial balances. Inspect before linking.')
    mark_step(db, key, 'create', 'verified', account_id)
    return account_id


def apply_approved(db, crm, row):
    if row['decision'] != 'approved': raise ReviewError('Only approved proposals may write to the CRM.')
    key = row['id']; action = json.loads(row['action_json']); finding = json.loads(row['finding_json'])
    expected = json.loads(row['expected_json'])
    # Revalidate every evidence-bearing account, allowing only our already-sent patches.
    steps = db.execute('SELECT * FROM write_steps WHERE proposal_id=?', (key,)).fetchall()
    for account_id, baseline in expected.items():
        allowed = [business(baseline)]
        for step in steps:
            if step['method'] == 'PATCH' and step['account_id'] == account_id:
                allowed.append(dict(business(baseline), **json.loads(step['payload_json'])))
        if business(crm.get(account_id)) not in allowed:
            raise ReviewError('CRM data changed since this proposal was reviewed. Refresh the snapshot before any further writes.')
    kind = action['type']
    if kind == 'create':
        return create_step(db, crm, key, action['fields'], finding)
    if kind == 'chow':
        old_id = action['old_account_id']; baseline = expected[old_id]
        if finance_route(crm.get(old_id)) != 'chow': raise ReviewError('Billing conditions changed; refresh and review the ownership action again.')
        new_id = create_step(db, crm, key, action['create_fields'], finding, exclude_ids=[old_id])
        patch_step(db, crm, key, 'link_old', old_id, {'chow_current_account': new_id}, baseline)
        return new_id
    if kind not in ('update', 'possible_duplicate', 'flag_review'): raise ReviewError('Unsupported action type.')
    target = action['account_id']; baseline = expected[target]
    payload = {c['field']: c['after'] for c in action['changes']}
    for c in action['changes']:
        if baseline.get(c['field'], '') != c['before']: raise ReviewError('Proposal baseline is inconsistent.')
    if kind == 'possible_duplicate':
        if baseline.get('lifetime_revenue') != 0 or baseline.get('outstanding_ar') != 0:
            raise ReviewError('Duplicate has financial history; manual review is required.')
        survivor = crm.get(payload['duplicate_of_account'])
        if survivor.get('status') != 'Active' or survivor.get('duplicate_of_account') or survivor.get('chow_current_account'):
            raise ReviewError('Surviving account is no longer a current active account.')
    note = action.get('proposed_note')
    if note:
        if kind == 'possible_duplicate':
            note = f'Duplicate of {payload["duplicate_of_account"]}; reviewed against {finding["location"]["source_url"]}. '
            note += row['reason'] or 'Confirmed by reviewer.'
        payload['note'] = append_note(baseline.get('note', ''), note)
    return patch_step(db, crm, key, 'update', target, payload, baseline)


def decide(root, key, choice, reviewer, reason, crm=None):
    if choice not in ('approve', 'reject', 'defer', 'resume'): raise ReviewError('Unknown review decision.')
    if not reviewer.strip(): raise ReviewError('Enter your name before saving a decision.')
    if choice in ('reject', 'defer') and not reason.strip(): raise ReviewError('Add a short reason for this decision.')
    with locked(root), connect(root) as db:
        row = db.execute('SELECT * FROM proposals WHERE id=?', (key,)).fetchone()
        if not row: raise ReviewError('Proposal not found.')
        if choice == 'resume':
            if row['decision'] != 'approved' or row['execution'] == 'applied': raise ReviewError('No unfinished approved write to resume.')
        else:
            if row['decision'] != 'pending' or not row['current']: raise ReviewError('Proposal already decided or superseded.')
            if choice == 'approve' and (not row['action_json'] or crm is None): raise ReviewError('This item cannot be applied.')
            if choice == 'approve':
                latest, _ = load_snapshot(root)
                if latest != row['run_id']: raise ReviewError('A newer scan exists. Refresh the queue before approval.')
            decision = {'approve': 'approved', 'reject': 'rejected', 'defer': 'deferred'}[choice]
            db.execute('UPDATE proposals SET decision=?,reviewer=?,reason=?,decided_at=? WHERE id=?',
                       (decision, reviewer.strip(), reason.strip(), now(), key))
            db.commit()
        if choice not in ('approve', 'resume'): return
        if crm is None: raise ReviewError('A CRM connection is required.')
        db.execute("UPDATE proposals SET execution='applying',error=NULL WHERE id=?", (key,)); db.commit()
        row = db.execute('SELECT * FROM proposals WHERE id=?', (key,)).fetchone()
        try:
            result = apply_approved(db, crm, row)
            db.execute("UPDATE proposals SET execution='applied',result_id=?,error=NULL WHERE id=?", (result, key))
            db.commit()
        except Exception as exc:
            db.execute("UPDATE proposals SET execution='blocked',error=? WHERE id=?", (str(exc), key)); db.commit()
            raise
