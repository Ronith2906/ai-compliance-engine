# AI Compliance Engine

Upload a fund document. An AI model (Claude or OpenAI) classifies it and extracts cited figures, workers check the numbers, and a
deterministic supervisor (no LLM) either passes it or sends it to a person. Every step is written to a
hash-chained evidence log. PostgreSQL 16 only. `frontend/index.html` is a
simple page for trying it out: start the service, then open the file in a browser.

## Quick try

With Docker running and your key in `.env` (copy `.env.example`), this does all the steps below, uploads a made-up
fund statement, prints the result and opens the page. It is for your own computer, not for production.

```bash
python3.12 try_it.py    # Windows: py -3.12 try_it.py
```

## Setup

Needs Python 3.12 and Docker.

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
docker compose up -d --wait
cp .env.example .env
```

Choose who reads the documents, in `.env`. Git ignores that file, so your key stays on your computer.

| `INTAKE_PROVIDER` | Key | Get one at | Default model |
|---|---|---|---|
| `anthropic` (default) | `ANTHROPIC_API_KEY` | https://platform.claude.com/settings/keys | `claude-sonnet-5-6` |
| `openai` | `OPENAI_API_KEY` | https://platform.openai.com/api-keys | `gpt-6.2-sol` |

Set `INTAKE_MODEL` to use another model. A ChatGPT subscription does not include API use; that is billed separately.
Everything after reading the document is identical. The evidence log records which model read each one. Accuracy on
one provider says nothing about the other, so test again after switching.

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

Tests use real PostgreSQL in a separate `<database>_test` database, which they drop and rebuild. The AI model is faked.

## Users

Every request needs a personal token. Create one for each person, and one for each automated feed:

```bash
python -m app.users add "Jo Smith" --role CCO --role "Compliance Officer" --can audit --by "Al Lee" --reason "New CCO"
python -m app.users add "Sam Ray" --can upload --by "Al Lee" --reason "Operations"
python -m app.users add "NAV feed" --system --can upload --by "Al Lee" --reason "Nightly feed"
```

| Access | Allows |
|---|---|
| `--role ROLE` | Decide items for that role, open those documents, verify the chain |
| `--can upload` | Upload, and open your own uploads |
| `--can audit` | Open every document's replay and verify the chain, read-only. Suits an outside examiner |

- The token is shown once and only its hash is kept. It lasts 90 days for people and 365 for systems (`--days`).
- `rotate`, `grant`, `revoke` and `deactivate` take a user ID, `--by` and `--reason`, and work at once. They warn
  when a role is left with nobody to sign off.
- `list` shows current users and expiry dates. `history` shows every access change, read from the evidence log.
- Upgrading from reviewers: tokens and roles carry over, expire 90 days after the upgrade, and cannot upload until
  you `grant` it. Stop the service while `alembic upgrade head` runs.

## Run

```bash
uvicorn app.main:app --port 8000
export TOKEN=...
```

Download a real Form ADV and upload it:

```bash
curl -L -o samples/form-adv.pdf https://reports.adviserinfo.sec.gov/reports/ADV/107138/PDF/107138.pdf
curl -H "Authorization: Bearer $TOKEN" -F file=@samples/form-adv.pdf http://localhost:8000/upload
```

With numbers to compare against, in the same units the document prints:

```bash
curl -H "Authorization: Bearer $TOKEN" -F file=@nav.pdf -F 'source_values={"nav": 10000000}' http://localhost:8000/upload
curl -H "Authorization: Bearer $TOKEN" -F file=@holdings.pdf -F 'source_values={"prior_positions": {"ACME Corp": 100}}' http://localhost:8000/upload
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/replay/DOCUMENT_ID
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/verify-chain
```

A feed can add `-F 'submitted_by=Jo Smith'` to name the person behind a file. It is logged as stated, not verified.

## Subrogation claims

The [Recovery Desk](https://github.com/Ronith2906/subrogation-recovery-engine) uses this service as its trust layer. It posts each claim it scores:

```bash
curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{
  "claim_id": "CLM-19550", "notes": "...the claim file notes...",
  "desk": {"decision": "release", "liability_score": 0.95, "collectability": 0.92, "net_recovery": 19938.96,
           "days_to_deadline": 870, "adverse_party_named": true, "proof_of_payment": true,
           "signals": {"contractual_indemnity": true, "adverse_admission": true}}}' \
  http://localhost:8000/claims/assess
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/claims/CLM-19550/latest
```

- The desk's numbers are logged as caller-supplied. The AI reads the notes and must quote one sentence for each liability signal, the adverse party and the payment; quotes not found in the notes are dropped.
- A worker compares the desk's signals with what the AI could quote (`unsupported_signal_count`).
- The `subrogation_claim` playbook (seeded, not approved) sends a release to the Recovery Examiner for an unsupported signal or a missing party or payment quote, and to the Claims Manager inside 30 days of the deadline or at a net of $10,000 or more. Holds and closes are logged, not escalated.
- `/replay`, `/verify-chain` and `/decisions` work for claims as for documents.

Eleven made-up claim files for trying the AI step are in [samples/claims](samples/claims/README.md). Run them all with your key: `python3.12 try_claims.py`.

## Resolving escalations

See your queue, open one item, and decide it:

```bash
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/decisions
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/decisions/DECISION_ID
curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"decision": "accepted", "rationale": "...", "document_sha256": "...", "manual_check": "..."}' \
  http://localhost:8000/decisions/DECISION_ID
