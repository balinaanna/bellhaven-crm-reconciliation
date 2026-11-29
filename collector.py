"""Read-only Bellhaven collection. Run: python3 collector.py"""
import argparse
from collections import deque
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urljoin, urlsplit
import uuid

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE = 'https://analyst-assessment-production.up.railway.app'
DEFAULT_DATA = Path(__file__).resolve().parent / 'data'


def now():
    return datetime.now(timezone.utc).isoformat()


def session(token=None):
    s = requests.Session()
    retries = Retry(total=3, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504], allowed_methods={'GET'})
    s.mount('https://', HTTPAdapter(max_retries=retries))
    if token:
        s.headers['Authorization'] = f'Bearer {token}'
    return s


def get(client, path):
    # Fixed origin and no redirects: credentials cannot follow an external redirect.
    response = client.get(BASE + path, timeout=(10, 30), allow_redirects=False)
    if response.status_code != 200:
        raise ValueError(f'GET {path}: HTTP {response.status_code}')
    return response


def init_db(root):
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / 'bellhaven.sqlite3')
    db.execute('PRAGMA foreign_keys = ON')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
            status TEXT NOT NULL, summary_json TEXT, error TEXT);
        CREATE TABLE IF NOT EXISTS sources (
            id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
            url TEXT NOT NULL, captured_at TEXT NOT NULL, file_path TEXT NOT NULL,
            sha256 TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS observations (
            run_id TEXT NOT NULL REFERENCES runs(id), kind TEXT NOT NULL,
            record_id TEXT NOT NULL, source_id INTEGER NOT NULL REFERENCES sources(id),
            data_json TEXT NOT NULL, PRIMARY KEY(run_id, kind, record_id));
    ''')
    return db


class Archive:
    def __init__(self, db, root, run_id):
        self.db, self.root, self.run_id = db, root, run_id
        self.folder = root / 'snapshots' / run_id
        self.folder.mkdir(parents=True)

    def save(self, path, content, extension):
        digest = hashlib.sha256(content).hexdigest()
        name = hashlib.sha256(path.encode()).hexdigest()[:16] + extension
        dest = self.folder / name
        dest.write_bytes(content)
        cur = self.db.execute('INSERT INTO sources(run_id,url,captured_at,file_path,sha256) VALUES (?,?,?,?,?)',
                              (self.run_id, BASE + path, now(), str(dest.relative_to(self.root)), digest))
        self.db.commit()
        return cur.lastrowid


def parse_location(html, url):
    soup = BeautifulSoup(html, 'html.parser')
    heading = soup.select_one('h1')
    fields = {dt.get_text(' ', strip=True): dt.find_next_sibling('dd') for dt in soup.select('dl.detail dt')}
    if not heading or not fields.get('Address') or not fields.get('Care Offerings'):
        raise ValueError(f'Missing location fields: {url}')
    address = list(fields['Address'].stripped_strings)
    if len(address) != 2:
        raise ValueError(f'Unexpected address structure: {url}')
    match = re.fullmatch(r'(.+),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)', address[1])
    if not match:
        raise ValueError(f'Invalid city/state/ZIP: {url}')
    care = [x.get_text(' ', strip=True) for x in fields['Care Offerings'].select('.badge')]
    if not care:
        raise ValueError(f'Missing care offerings: {url}')
    return dict(source_url=url, name=heading.get_text(' ', strip=True), street=address[0],
                city=match[1], state=match[2], zip=match[3], care_offerings=care,
                administrator=fields['Administrator'].get_text(' ', strip=True) if fields.get('Administrator') else '',
                phone=fields['Phone'].get_text(' ', strip=True) if fields.get('Phone') else '')


def crawl(client, archive):
    queue, seen = deque(['/', '/about', '/communities']), set()
    locations, directory_links = {}, set()
    declared_counts, page_numbers, page_totals = set(), set(), set()
    while queue:
        path = queue.popleft()
        if path in seen:
            continue
        if len(seen) >= 200:
            raise ValueError('Website crawl exceeded 200 pages; inspect pagination')
        seen.add(path)
        response = get(client, path)
        source_id = archive.save(path, response.content, '.html')
        soup = BeautifulSoup(response.content, 'html.parser')
        is_directory = urlsplit(path).path == '/communities'
        if is_directory:
            count = re.search(r'Page (\d+) of (\d+)\s*·\s*(\d+) communities listed', soup.get_text(' ', strip=True))
            if not count:
                raise ValueError('Directory count/pagination could not be validated')
            page_numbers.add(int(count[1])); page_totals.add(int(count[2])); declared_counts.add(int(count[3]))
        if urlsplit(path).path.startswith('/communities/'):
            location = parse_location(response.content, BASE + path)
            locations[path] = (location, source_id)
        for anchor in soup.select('a[href]'):
            parts = urlsplit(urljoin(BASE + path, anchor['href']))
            if parts.netloc != urlsplit(BASE).netloc or parts.scheme != 'https':
                continue
            if parts.path != '/communities' and not parts.path.startswith('/communities/'):
                continue
            target = parts.path + ('?' + parts.query if parts.query else '')
            if is_directory and parts.path.startswith('/communities/'):
                directory_links.add(target)
            if target not in seen:
                queue.append(target)
    if len(declared_counts) != 1 or len(page_totals) != 1:
        raise ValueError('Inconsistent directory counts')
    if page_numbers != set(range(1, next(iter(page_totals)) + 1)):
        raise ValueError('Incomplete directory pagination')
    if len(directory_links) != next(iter(declared_counts)) or not directory_links.issubset(locations):
        raise ValueError('Directory count differs from collected detail pages')
    if not locations:
        raise ValueError('No locations collected')
    return locations, {'website_pages': len(seen), 'directory_locations': len(directory_links),
                       'additional_locations': [locations[p][0]['name'] for p in sorted(set(locations) - directory_links)]}


def collect_api(client, archive, resource):
    records, expected = {}, None
    for page in range(1, 1001):
        path = f'/api/v1/{resource}?page={page}&page_size=50'
        response = get(client, path)
        source_id = archive.save(path, response.content, '.json')
        payload = response.json()
        total = payload.get('total')
        if not isinstance(total, int) or not isinstance(payload.get('data'), list) or payload.get('page') != page:
            raise ValueError(f'Invalid {resource} pagination response')
        if expected is not None and total != expected:
            raise ValueError(f'{resource} changed during pagination; rerun collection')
        expected = total
        for record in payload['data']:
            key = record.get('account_id' if resource == 'accounts' else 'contact_id')
            if not key or key in records:
                raise ValueError(f'Missing or repeated {resource} ID')
            records[key] = (record, source_id)
        if len(records) == expected:
            return records
        if not payload['data'] or len(records) > expected:
            raise ValueError(f'Incomplete {resource} pagination')
    raise ValueError(f'{resource} pagination exceeded limit')


def quality_issues(accounts, contacts):
    issues = []
    for key, (a, _) in accounts.items():
        parent = a.get('parent_id')
        if parent and parent not in accounts:
            issues.append({'account_id': key, 'issue': 'Parent ID not present in account snapshot', 'parent_id': parent})
        for field in ['lifetime_revenue', 'outstanding_ar']:
            value = a.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                issues.append({'account_id': key, 'issue': f'Invalid or missing {field}; block future ownership writes'})
    for key, (contact, _) in contacts.items():
        if contact.get('account_id') not in accounts:
            issues.append({'contact_id': key, 'issue': 'Contact account missing from snapshot'})
    return issues


def collect(root, token):
    db = init_db(root)
    run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    db.execute('INSERT INTO runs(id,started_at,status) VALUES (?,?,?)', (run_id, now(), 'running'))
    db.commit()
    archive = Archive(db, root, run_id)
    public, crm = session(), session(token)
    try:
        locations, summary = crawl(public, archive)
        accounts = collect_api(crm, archive, 'accounts')
        contacts = collect_api(crm, archive, 'contacts')
        issues = quality_issues(accounts, contacts)
        summary.update(run_id=run_id, locations=len(locations), accounts=len(accounts), contacts=len(contacts),
                       complete=True, quality_issues=issues, crm_writes=0)
        # Publish parsed observations only when every collection succeeds.
        with db:
            for kind, records in [('location', locations), ('account', accounts), ('contact', contacts)]:
                for key, (record, source_id) in records.items():
                    db.execute('INSERT INTO observations VALUES (?,?,?,?,?)',
                               (run_id, kind, key, source_id, json.dumps(record, ensure_ascii=False)))
            db.execute('UPDATE runs SET finished_at=?,status=?,summary_json=? WHERE id=?',
                       (now(), 'complete', json.dumps(summary), run_id))
        (archive.folder / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
        return summary
    except Exception as exc:
        with db:
            db.execute('UPDATE runs SET finished_at=?,status=?,error=? WHERE id=?', (now(), 'failed', str(exc), run_id))
        raise
    finally:
        public.close(); crm.close(); db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=DEFAULT_DATA)
    args = parser.parse_args()
    token = os.environ.get('BELLHAVEN_API_TOKEN') or getpass.getpass('CRM API token (hidden): ')
    if not token.strip():
        parser.error('API token is required')
    try:
        summary = collect(args.data_dir.resolve(), token.strip())
    except Exception as exc:
        raise SystemExit(f'Collection failed; no CRM writes performed. {exc}')
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
