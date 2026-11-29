# Bellhaven CRM reconciliation

Current milestone: read-only collection and matching reports. Review decisions and CRM writes are not implemented yet.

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

## Generate the matching report

```sh
python3 matcher.py
```

This runs offline against the latest complete snapshot and writes `data/reports/<run-id>/matching.html` and `matching.json`. Open the HTML file in a browser to see original website values, candidate CRM records, supporting evidence, conflicts, and before/after proposals. It is a report, not an approval interface. No API token or network access is required.

If the latest collection failed, matching stops. Use `--run-id <complete-run-id>` to explicitly inspect an older snapshot. Every record includes its source ID for tracing back to the saved evidence.

### Matching rules

- Normalize punctuation/case, common street suffixes and directions, ZIP+4, and US phone formatting. Keep house and unit numbers; do not guess ambiguous abbreviations such as Pk.
- Search the entire CRM. Exact names, phone/contact agreement, and local geography retrieve candidates. A name alone never establishes identity.
- A full address match establishes a candidate, supported by name, phone, care type, and active administrator contacts. A different street requires matching name, city/state/ZIP, plus phone or administrator corroboration. Billing addresses are never automatically replaced with physical addresses.
- A ZIP-only mismatch can produce a correction when street, city, state, exact name, facility phone, and active administrator all agree. Without that corroboration it remains unresolved.
- Among multiple eligible candidates, rank administrator agreement, then phone agreement, then exact name. Ties remain unresolved. This ranking is a deterministic heuristic, not a statistical confidence probability.
- Suggest duplicate status/link changes only for same-address, same-care competitors with zero revenue and AR and a stronger surviving candidate. Existing CHOW/duplicate links are respected. All duplicate suggestions still require human confirmation; contacts remain attached to their original accounts at this stage.
- A parent correction with positive revenue AND positive AR produces only a CHOW plan: create the new account and change only the old account's CHOW link. Invalid financial values block the plan. Otherwise propose direct re-parenting. Execution must recheck finances and account state when approval is implemented.
- An absent Bellhaven account gets a proposed Needs Review status and explanatory note, never a guessed parent or closure. Future writes must append notes without overwriting existing notes.
- Inactive records and competing matches require investigation. A single CRM account cannot silently match multiple website locations.
- Care mappings: Memory Support → Memory Care; Short-Term Rehabilitation & Nursing → Skilled Nursing; Assisted Living and Independent Living retain their labels. Multiple offerings remain visible and flagged for review because the API schema does not define how its single care_type field represents combinations. Phone discrepancies are shown as evidence, not silently updated.

Reports have stable proposal keys and are deterministic on the same inputs. Decision persistence, stale-data checks at approval, resumable writes, and daily scheduling belong to the next milestone; stable keys alone do not implement those guarantees.