```

- `accepted` means "I reviewed the listed reasons and accept the document despite them". `rejected` means it is not
  acceptable. It does not claim a problem was proven.
- `document_sha256` states which file you looked at (`shasum -a 256 file.pdf`).
- `manual_check` is required to accept anything the system could not check, or numbers that changed: what you checked, and against what.
- Every role decides separately, even after a rejection. One person may hold several roles, and evidence notes it.
- When all have decided the document becomes `rejected` if anyone rejected it, `accepted_unverified` if something was
  never checked by the system, or `accepted`. Until then it stays `escalated` or `failed`.
- **You cannot accept a document you uploaded**, only reject it. A one-person firm can set `ALLOW_SELF_REVIEW=true`;
  each acceptance then needs a `self_review_reason` and is recorded as NOT INDEPENDENT.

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
- **Changed numbers go to a person.** If the same document (same file, or same readable text) was also uploaded with
  different `source_values`, it escalates as `source_values_changed`, even if every rule passes. Leaving a number out
  counts; adding a missing one does not. It goes to the Compliance Officer and to any role whose rule was broken on
  another upload, and accepting needs a `manual_check`: which number is right, and the source. Once accepted, the
  same numbers can be sent again without a new flag. Other uploads stay as they are and still need their own decision.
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
- **Document text is sent to the provider you choose** (Anthropic or OpenAI). Check that your client agreements and data policy allow it.
- **Serve it over HTTPS only.** Put a reverse proxy in front. Over plain HTTP anyone on the network can copy a token.
- **A pass is not reviewed by a second person.** Changed numbers are caught (see above), false ones are not: an
  uploader can type the document's own number the first time and pass. Only numbers from an independent source, such
  as a feed from your administrator or custodian, fix that.
- A re-upload is matched by file or by text. Retyping the document, printing it to a new PDF, or a future change in
  how text is read can avoid the match. If every earlier upload used the same numbers, a rejected or failed document
  can be uploaded again and pass.
- An uploader's own replay shows the numbers used on other uploads of the same document.
- **One deployment per customer.** Roles and the evidence log are shared by everyone in a deployment.
- **No rate limit.** Each upload can cost one AI call. Set a spend limit on your API key.
- **Access logs** (who opened what, and refused requests) go to standard output. Unlike the evidence log they are not
  tamper-evident, so collect and keep them.
- **A decision cannot be corrected.** For a mis-click, upload the document again; the two are linked by
  `previous_document_ids`, and the first decision stays on record.
- **A token shows who holds it, not verified identity.** Whoever can run commands on the server can create a user
  with any role, and one person with two accounts defeats the self-review rule. Never share a token.
- The PDF itself is not stored, only its text and SHA-256. Reviewers state which file they opened. Keep your originals.
- Because decisions cannot be deleted, neither can the document row they belong to. To honour a deletion request,
  blank its `text` and leave `text_sha256`.
- **Source values are whatever the uploader typed**, and are logged as unverified.
- Each document is checked against one playbook, chosen by its type.
- Evidence cannot be erased. Full text stays in `documents`, but file names, position names and short quotes are
  in the log, as are user names. Masking covers obvious SSNs and account numbers, not personal names.
- Replay proves the supervisor's logic is reproducible, not that the AI model read the document correctly.
