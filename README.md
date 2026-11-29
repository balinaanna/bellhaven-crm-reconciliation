# Bellhaven CRM reconciliation

Current milestone: collection, matching, and a local review app with persistent decisions and approval-gated CRM writes. No live CRM changes have been made during development.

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

`data/snapshots/<run-id>/` contains raw HTML/API JSON and a scan summary. SQLite uses ordinary columns for identifiers and JSON for source fields. The review app adds `proposals` for saved decisions and `write_steps` for resumable API operations. API authorization headers are never stored. The data directory is ignored by Git; retain it between runs.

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

Reports have stable proposal keys and are deterministic on the same inputs. The review app provides decision persistence, stale-data checks at approval, and resumable writes. An example daily cron configuration is included below.

## Review app

```sh
python3 app.py --read-only
```

Open http://127.0.0.1:8765. This mode disables CRM writes; rejection and investigation decisions still save locally. The interface has four views: To review, Investigate, Decision history, and Already matched. Each proposed action has its own decision, including each losing duplicate record.

To enable approved writes, stop the read-only server and run:

```sh
python3 app.py
```

Supply the token at the hidden prompt (or set `BELLHAVEN_API_TOKEN`). The token stays in server memory. Decisions automatically record “Local reviewer”; approval requires a valid local form token. The app binds only to loopback. This is a single-user local tool, not a hosted authenticated service.

**Approve and apply** saves approval, checks current CRM records and billing conditions, executes that specific action, then reads the account back. Only verified changes show as applied. The history links to the CRM browser after success. Rejection requires a reason and never writes to CRM. Investigation decisions save a reason locally without pretending to resolve the evidence.

### Refresh and reruns

`Refresh saved scan` imports the latest saved collection; it does not scrape or fetch the CRM. To fetch current evidence and then refresh the queue:

```sh
python3 collector.py
python3 app.py --refresh-only
```

Action identities exclude scan timestamps and before-values. Unchanged approved, rejected, or deferred items keep their decisions across refreshes and restarts. Pending items receive refreshed evidence; unsupported pending items leave the current queue. Changed proposed outcomes receive a new identity and require a new decision. Never delete the database to rerun: it contains the decision history.

### Failure handling and limits

- Current evidence-bearing CRM accounts must match the reviewed baseline before writing. Direct re-parenting rechecks the billing SOP immediately before PATCH.
- CHOW creates a new account without copying balances, then changes only the old account's `chow_current_account`. Existing notes and all other old business fields are verified unchanged.
- Every write step is saved before transmission. A unique review marker in the new account note allows a lost create response to be reconciled without a second POST. An uncertain create with no marker visible is blocked for manual investigation rather than retried blindly.
- **Check / resume approved change** reconciles saved steps. It can complete an interrupted CHOW link or recognize a PATCH that succeeded despite a lost response. It never approves a pending/rejected proposal.
- Stale baselines block writing. Recovery from external edits that invalidate an existing approval needs manual investigation; this version deliberately has no automatic override or approval reset.
- The API does not document conditional updates or idempotency keys. Preflight reads and post-write verification reduce risk but cannot eliminate a concurrent external edit between GET and PATCH. Local file locking prevents concurrent writes from this app only.
- The live GET adapter has been checked against the sandbox. Write behavior and failure recovery are tested against a fake CRM; first real approval is still needed to verify the sandbox's undocumented create/update response behavior end to end.

Keep a backup of `data/` before your recorded review. The final assignment still requires your real approvals, CRM verification, demo recording, and submission materials.

## Daily schedule (example, not installed)

`scripts/daily.cron` runs collection and queue refresh at 06:00 in the machine's
local timezone using `scripts/daily.sh`. Replace the example checkout path before
adding the entry with `crontab -e`. The machine must be awake at the scheduled time.

Create the virtual environment and install requirements as above. Supply
`BELLHAVEN_API_TOKEN` through a private, Git-ignored `.env` shell file and restrict
its permissions with `chmod 600 .env`. Never put the token in the cron entry.
Create `data/` before scheduling so log redirection can succeed.

The script stops if collection fails and never approves or executes CRM changes.
Keep the same `data/` directory across runs: it stores decisions and write history.
Output goes to `data/daily.log`; automated alerts and log rotation are future work.

Rerun verification on 2026-11-29: a fresh read-only collection retrieved 35
website locations, 127 CRM accounts, and 67 contacts. Two queue refreshes retained
all 27 saved decisions and execution states. Findlay produced a new, non-writing
care-offerings investigation; its approved parent correction did not reopen.
