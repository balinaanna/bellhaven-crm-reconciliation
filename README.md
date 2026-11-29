# Bellhaven CRM reconciliation

Current milestone: read-only collection. Matching, review UI, and CRM writes are not implemented yet.

## Run locally

Requires Python 3.10 or newer.

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 collector.py
```

Paste the CRM token at the hidden prompt. For unattended collection, supply `BELLHAVEN_API_TOKEN` through the environment. Never commit the token.

The collector uses GET requests only. It follows community links from the homepage, About page, and every directory page, and collects all CRM accounts and contacts through pagination. Original values and care offerings are preserved; no normalization or matching decisions are made at this stage.

## Storage

`data/bellhaven.sqlite3` contains three tables:

- `runs`: collection status, counts, quality issues, and errors.
- `sources`: source URL, capture timestamp, snapshot file path, and SHA-256 hash.
- `observations`: parsed location/account/contact records as JSON, linked to their run and source.

`data/snapshots/<run-id>/` contains raw HTML/API JSON and a scan summary. SQLite uses ordinary columns for identifiers and JSON for source fields to keep this first milestone small. API authorization headers are never stored. The data directory is ignored by Git; retain it between runs.

A run is complete only when all sources have been collected and directory/API pagination checks pass. Failed runs retain their evidence and error, but publish no parsed observations. Future matching must select only complete runs. Historical snapshots are intentional; collecting again never changes the CRM.

Quality issues such as dangling parent IDs are reported, not silently repaired. Collection completeness means all advertised records were fetched; it does not prove the website is factually correct. Website redesigns that break parsing fail visibly. API reads are not transactional, so later write approval must recheck current records.

## Tests

```sh
python3 -m unittest discover -s tests -v
```
