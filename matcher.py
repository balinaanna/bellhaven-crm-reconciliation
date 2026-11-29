"""Explainable, offline matching against a complete collector snapshot. No API writes."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import html
import json
import math
from pathlib import Path
import re
import sqlite3
import unicodedata
from difflib import SequenceMatcher

from collector import DEFAULT_DATA

RULE_VERSION = '2'
CARE = {'Assisted Living': 'Assisted Living', 'Memory Support': 'Memory Care',
        'Short-Term Rehabilitation & Nursing': 'Skilled Nursing', 'Independent Living': 'Independent Living'}
WORDS = {'street': 'st', 'road': 'rd', 'avenue': 'ave', 'lane': 'ln', 'drive': 'dr',
         'boulevard': 'blvd', 'court': 'ct', 'north': 'n', 'south': 's', 'east': 'e',
         'west': 'w', 'northwest': 'nw', 'northeast': 'ne', 'southwest': 'sw', 'southeast': 'se'}


def norm(value):
    value = unicodedata.normalize('NFKD', value or '').casefold()
    return ' '.join(re.findall(r'[a-z0-9]+', value))


def street(value):
    # Keep house/unit numbers and ambiguous abbreviations (e.g. Pk) intact.
    return ' '.join(WORDS.get(w, w) for w in norm(value).split())


def phone(value):
    digits = re.sub(r'\D', '', value or '')
    return digits[1:] if len(digits) == 11 and digits.startswith('1') else digits


def equal(a, b, normalize=norm):
    return bool(normalize(a)) and normalize(a) == normalize(b)


def finance_route(account):
    values = [account.get(k) for k in ('lifetime_revenue', 'outstanding_ar')]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 for v in values):
        return 'blocked'
    return 'chow' if all(v > 0 for v in values) else 'reparent'


def candidate(location, account, contacts):
    same_city = equal(location['city'], account.get('billing_city'))
    same_state = equal(location['state'], account.get('billing_state'))
    same_zip = equal(location['zip'][:5], (account.get('billing_zip') or '')[:5])
    same_address = equal(location['street'], account.get('billing_street'), street)
    same_name = equal(location['name'], account.get('name'))
    same_phone = equal(location.get('phone'), account.get('phone'), phone)
    active_contacts = [c for c in contacts if c.get('is_active') is True]
    same_admin = any(equal(location.get('administrator'), c.get('name')) and
                     'administrator' in norm(c.get('title')) for c in active_contacts)
    similarity = SequenceMatcher(None, norm(location['name']), norm(account.get('name'))).ratio()
    # Broad candidate retrieval; narrower eligibility below. Similarity is not a probability.
    if not (same_name or same_phone or same_admin or (same_state and (same_city or same_address))):
        return None
    evidence, conflicts = [], []
    for flag, label in [(same_address, 'Street address agrees after abbreviation normalization'),
                        (same_city and same_state and same_zip, 'City, state and ZIP agree'),
                        (same_name, 'Name agrees'), (same_phone, 'Facility phone agrees'),
                        (same_admin, 'Active administrator contact agrees')]:
        if flag: evidence.append(label)
    for flag, label in [(same_state, 'State differs'), (same_city, 'City differs'),
                        (same_zip, 'ZIP differs'), (same_address, 'Street address differs'),
                        (same_name, 'Name differs')]:
        if not flag: conflicts.append(label)
    if account.get('phone') and location.get('phone') and not same_phone:
        conflicts.append('Facility phone differs')
    care = {CARE[x] for x in location['care_offerings'] if x in CARE}
    care_conflict = bool(account.get('care_type')) and account['care_type'] not in care
    if care_conflict: conflicts.append('Care type needs review')
    protected = bool(account.get('duplicate_of_account') or account.get('chow_current_account'))
    if protected: conflicts.append('Historical/duplicate link already exists; do not reuse as current account')
    full_address = same_address and same_city and same_state and same_zip
    corroborated = same_name or same_phone or same_admin
    po_box = bool(re.match(r'^p\s*o\s+box\b', norm(account.get('billing_street'))))
    zip_correction = same_address and same_city and same_state and not same_zip and same_name and same_phone and same_admin
    eligible = zip_correction or (full_address and (not care_conflict or corroborated)) or (
        same_city and same_state and same_zip and same_name and (same_phone or same_admin))
    uncertain = not eligible and (same_phone or same_admin or (same_state and same_name) or
                                  (same_city and same_state and similarity >= 0.8))
    return dict(account=account, contacts=contacts, evidence=evidence, conflicts=conflicts,
                eligible=bool(eligible and not protected), uncertain=bool(uncertain and not protected),
                historical=protected, full_address=full_address, po_box=po_box,
                rank=[int(same_admin), int(same_phone), int(same_name)],
                zip_correction=zip_correction, address_review=eligible and not full_address and not zip_correction)


def create_fields(location, parent_id):
    fields = dict(name=location['name'], billing_street=location['street'], billing_city=location['city'],
                  billing_state=location['state'], billing_zip=location['zip'], parent_id=parent_id, status='Active')
    mapped = [CARE[x] for x in location['care_offerings'] if x in CARE]
    if len(mapped) == 1: fields['care_type'] = mapped[0]
    fields['phone'] = location.get('phone', '')
    return fields


def change(field, before, after):
    return {'field': field, 'before': before, 'after': after}


def match_all(locations, accounts, contacts):
    parents = [a for a in accounts if a.get('name') == 'Bellhaven Senior Living (Parent Account)' and not a.get('parent_id')]
    if len(parents) != 1 or parents[0].get('status') != 'Active':
        raise ValueError('Expected exactly one active Bellhaven parent; cannot propose ownership changes')
    parent_id = parents[0]['account_id']
    by_account = defaultdict(list)
    for c in contacts: by_account[c['account_id']].append(c)
    findings, covered = [], set()
    for location in sorted(locations, key=lambda x: x['name']):
        candidates = [c for a in accounts if a.get('billing_street')
                      if (c := candidate(location, a, by_account[a['account_id']]))]
        candidates.sort(key=lambda c: (not c['eligible'], not c['uncertain'], [-v for v in c['rank']], c['account']['account_id']))
        eligible = [c for c in candidates if c['eligible']]
        uncertain = [c for c in candidates if c['uncertain']]
        # Do not mislabel ambiguous or preserved accounts as absent from the website.
        covered.update(c['account']['account_id'] for c in candidates if c['eligible'] or c['uncertain'] or (c['historical'] and c['full_address']))
        f = dict(subject=location['source_url'], title=location['name'], location=location,
                 candidates=candidates, selected_account_id=None, actions=[], notes=[])
        mapped = [CARE.get(x) for x in location['care_offerings']]
        if None in mapped or len(mapped) > 1:
            f['notes'].append('Preserve all website care offerings. CRM care_type mapping needs review; do not silently discard or concatenate values.')
        if not eligible:
            historical = [c for c in candidates if c['historical'] and c['full_address']]
            if uncertain or historical:
                f.update(classification='Needs investigation', confidence='Unresolved')
                f['notes'].append('No safe unique current-account match; resolve the conflicting evidence before creating or updating an account.')
            else:
                f.update(classification='New account', confidence='No supported match')
                f['actions'].append(dict(type='create', fields=create_fields(location, parent_id)))
                f['notes'].append('No supported account in the full CRM snapshot. Any displayed alternatives have conflicting identity evidence.')
        else:
            selected = eligible[0]
            if len(eligible) > 1 and selected['rank'] == eligible[1]['rank']:
                f.update(classification='Needs investigation', confidence='Unresolved')
                f['notes'].append('Multiple same-location candidates lack decisive phone, administrator or name evidence. No arbitrary survivor selected.')
            else:
                a = selected['account']; f['selected_account_id'] = a['account_id']
                f['confidence'] = 'High' if any(selected['rank']) else 'Moderate'
                changes = []
                if selected['zip_correction']:
                    changes.append(change('billing_zip', a.get('billing_zip'), location['zip']))
                    f['notes'].append('ZIP differs, but street, city, state, name, phone and active administrator agree. Propose ZIP correction for approval.')
                if a['name'] != location['name']: changes.append(change('name', a['name'], location['name']))
                if 'Care type needs review' in selected['conflicts']:
                    f['notes'].append('CRM care type conflicts with website offerings; confirm the mapping before changing it.')
                if a.get('status') != 'Active':
                    f['notes'].append('Account is not Active; investigate before reactivation.')
                if selected['address_review']:
                    f['notes'].append('Billing address differs from the physical location. Preserve it pending review; a PO box may be intentional.')
                if a.get('parent_id') != parent_id:
                    route = finance_route(a)
                    if route == 'blocked':
                        f['notes'].append('Ownership correction blocked: missing or invalid financial values.')
                    elif route == 'chow':
                        f['actions'].append(dict(type='chow', old_account_id=a['account_id'],
                            create_fields=create_fields(location, parent_id),
                            old_account_patch={'chow_current_account': '<new account ID>'}))
                        f['notes'].append('Revenue history and outstanding AR are positive: preserve every old business field except chow_current_account; create a new account without copying balances.')
                    else:
                        changes.append(change('parent_id', a.get('parent_id', ''), parent_id))
                    if route != 'reparent': changes = []
                else: route = None
                if changes:
                    f['actions'].append(dict(type='update', account_id=a['account_id'], changes=changes))
                for losing in eligible[1:]:
                    other = losing['account']
                    if (other.get('lifetime_revenue') == 0 and other.get('outstanding_ar') == 0
                            and selected['full_address'] and losing['full_address']
                            and other.get('care_type') == a.get('care_type') and route != 'chow'):
                        f['actions'].append(dict(type='possible_duplicate', account_id=other['account_id'],
                            changes=[change('status', other.get('status'), 'Inactive'),
                                     change('duplicate_of_account', other.get('duplicate_of_account', ''), a['account_id'])],
                            proposed_note=f'Possible duplicate of {a["account_id"]}; same normalized location and care type. Survivor has stronger website identity evidence. Confirm before applying.'))
                    else:
                        f['notes'].append(f'Competing account {other["account_id"]} needs manual review; financial history or conflicting evidence prevents a duplicate proposal.')
                f['classification'] = ('Needs investigation' if route == 'blocked' or a.get('status') != 'Active' else
                    'CHOW required' if route == 'chow' else 'Possible duplicates' if len(eligible) > 1 else
                    'Ownership correction' if route == 'reparent' else 'Field correction' if changes else
                    'Matched — review details' if selected['address_review'] or 'Care type needs review' in selected['conflicts'] or len(mapped) > 1 or None in mapped else 'Confident match')
        if f['classification'] == 'Needs investigation':
            f['actions'] = []
        findings.append(f)
    # One current CRM account must not silently serve two website locations.
    used = Counter(f['selected_account_id'] for f in findings if f['selected_account_id'])
    for f in findings:
        if f['selected_account_id'] and used[f['selected_account_id']] > 1:
            f.update(classification='Needs investigation', confidence='Unresolved', actions=[])
            f['notes'].append('The same CRM account was selected for multiple website locations. Resolve before writing.')
    for a in sorted(accounts, key=lambda x: x['name']):
        if a.get('parent_id') != parent_id or a['account_id'] in covered: continue
        note = 'Not found in the complete Bellhaven website crawl. Ownership/operating status is unconfirmed; do not infer closure or a new parent.'
        findings.append(dict(subject=a['account_id'], title=a['name'], location=None, candidates=[],
            selected_account_id=a['account_id'], account=a, classification='Absent from website', confidence='Needs confirmation',
            notes=[note], actions=[dict(type='flag_review', account_id=a['account_id'],
                changes=[change('status', a.get('status'), 'Needs Review')], proposed_note=note)]))
    for f in findings:
        # Excludes scan timestamps. UI decision persistence will use this identity later.
        content = dict(subject=f['subject'], classification=f['classification'], selected=f['selected_account_id'], actions=f['actions'])
        f['proposal_key'] = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    return findings


def load_snapshot(root, run_id=None):
    dbpath = root / 'bellhaven.sqlite3'
    with closing(sqlite3.connect(dbpath.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if run_id:
            run = db.execute("SELECT id,status FROM runs WHERE id=?", (run_id,)).fetchone()
        else:
            run = db.execute("SELECT id,status FROM runs ORDER BY started_at DESC,id DESC LIMIT 1").fetchone()
        if not run or run[1] != 'complete':
            raise ValueError('Latest/requested run is not complete. Collect again or explicitly choose a complete --run-id.')
        data = defaultdict(list)
        for kind, payload, source_id in db.execute('SELECT kind,data_json,source_id FROM observations WHERE run_id=?', (run[0],)):
            record = json.loads(payload); record['_source_id'] = source_id; data[kind].append(record)
    if not data['location'] or not data['account']: raise ValueError('Snapshot has no locations or accounts')
    return run[0], data


def render(report):
    esc = lambda x: html.escape(str(x))
    sections = []
    for f in report['findings']:
        source = f['location']
        website = (f'<p><a href="{esc(source["source_url"])}">Website evidence</a> · {esc(source["street"])} · '
                   f'{esc(source["city"] + ", " + source["state"] + " " + source["zip"])}<br>'
                   f'{esc(", ".join(source["care_offerings"]))} · Administrator: {esc(source.get("administrator"))} · Phone: {esc(source.get("phone"))}</p>') if source else '<p>CRM account under Bellhaven; no supported website location.</p>'
        rows = []
        for c in f['candidates']:
            a = c['account']
            label = 'Selected' if a['account_id'] == f['selected_account_id'] else 'Candidate' if c['eligible'] or c['uncertain'] else 'Not supported'
            rows.append(f'<tr><td>{esc(label)}<br><strong>{esc(a["name"])}</strong><br><code>{esc(a["account_id"])}</code></td>'
                        f'<td>{esc(a.get("billing_street"))}<br>{esc(a.get("billing_city"))}, {esc(a.get("billing_state"))} {esc(a.get("billing_zip"))}<br>{esc(a.get("parent_name") or "No parent")}<br>Revenue: {esc(a.get("lifetime_revenue"))} · AR: {esc(a.get("outstanding_ar"))}</td>'
                        f'<td>{esc("; ".join(c["evidence"]) or "No strong agreement")}<br><em>{esc("; ".join(c["conflicts"]))}</em><br>Contacts: {esc("; ".join(x["name"] + " (" + x.get("title", "") + ")" for x in c["contacts"]) or "None")}</td></tr>')
        actions = ''
        for action in f['actions']:
            changes = action.get('changes', [])
            fields = action.get('create_fields', action.get('fields', {}))
            changes = changes + [change(k, 'New account', v) for k, v in fields.items()]
            if action['type'] == 'chow':
                changes.append(change('Old account: chow_current_account', '', 'New account ID after creation'))
            changes_html = ''.join('<tr><td>' + esc(c['field'].replace('_', ' ')) + '</td><td>' + esc(c['before']) + '</td><td>' + esc(c['after']) + '</td></tr>' for c in changes)
            actions += '<li><strong>' + esc(action['type'].replace('_', ' ').capitalize()) + '</strong>'
            target = action.get('account_id', action.get('old_account_id'))
            if target: actions += '<p>Account: <code>' + esc(target) + '</code></p>'
            actions += '<table><thead><tr><th>Field</th><th>Current</th><th>Proposed</th></tr></thead><tbody>' + changes_html + '</tbody></table>'
            if action.get('proposed_note'): actions += '<p>Note to append: ' + esc(action['proposed_note']) + '</p>'
            actions += '</li>'
        sections.append(f'<section><h2>{esc(f["title"])}</h2><p><strong>{esc(f["classification"])}</strong> · {esc(f["confidence"])}</p>{website}'
            + ('<table><thead><tr><th>CRM record</th><th>Address, parent and billing</th><th>Evidence and conflicts</th></tr></thead><tbody>' + ''.join(rows) + '</tbody></table>' if rows else '')
            + ('<p>CRM ID: ' + esc(f['selected_account_id']) + '</p>' if not source else '')
            + ''.join('<p>' + esc(n) + '</p>' for n in f['notes'])
            + ('<details><summary>Proposed changes — not approved</summary><ul>' + actions + '</ul></details>' if actions else '<p>No executable changes proposed.</p>') + '</section>')
    return '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Bellhaven matching report</title>
<style>body{font:16px/1.6 system-ui,sans-serif;color:#172b37;background:#f5f7f9;margin:0}main{max-width:1150px;margin:auto;padding:32px 24px}h1,h2{line-height:1.25}h2{font-size:21px}section{background:white;padding:24px;margin:24px 0;border:1px solid #d9e0e5;border-radius:8px}table{width:100%;border-collapse:collapse}th,td{text-align:left;vertical-align:top;padding:12px;border-bottom:1px solid #d9e0e5;overflow-wrap:anywhere}th{font-size:14px}td{width:33%}code{font-size:13px}a{color:#075b88}em{color:#72501c;font-style:normal}summary{cursor:pointer;font-weight:600}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:14px}@media(max-width:650px){main{padding:16px}section{padding:16px}table,tbody,tr,td{display:block}thead{display:none}td{width:auto}}</style><main><h1>Bellhaven matching report</h1><p>Read-only findings · No approvals or CRM writes</p>''' + f'<p>Snapshot: {esc(report["run_id"])} · Rules: {esc(report["rule_version"])}</p><p>' + esc(' · '.join(f'{k}: {v}' for k,v in report['summary'].items())) + '</p>' + ''.join(sections) + '</main></html>'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=DEFAULT_DATA)
    parser.add_argument('--run-id')
    args = parser.parse_args()
    run_id, data = load_snapshot(args.data_dir, args.run_id)
    findings = match_all(data['location'], data['account'], data['contact'])
    report = dict(run_id=run_id, rule_version=RULE_VERSION, summary=dict(Counter(f['classification'] for f in findings)), findings=findings)
    folder = args.data_dir / 'reports' / run_id; folder.mkdir(parents=True, exist_ok=True)
    (folder / 'matching.json').write_text(json.dumps(report, indent=2) + '\n')
    (folder / 'matching.html').write_text(render(report))
    print(json.dumps(report['summary'], indent=2)); print(f'Report: {folder / "matching.html"}')


if __name__ == '__main__': main()
