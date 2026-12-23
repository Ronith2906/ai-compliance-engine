# AI Compliance Engine

Upload a fund document. Claude classifies it and extracts cited figures, workers check the numbers, and a
deterministic supervisor (no LLM) either passes it or sends it to a person. Every step is written to a
hash-chained evidence log. PostgreSQL 16 only. No frontend.

## Setup

Needs Python 3.12 and Docker.

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
docker compose up -d --wait
cp .env.example .env
```

Put your key from https://platform.claude.com/settings/keys in `.env` as `ANTHROPIC_API_KEY`. Git ignores that file.
The app does not read `.env` by itself, so load it in every new terminal, then create the tables:

```bash
set -a; . ./.env; set +a
alembic upgrade head
```

Without a key the service still runs, but every document is
sent to a person as "could not verify".

## Seed

```bash
python -m app.playbook.seed
```

| Rule | Condition | Goes to |
|---|---|---|
| `NAV-MISMATCH-50BPS` | `nav_mismatch_bps > 50` | Fund Operations Manager |
| `POSITION-CHANGE-5PCT` | `max_position_change_pct > 5` | CCO |
| `ADV-DISCIPLINARY-EVENT` | `disciplinary_event_disclosed == True` | Human Reviewer |

The seed approver is `SEED DATA - NOT APPROVED` on purpose. Replace it with your own approved versions.

## Test

```bash
pytest
```

Tests use real PostgreSQL in a separate `<database>_test` database, which they drop and rebuild. Claude is faked.

## Run

```bash
uvicorn app.main:app --port 8000
```

Download a real Form ADV and upload it:

```bash
curl -L -o samples/form-adv.pdf https://reports.adviserinfo.sec.gov/reports/ADV/107138/PDF/107138.pdf
curl -F file=@samples/form-adv.pdf http://localhost:8000/upload
```

With numbers to compare against, in the same units the document prints:

```bash
curl -F file=@nav.pdf -F 'source_values={"nav": 10000000}' http://localhost:8000/upload
curl -F file=@holdings.pdf -F 'source_values={"prior_positions": {"ACME Corp": 100}}' http://localhost:8000/upload
curl http://localhost:8000/replay/DOCUMENT_ID
curl http://localhost:8000/verify-chain
```

## Resolving escalations

Add each person who may sign off. The token is shown once and only its hash is kept.

```bash
python -m app.reviewers add "Jo Smith" --role CCO --role "Compliance Officer"
export REVIEWER_TOKEN=...
```

See your queue, open one item, and decide it:

```bash
curl -H "Authorization: Bearer $REVIEWER_TOKEN" http://localhost:8000/decisions
curl -H "Authorization: Bearer $REVIEWER_TOKEN" http://localhost:8000/decisions/DECISION_ID
curl -H "Authorization: Bearer $REVIEWER_TOKEN" -H "Content-Type: application/json" \
  -d '{"decision": "accepted", "rationale": "...", "document_sha256": "...", "manual_check": "..."}' \
  http://localhost:8000/decisions/DECISION_ID
```

- `accepted` means "I reviewed the listed reasons and accept the document despite them". `rejected` means it is not
  acceptable. It does not claim a problem was proven.
- `document_sha256` states which file you looked at (`shasum -a 256 file.pdf`).
- `manual_check` is required to accept anything the system could not check: what you checked, and against what.
- Every role decides separately, even after a rejection. One person may hold several roles, and evidence notes it.
- When all have decided the document becomes `rejected` if anyone rejected it, `accepted_unverified` if something was
  never checked by the system, or `accepted`. Until then it stays `escalated` or `failed`.
- `python -m app.reviewers list` and `deactivate REVIEWER_ID` manage people. Reviewers are never deleted.

## How decisions are made

- **Rules** have exactly six fields: `rule_id`, `condition`, `action`, `precedence`, `effective_window`,
  `authority`. Conditions are a small typed subset of Python, interpreted by our own code, never `eval`.
- **Precedence**: 1 is strongest. Rules conflict when they read the same field and want different actions. The
  winner is the *governing* action. **Precedence never reduces who is notified**: an outranked escalation still
  reaches its role, and a `pass` rule never clears one. Equal precedence goes to a person.
- **Exceptions** go inside the rule's own condition, so they carry an approver. For a temporary one, store a
  version with the exception and then a version without it. If the newest started version expires, the rule is
  *not* in effect and older versions do not come back, so always store the successor.
- **Nothing passes unchecked.** A missing number, an unreadable page, a model failure or an unknown document
  type escalates as `could_not_verify`, separate from `rule_breach`.
- **Figures need proof.** Each extracted number needs a verbatim quote that is in the PDF text and contains it.
  That proves the number is in the document, not that it is the right number.
- Every role in `assigned_to` gets its own pending item. One person's sign-off does not cover another's.

## Adding a worker

Subclass `Worker` in `app/agents/workers.py`, add it to `WORKERS`, and register any new fact in `VARIABLES` in
`app/playbook/conditions.py`.

## Limits to know before production

- **Form ADV Item 11** Yes/No marks are read from the PDF by exact match, with no AI. All 25 answers must be found
  where the form should have them. Printed-and-scanned copies, or a future change to the SEC's form, go to a person.
- **Tamper-evident, not tamper-proof.** Triggers block edits and the chain exposes partial ones, but a database
  owner could cut the tail or rewrite everything. Save `head_hash` from `/verify-chain` somewhere they cannot write.
- **Document text is sent to the Claude API.** Check that your client agreements and data policy allow it.
- **Upload, replay and verify have no login.** Replay shows reviewer names and reasons, and evidence records the
  uploader as `unauthenticated`. Do not expose this service as is.
- **A decision cannot be corrected.** For a mis-click, upload the document again; the two are linked by
  `previous_document_ids`, and the first decision stays on record.
- **Reviewer tokens show who holds the token, not verified identity.** Whoever can run commands on the server can
  create a reviewer with any role. Never share a token between people.
- The PDF itself is not stored, only its text and SHA-256. Reviewers state which file they opened. Keep your originals.
- Because decisions cannot be deleted, neither can the document row they belong to. To honour a deletion request,
  blank its `text`.
- **Source values are whatever the uploader typed**, and are logged as unverified.
- Each document is checked against one playbook, chosen by its type.
- Evidence cannot be erased. Full text stays in `documents`, but file names, position names and short quotes are
  in the log. Masking covers obvious SSNs and account numbers, not personal names.
- Replay proves the supervisor's logic is reproducible, not that Claude read the document correctly.
