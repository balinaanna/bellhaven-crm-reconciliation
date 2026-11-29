"""Local review app. Run python3 app.py; token is kept in server memory only."""
import argparse
from datetime import datetime
from zoneinfo import ZoneInfo
import getpass
import json
import os
from pathlib import Path
import secrets
from urllib.parse import quote

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from collector import BASE, DEFAULT_DATA
from review import CRM, ReviewError, connect, decide, sync

LABELS = {'parent_id': 'Parent company', 'name': 'Facility name', 'billing_zip': 'Billing ZIP',
          'billing_street': 'Street address', 'billing_city': 'City', 'billing_state': 'State',
          'care_type': 'Care type', 'status': 'Status', 'duplicate_of_account': 'Duplicate of',
          'phone': 'Phone', 'chow_current_account': 'Current account after ownership change'}
ACTION_NAMES = {'update': 'Correct account', 'create': 'Create account', 'chow': 'Create account and preserve billing history',
                'possible_duplicate': 'Mark duplicate', 'flag_review': 'Flag for investigation'}


def create_app(root=DEFAULT_DATA, token=None, crm=None):
    app = Flask(__name__)
    app.config.update(SECRET_KEY=secrets.token_hex(32), TRUSTED_HOSTS=['127.0.0.1', 'localhost'],
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Strict', MAX_CONTENT_LENGTH=16384)
    app.config['DATA_ROOT'] = Path(root)
    client = crm or (CRM(token) if token else None)

    @app.template_filter('local_time')
    def local_time(value):
        try:
            stamp = datetime.fromisoformat(value) if len(value) > 4 and value[4] == '-' else datetime.strptime(value[:16], '%Y%m%dT%H%M%SZ').replace(tzinfo=ZoneInfo('UTC'))
            return stamp.astimezone(ZoneInfo('America/Vancouver')).strftime('%b %d, %Y · %I:%M %p %Z')
        except (ValueError, TypeError):
            return value

    @app.before_request
    def protect():
        if 'csrf' not in session: session['csrf'] = secrets.token_hex(24)
        if request.method == 'POST' and not secrets.compare_digest(request.form.get('csrf', ''), session['csrf']):
            abort(400, 'Invalid form token. Reload and try again.')

    @app.after_request
    def headers(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Content-Security-Policy'] = "default-src 'self'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    def records():
        with connect(Path(root)) as db:
            rows = [dict(r) for r in db.execute('SELECT * FROM proposals ORDER BY rowid')]
            names = {}
            for row in db.execute("SELECT data_json FROM observations WHERE kind='account'"):
                a = json.loads(row[0]); names[a['account_id']] = a['name']
        for r in rows:
            r['finding'] = json.loads(r['finding_json'])
            r['action'] = json.loads(r['action_json']) if r['action_json'] else None
            r['expected'] = json.loads(r['expected_json'])
            r['title'] = r['finding']['title']
            r['action_label'] = ACTION_NAMES.get(r['action']['type'], '') if r['action'] else 'Review evidence'
            if r['action'] and r['action']['type'] == 'update':
                fields = [c['field'] for c in r['action']['changes']]
                r['action_label'] = 'Update CRM ' + ', '.join(LABELS.get(k, k).lower() for k in fields)
        return rows, names

    @app.get('/')
    def index():
        rows, names = records()
        groups = {
            'queue': [r for r in rows if r['current'] and r['decision'] == 'pending' and r['action']],
            'investigate': [r for r in rows if r['current'] and r['decision'] == 'pending' and not r['action']],
            'history': [r for r in rows if r['decision'] not in ('pending', 'no_change')],
            'matched': [r for r in rows if r['current'] and r['decision'] == 'no_change']}
        tab = request.args.get('tab', 'queue')
        if tab not in groups: tab = 'queue'
        items = groups[tab]
        selected = next((r for r in items if r['id'] == request.args.get('id')), items[0] if items else None)
        changes = []; target = None; survivor = None; duplicate_reason = ""
        if selected and selected['action']:
            a = selected['action']; target_id = a.get('account_id', a.get('old_account_id', selected['finding']['selected_account_id']))
            target = selected['expected'].get(target_id)
            if a['type'] == 'possible_duplicate':
                survivor_id = next(c['after'] for c in a['changes'] if c['field'] == 'duplicate_of_account')
                survivor = selected['expected'][survivor_id]
                match = next(c for c in selected['finding']['candidates'] if c['account']['account_id'] == survivor_id)
                signals = [label for flag, label in zip(match['rank'], ['administrator', 'phone', 'name']) if flag]
                duplicate_reason = 'Same address and care type; the account proposed to keep has stronger website agreement on ' + ', '.join(signals) + '.'
            changes = a.get('changes', [])[:]
            for k, v in a.get('fields', a.get('create_fields', {})).items():
                changes.append({'field': k, 'before': 'New account', 'after': v})
            if a['type'] == 'chow': changes.append({'field': 'chow_current_account', 'before': target.get('chow_current_account') or 'Not linked', 'after': 'ID of the new account'})
        def basis(field):
            if field == 'parent_id': return 'Proposed from inclusion on the Bellhaven website; parent ID comes from CRM.'
            if field in ('status', 'duplicate_of_account'): return 'Review decision based on the evidence below; not a website field.'
            if field == 'chow_current_account': return 'Billing SOP: link the preserved account to the new CRM account.'
            if field == 'billing_zip': return 'Website physical-address ZIP. Confirm it also applies to billing.'
            if field == 'care_type': return 'Website care offerings, mapped to CRM terminology.'
            if field in ('billing_street', 'billing_city', 'billing_state'): return 'Website physical address, proposed for the new CRM account.'
            return 'Bellhaven community website page.'

        def display(field, value):
            if field == 'parent_id': return names.get(value, value or 'No parent')
            if field == 'duplicate_of_account': return names.get(value, value or 'Not linked')
            return value if value not in ('', None) else 'Not set'
        return render_template('review.html', rows=items, selected=selected, tab=tab,
            counts={k:len(v) for k,v in groups.items()}, changes=changes, target=target,
            labels=LABELS, display=display, basis=basis, survivor=survivor, duplicate_reason=duplicate_reason, writes_enabled=client is not None,
            reviewer=session.get('reviewer',''), names=names)

    @app.post('/refresh')
    def refresh():
        try:
            sync(Path(root)); flash('Queue refreshed from the latest saved scan. Previous decisions are retained.', 'success')
        except Exception as exc: flash(str(exc), 'error')
        return redirect(url_for('index'))

    @app.post('/decision/<key>')
    def decision(key):
        reviewer = request.form.get('reviewer','').strip(); session['reviewer'] = reviewer
        choice = request.form.get('choice', '')
        tab = request.form.get('tab','queue')
        try:
            decide(Path(root), key, choice, reviewer, request.form.get('reason',''), client)
            flash({'approve': 'Approved change verified in CRM.', 'reject': 'Rejected. This proposal will not reopen on an unchanged scan.',
                   'defer': 'Investigation saved. This item stays in history.', 'resume': 'Approved change verified in CRM.'}[choice], 'success')
            if choice in ('approve','resume'): return redirect(url_for('index', tab='history', id=key))
        except Exception as exc:
            flash(str(exc), 'error')
            # Approved failures live in history, not back in the undecided queue.
            with connect(Path(root)) as db:
                row = db.execute('SELECT decision FROM proposals WHERE id=?',(key,)).fetchone()
            if row and row['decision'] == 'approved': tab = 'history'
            return redirect(url_for('index', tab=tab, id=key))
        return redirect(url_for('index', tab=tab))

    @app.get('/crm/<account_id>')
    def crm_link(account_id):
        if not token: abort(404)
        # Only redirects on a deliberate click; token is never embedded in HTML or logs.
        return redirect(BASE + '/crm/' + quote(token, safe='') + '/accounts/' + quote(account_id, safe=''))

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=DEFAULT_DATA)
    parser.add_argument('--read-only', action='store_true')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--refresh-only', action='store_true', help='Refresh the local queue and exit; no API writes')
    args = parser.parse_args()
    sync(args.data_dir)
    if args.refresh_only: print('Queue refreshed. No CRM writes.'); return
    token = None if args.read_only else (os.environ.get('BELLHAVEN_API_TOKEN') or getpass.getpass('CRM API token (hidden): ')).strip()
    app = create_app(args.data_dir, token)
    app.run(host='127.0.0.1', port=args.port, debug=False, threaded=False)


if __name__ == '__main__': main()
