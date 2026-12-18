# Home Budgeter
[![CI](https://github.com/caroline-jeffra/home-budgeter/actions/workflows/ci.yml/badge.svg)](https://github.com/caroline-jeffra/home-budgeter/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.13-blue)

**Stack**

FastAPI · SQLAlchemy 2.0 · Postgres 16 · Docker Compose + Caddy · uv

## Introduction

Home Budgeter is a household budgeting API for a single household user. Transaction data is loaded via importing CSVs of transaction records. These imports are deduplicated, categorized, tracked against monthly envelopes with a view to budget to zero - all planned income has a planned destination. 

This project came out of a budgeting practice my family uses which has been useful for maintaining good spending habits but had become prohibitively time consuming. Building an API to improve automation and reduce the monthly time commitment devoted to budgeting will mean that we can continue with these good habits while reducing the cognitive load and time commitment it currently represents.

## Ingestion

Transactions are ingested by merging a bank's CSV export against what is already stored for that account. Uploading the same file twice changes nothing, rows already stored are skipped, and an import whose balances disagree with stored rows is rejected wholesale rather than half-applied.

Bank exports are messy in predictable ways: consecutive downloads overlap, the same file gets downloaded twice, a missed month leaves a hole, and a bank occasionally restates history so an old row comes back with different figures. Ingestion has a defined answer for each of these.

### Upload, then poll

An upload is accepted durably and imported in the background by a worker, so the request never waits on parsing and a restart mid-import loses nothing. `POST /v1/accounts/{id}/imports` answers `202` with an import job and a `Location: /v1/import-jobs/{id}` header, and the client polls that job until it is `succeeded` or `failed`. The job row and the file's raw bytes are committed in one transaction, so an accepted upload is never lost.

```bash
curl -i -H "Authorization: Bearer $API_TOKEN" -F file=@export.csv http://localhost:8000/v1/accounts/1/imports
# HTTP/1.1 202 Accepted
# location: /v1/import-jobs/7
# {"id": 7, "account_id": 1, "filename": "export.csv", "status": "queued", "attempts": 0, ...}

curl -H "Authorization: Bearer $API_TOKEN" http://localhost:8000/v1/import-jobs/7
# {"id": 7, "status": "succeeded", "batch_id": 3, "result": {"rows_read": 2, "inserted": 2, ...}, "error": null, ...}
```

Once the job has `succeeded`, `result` holds exactly the body the import returned before it was queued: the same fields and values. A job that ends `failed` holds an `error` with the `status` the import would have answered and the same `code`, `message` and `details` as the [error body](#the-api-contract), nothing from the file is stored, and the raw bytes are cleared. The same file can be uploaded again and makes a new job.

### ICS statements

An ICS account takes a statement PDF, not a CSV, on the same endpoint and through the same job queue. A statement stores one import batch, one `statements` row and its transactions, with the card links and category rules applied. The same file, or another file with the same `volgnummer` and the same totals, is a no-op that returns the stored batch (`already_imported: true`); the same `volgnummer` with different totals is `409` `statement_changed`. A statement whose previous balance differs from the stored statement before it, or whose new balance differs from the stored statement after it, is `409` `statement_chain` with the neighbour and the two balances in `details`, and nothing is stored; a missing neighbour skips that check. A PDF that fails a parser check is `422` `statement_format`, and its message names the check and line number, never statement text.

After an ICS statement import, and after an ABN AMRO CSV import, each ICS payment pair is matched as a transfer on its own: an ABN AMRO outflow whose text contains `International Card Services` and an ICS inflow of the statement's payment wording, of exactly opposite amounts, booked at most 5 days apart, both unmatched, and neither with a second candidate. The result reports `transfers_matched` and `unmatched_card_payment_count`, which is counted afresh even when a file was already imported. `GET /v1/budget-periods/{period}/status` reports `provisional`, true until a statement that covers the month is stored, and lists that month's `unmatched_card_payments`.

Some answers come at once from stored data, without a job: a file already imported is `200` with `already_imported: true`, a voided file is `409`, an unknown account is `404`, a file over 10 MB is `413`, bytes that decode in neither UTF-8 nor the bank's fallback encoding are `422` (`csv_encoding`), and a file sent to an ICS account that does not start like a PDF is `422` (`statement_format`). Uploading a file whose job is still `queued` or `running` answers `202` with that same job, and no second job is made.

| Endpoint | Purpose |
| --- | --- |
| `POST /v1/accounts/{id}/imports` | Accepts a CSV, or a statement PDF for an ICS account, and queues its import (`202`), or answers from stored data (`200`, `409`) |
| `GET /v1/import-jobs/{id}` | Reads one job: status, attempts, failures, times, batch, `result` or `error` |
| `GET /v1/import-jobs` | Lists jobs newest first; filter with `status` and `account_id`, page with `limit` (default 100, at most 1000) and `cursor` |

Neither job endpoint ever returns the file's bytes, and finished jobs are kept as the record of what was uploaded and why something failed.

**Job states**

| State | Meaning |
| --- | --- |
| `queued` | Waiting for the worker, or for a retry delay to pass; the raw bytes are held on the job |
| `running` | A worker has claimed it and is importing; the raw bytes are still held |
| `succeeded` | Imported; `result` and `batch_id` are set and the bytes are cleared |
| `failed` | Rejected, or out of retries; `error` is set and the bytes are cleared |

**What the worker does with a file**

| What happens in the worker | Outcome | Error status |
| --- | --- | --- |
| The account does not exist | `failed` | `404` |
| The bytes decode in neither encoding | `failed`, `csv_encoding` | `422` |
| The file is already stored as a live batch | `succeeded`, with the `already_imported: true` result for that batch | - |
| The file is stored as a voided batch | `failed` | `409` |
| The bank exports no running balance (not built) | `failed`, `csv_unsupported_account` | `422` |
| A row does not parse, an amount is past the largest the database stores, or its balances do not add up | `failed`, `csv_format` | `422` |
| The file has no transactions | `failed`, `csv_empty` | `422` |
| An ICS statement fails a parser check, or holds a value the database cannot store | `failed`, `statement_format` | `422` |
| A statement's balance does not continue its stored neighbour | `failed`, `statement_chain`, with the neighbour and balances in `details` | `409` |
| A statement number is stored with different totals | `failed`, `statement_changed` | `409` |
| Balance conflict with stored rows | `failed`, `balance_conflict`, with the conflict list in `details` | `409` |
| The account's import lock is busy | requeued in 10 seconds, not counted as a failure | - |
| Lock timeout or deadlock | counted failure, retried | `409` |
| Statement timeout | counted failure, retried | `500` |
| A row collides with a concurrent write | counted failure, retried | `409` |
| The database refuses a value in the file, such as a NUL character | `failed`, `csv_format` with a fixed message | `422` |
| Any other exception | counted failure, retried; stored as `internal` with a fixed message, because an exception's text can hold rows of the file, and logged instead | `500` |

**Retries, the lease and ordering**

- A counted failure sends the job back to `queued`, due 10 seconds later after the first and 60 seconds later after the second. The third makes it `failed` with that last error. `failures` counts them; `attempts` counts every time a worker started the job.
- A job claimed by a worker that then dies stays `running` until its 2 minute lease is over, and is then picked up again at the cost of one counted failure; a third such failure fails it without running it. While a worker is alive its job row is locked, so the lease never takes a job from a live worker.
- Each import is one database transaction, so a worker that is stopped or killed mid-import leaves nothing half-imported.
- One account's uploads import strictly in the order they were accepted, even when the first has to be retried: a job waiting out a retry delay holds back the later uploads for its account, while other accounts carry on.
- A worker handles one job at a time, and two workers never process the same job.

**Running the worker**

Locally, run `make worker` next to `make run`; it is `python -m app.worker`, one process that waits for new uploads and starts a job within a few seconds. With Docker Compose, `docker compose up -d` starts a `worker` service from the same image as the API, restarted automatically. On SIGTERM or SIGINT it finishes the job in hand and exits 0, and Compose gives it 60 seconds to do so. An error outside a job, such as the database restarting, is logged and retried with a growing delay, never fatal.

Run the worker whenever the API is up: without one, accepted uploads stay `queued` and nothing reports an error. The deploy job checks that the `worker` service is running and not restarting.

Rolling the `import_jobs` migration back drops the table, and with it any accepted upload that has not been imported yet.

### The dedup key

Each row is matched against stored rows by a key made of booking date, balance after the transaction, amount, and occurrence, scoped to the account.

- Date and amount alone are not unique: two 3.50€ coffees on the same day would collapse into one.
- Balance after separates them: the first coffee leaves 96.50€, the second 93.00€, so both survive. The running balance is the bank's own record of order, and every row's `start balance + amount == end balance` is checked when the file is parsed.
- Occurrence covers the rare case the balance alone cannot: a refund and a purchase that return the balance to the same value on the same day for the same amount. It is the row's position among rows in the same file that share date, balance and amount.

The description is deliberately not part of the key, because banks reword descriptions between exports (see Descriptions below).

Banks that export no running balance are not supported yet; their import fails loudly rather than deduplicating on a weaker key.

### Overlaps, gaps and conflicts

The account's imported rows form a balance chain: each row's opening balance should equal the previous row's closing balance. A break in that chain is how the system knows something is missing or wrong.

Rows order by booking date, then batch, then line in the file. On a day holding rows from two or more batches, each batch keeps its file order and the batches interleave to follow the balances, so a file that fills a hole in the middle of a day does not break the chain.

| Case | What it is | How it is detected | What the import does |
| --- | --- | --- | --- |
| Duplicate file | The exact same file uploaded again | File hash matches a stored batch | Answers `200` at once with the original batch and `already_imported: true`; nothing is written |
| Overlap | The end of one export repeats the start of the next | Rows match stored rows on the dedup key | Skips the matched rows, imports only the new ones |
| Gap | Rows missing between two imports, e.g. a skipped month | A new chain break outside the dates already stored | Imports the file and reports the break in `gaps_opened` |
| Gap filled | A later file supplies the missing rows | A previous chain break disappears | Imports the rows and reports the break in `gaps_closed` |
| Conflict | The file disagrees with stored rows on dates they share, e.g. a restated row | A new chain break dated inside the overlap with stored rows | The job ends `failed` with a `409` error listing the conflicts; nothing is imported |

Gaps are not errors: the import succeeds, and `GET /v1/accounts/{id}/reconciliation` lists every gap still open. Conflicts are never stored. To accept the bank's restated version, void the stored batch (`python -m app.cli void <batch_id> --reason "..."`) and import the new file.

### Descriptions

When an incoming row matches a stored row on the dedup key, their descriptions are compared:

- **Exact**: the raw text is identical.
- **Cosmetic**: the text differs only in case, spacing, noise words or reference numbers, so it is identical once normalized. These are counted in `cosmetic_matches`.
- **Real**: the text genuinely differs. These are listed in `disagreements` with both versions.

Neither kind blocks the import, and the stored row is never overwritten. The key already proved it is the same transaction; the description difference is reported so a person can look.

### Raw vs normalized

Every row keeps the bank's `raw_description` exactly as exported, alongside the normalized text used for matching and categorizing, and the `normalizer_version` that produced it. Normalization (Unicode NFC, case folding, dropping noise words and digit runs) can be improved later and rows re-normalized from the raw text, without re-importing anything.

### Idempotency keys

The file hash makes uploading a file safe to repeat. Manual writes get the same protection from an `Idempotency-Key` header on `POST /v1/transactions`: a retry with the same key and body replays the saved response instead of creating a second transaction, and reusing a key with a different body is rejected with `422`.

### No fuzzy matching

Rows match exactly on the dedup key or not at all. A fuzzy match would occasionally merge two real transactions, silently and in a way that is hard to find later. An exact key plus a reported disagreement keeps every decision visible and leaves the judgment calls to a person.

## Categorization rules

A rule gives a category to transactions whose normalized description matches its token. Matching is deterministic: an `exact` rule must equal the description and a `contains` rule must appear in it, and when several rules match, the strongest wins (exact beats contains, then the longer token, then the rule applied more often, then the older rule). Rows that already have a category are never overwritten by a rule.

Categorizing a transaction by hand teaches the system: unless the request sends `learn: false`, it saves an exact rule on that row's normalized description and categorizes the other uncategorized rows the rule matches. The response reports the `rule_id` and how many other rows (`also_categorized`) the learned rule took. Clearing a category never learns and never deletes a rule, and a row with an empty normalized description is categorized but teaches nothing. Rules also run over the new rows of every import.

`POST /v1/transactions/categorize` does the same for up to 500 transactions in one request: one `category_id` (or null to clear) for a list of `transaction_ids` with no repeats. It is all or nothing: an unknown id is a `404` and a split transaction a `409`, each naming the ids at fault, and nothing changes. With `learn` true (the default) it teaches one exact rule per distinct description and runs the rules once. The response reports `categorized` (the rows in the request), `rule_ids` (the rules learned) and `also_categorized` (rows outside the request that those rules took).

### Editing and deactivating a category

`PATCH /v1/categories/{id}` renames a category, changes `is_recurring` and deactivates or reactivates it with `archived: true` or `false`; `kind` and `parent_id` cannot be changed. A rename is a label change, so it shows on past months too. `DELETE /v1/categories/{id}` removes a category nothing points at (no transaction, split, rule, allocation or child category) and deactivates one that is in use, returning it with a `200`. A deactivated category has `archived_at` set and a reactivated one has it null.

Deactivating never changes the past: every transaction, split and allocation keeps its category, and a month's status still lists the category with the same figures wherever it has rows or an allocation. From the moment of deactivation the category is refused with a `409` wherever it would be given to something new: a transaction (single, bulk or on create), a rule or an allocation. Clearing a row's category and removing an existing allocation are still allowed. It is left out of `GET /v1/categories` unless `include_archived=true`, its name stays reserved, and a new month does not copy its allocations.

Its rules are kept but dormant: the rule run skips them, so they categorize nothing and `times_applied` stays put, and a weaker active rule can take the row instead. `GET /v1/category-rules` reports `active: false` for them, and they work again, ranked as before, once the category is reactivated.

Each rule records the `normalizer_version` that produced its token. After a normalizer bump, `python -m app.cli backfill` rewrites the stale descriptions, re-derives each learned rule's token from its source row's raw text, then applies the rules once. A rule typed by hand, one whose source row was voided, and one whose new token would be empty keep their token, and a rule whose new token collides with another rule's keeps its old token and is reported. `python -m app.cli backfill --dry-run` writes nothing and lists, for each stale rule, its token and match count before and after, flagging rules that would stop matching anything and the collisions a real run would hit.

| Endpoint | Purpose |
| --- | --- |
| `PATCH /v1/transactions/{id}/category` | Sets or clears a transaction's category by hand, learning an exact rule unless `learn` is false |
| `POST /v1/transactions/categorize` | Sets or clears one category on up to 500 transactions, all or nothing, learning an exact rule per distinct description unless `learn` is false |
| `PATCH /v1/categories/{id}` | Renames a category, changes `is_recurring`, or deactivates or reactivates it with `archived` |
| `DELETE /v1/categories/{id}` | Deletes an unused category (`204`) or deactivates one in use (`200`) |
| `GET /v1/categories?include_archived=` | Lists active categories; `include_archived=true` adds the deactivated ones |
| `GET /v1/transactions?category_id=&uncategorized=&period=` | Lists transactions in a category, or the uncategorized ones, or those transacted in a `YYYY-MM` month |
| `POST /v1/category-rules` | Creates a rule on the normalized form of its token |
| `GET /v1/category-rules` | Lists the rules, strongest first |
| `DELETE /v1/category-rules/{id}` | Deletes a rule; rows it already categorized keep their category |
| `POST /v1/category-rules/apply` | Runs every rule over the uncategorized transactions |

## Splits and transfer matches

Every transaction has at least one split, and its splits always add up to its amount: the database refuses, at commit, a transaction whose splits do not sum to it, a zero split or one signed differently from the row, and a second remainder. A new transaction starts as one split of its whole amount. A transaction's `category_id` is its single split's category, and `null` once it has two or more splits. Month status, the uncategorized list and the `category_id` list filter all read splits, so a row split across two envelopes counts in each.

The one split with no category is the **remainder**: the part nobody has put in an envelope yet. An imported row is a single remainder until it is categorized. Splits are signed like their row, so the amounts are negative for an outflow. Splitting a row never changes its total.

- **Carve** with `POST /v1/transactions/{id}/splits` (`category_id` and `amount_cents`): the amount moves out of the remainder into a new categorized split. A row with no remainder is a `422` ("lower a split first"): an uncategorized import carves at once, while a categorized row is split by lowering its split with `PATCH`, then carving or categorizing the remainder.
- **Lower** a split with `PATCH /v1/transactions/{id}/splits/{split_id}` and the difference moves to the remainder, which is created if need be. **Raise** one and it eats the remainder; if the remainder is too small the `422` names the shortfall. The remainder's amount cannot be edited, but giving it a `category_id` makes it an ordinary split.
- **Delete** a split with `DELETE /v1/transactions/{id}/splits/{split_id}` and its amount goes to the remainder. Deleting the remainder, or a row's only split, is a `409`. A remainder that reaches zero disappears.
- Every split endpoint answers `{transaction, splits, transfer_match_id}`. Checks run in this order: transaction `404`, split `404` (a split of another row too), category `404`, deactivated category `409`, a row owned by a transfer match `409`, then amounts `422`.

A person's split write marks the row `categorized_by: manual`, so the rules leave it alone. The rule run, `PATCH /v1/transactions/{id}/category` and bulk categorize skip or refuse a row with two or more splits.

### Transfer matches

A transfer between your own accounts is matched by hand so it stops counting as spending and income. `POST /v1/transfer-matches` takes `source_id` (the outflow), `destination_id` (the inflow) and, when the amounts differ, a `gap_category_id`. It answers `201` with a `Location` of `/v1/transfer-matches/{id}`. The two rows must be in different accounts, a row can be in one match only, and a row split across categories cannot be matched. Checks run in this order: unknown row `404`, same account or wrong signs `422`, a row already matched `409`, a split row `409`, then the gap category (missing or needless `422`, unknown `404`, deactivated `409`, transfer-kind `422`).

When the two amounts are equal, both rows are left out of every figure and counted in `excluded_transfer_rows`. When they differ, say €500.00 out and €498.50 in, the gap (€1.50) becomes a split in the gap category on the larger-magnitude row, and it counts in that category's envelope or in income; the rest of both rows is excluded. While a row is matched its splits cannot be written (`409`).

`DELETE /v1/transfer-matches/{id}` unmatches: it removes the gap split and restores the row's single split, with its `category_id` and `categorized_by` as before the match. Voiding an import batch that holds one side of a match does the same for the surviving row. `GET /v1/transfer-matches` lists matches, filtered by `transaction_id` and `account_id`, paged with `limit` and `cursor`. `GET /v1/transfer-matches/{id}` reads one match, which is what its `Location` names. `gap_cents` is the gap split's signed amount, 0 when there is none.

| Endpoint | Purpose |
| --- | --- |
| `GET /v1/transactions/{id}/splits` | Reads a transaction with its splits and the match it is on |
| `POST /v1/transactions/{id}/splits` | Carves a categorized split out of the remainder |
| `PATCH /v1/transactions/{id}/splits/{split_id}` | Changes a split's amount (the remainder holds the difference) or category |
| `DELETE /v1/transactions/{id}/splits/{split_id}` | Deletes a split, moving its amount to the remainder |
| `POST /v1/transfer-matches` | Matches an outflow and an inflow as one transfer, with a gap split when the amounts differ |
| `GET /v1/transfer-matches?transaction_id=&account_id=&limit=` | Lists matches |
| `DELETE /v1/transfer-matches/{id}` | Unmatches, restoring both rows |

## The monthly ritual

Budgeting runs on envelopes: each month has an expected income, and every cent of it is allocated to an expense category so the allocations sum exactly to the income. A month is a budget period keyed `YYYY-MM` that moves forward only, `planned` then `active` then `closed`.

1. Categorize last month's transactions and read its status. `GET /v1/transactions?period=YYYY-MM&uncategorized=true` lists exactly the rows the month's status counts as uncategorized; categorize them in bulk with `POST /v1/transactions/categorize` and read the list again until it is empty.
2. Create next month with its expected income. Allocations for recurring expense categories are copied from the latest earlier month that has any; the expected income is not, so the new month reads `balanced: false` until it is done. Allocations of deactivated categories are not copied either, so the new month is short by their former amounts until they are reallocated.
3. Set, change or remove allocations while the month is planned or active. A closed month refuses both.
4. Activate the month. It is refused with a `422` unless the allocations sum exactly to the expected income, and activating it closes every earlier month that is still planned or active, so at most one month is active.
5. Import mid-month and read the status again.

A month must be created as a period before its status can be read; an unknown month is a `404`. The status is computed on every request from transactions by transaction date: allocated, spent and variance per envelope (a refund lowers spending), income expected, actual and variance, the uncategorized group, whether the month balances, and how many rows were excluded as transfers. Splits in a transfer category and the splits of rows on either side of a transfer match are left out of every figure, except a match's gap split, which counts in its category. Transactions in a closed month can still be categorized, and its status reflects it.

| Endpoint | Purpose |
| --- | --- |
| `POST /v1/budget-periods` | Creates a planned month with its expected income, pre-filled with recurring allocations |
| `GET /v1/budget-periods` | Lists the months, earliest first |
| `GET /v1/budget-periods/{period}` | Reads a month with its allocations, their total and whether it balances |
| `PATCH /v1/budget-periods/{period}` | Changes a planned or active month's expected income |
| `DELETE /v1/budget-periods/{period}` | Deletes a planned month and its allocations |
| `PUT /v1/budget-periods/{period}/allocations/{category_id}` | Sets or changes an expense category's allocation |
| `DELETE /v1/budget-periods/{period}/allocations/{category_id}` | Removes an allocation |
| `POST /v1/budget-periods/{period}/activate` | Activates a balanced planned month and closes earlier unclosed ones |
| `GET /v1/budget-periods/{period}/status` | Reports envelopes, income, uncategorized rows, whether the month balances, whether it is `provisional` and its `unmatched_card_payments` |

## Milestones

Two milestones are planned, dividing API from frontend. A discarded test spike has already settled the basic product requirements, which allows for full focus on creating a full featured API to support a polished frontend later on. 

**Milestone 1** is the deployed API with OpenAPI docs as the interface. This favors building a complete working backend over making an abbreviated but usable frontend + backend.

**Milestone 2** is a friendly frontend UI for household use on multiple device types. This milestone delivers a household-usable application. 

## The API contract

Every route is under `/v1`, except `/health`, `/docs` and `/openapi.json` at the root. A path without the prefix is a `404` with the code `route_not_found`. `openapi.json` at the repo root is the committed contract the frontend generates its types from; after changing a route or a schema, regenerate it with `uv run python scripts/export_openapi.py`, and the test suite fails while it is stale.

**One error body.** Every non-2xx response, including a validation failure, an unknown path, a lock timeout and an unhandled error, is

```json
{"error": {"code": "already_exists", "message": "Category name already exists", "details": [{"loc": ["body", "name"], "msg": "Category name already exists", "type": "already_exists"}]}}
```

`details` is always present: a list of `{loc, msg, type}` for `invalid_request`, `invalid_cursor` and `unknown_reference`, an object for `balance_conflict`, `allocation_imbalance` and `statement_chain`, and `null` for every other code. `already_exists` carries a `ValidationIssue` list when one field is to blame, otherwise null (a repeated transaction row has no single field, so it is null). `ErrorCode` is append-only within `/v1`: a client treats an unknown code as the generic code for its status and never parses `message`.

**Paging.** `GET /v1/transactions`, `/v1/import-jobs` and `/v1/transfer-matches` answer `{"items": [...], "next_cursor": ...}`. Pass `next_cursor` back as `?cursor=` with the same filters until it is `null`. The cursor is opaque; a malformed one, one made for other filters or one from another list is a `422` with `invalid_cursor`. There is no total. A walk reaches every matching row exactly once while the data does not change; a row inserted, or edited across the sort key or a filter, during a walk can be missed or repeated.

**Timestamps** are `timestamptz` and are sent as UTC with an offset. Dates stay plain dates.

## Authentication

This app is single-user by design via a bearer token rather than a permission model. `Authorization: Bearer <API_TOKEN>` is required for every endpoint except `/health`. This will be replaced with a shared household login during Milestone 2. The FastAPI dependency `require_auth` with `auto_error=False` will facilitate a swap to JWT verification within one function without modifying any callers. 

## Data Model

Fifteen tables, grouped by what they are for.

Accounts and imports:

- `accounts` The sources that transactions are imported from, each tied to a bank (`abn_amro` or `ics`). Unique: `name` and `iban`.
- `import_batches` One uploaded file per row: its raw bytes, hash and counts. Re-uploading the same file returns the original batch; a voided batch stays as the audit record.
- `import_jobs` One accepted upload per row, waiting for or done with its background import: the raw bytes while it is queued or running, its status, `attempts` and `failures`, when it may next run, and its `result` or `error` as JSON. Finished jobs are kept; the bytes are cleared. At most one job per account and file is queued or running at a time.
- `statements` One card statement per account and sequence number, with its totals and balances. Imported from the statement PDF of an ICS account.
- `idempotency_keys` The saved response for each `Idempotency-Key` sent with a manual transaction.

Transactions:

- `transactions` Belong to an account and express their amounts as an integer number of cents (not a float). Each row keeps its raw description, the normalized one, a booking date and a transaction date (the date budgeting uses), and the card that paid if the bank names one. Money columns are append-only, enforced by a trigger.
- `transaction_splits` Assigns portions of a single transaction to different categories. A transaction always has at least one, they always sum to its amount, and the one with no category is its remainder. Enforced by deferred triggers.
- `transfer_matches` Links the two sides of a transfer between owned accounts, with the gap split when the amounts differ.
- `transfer_match_rows` One row per side of a match; its primary key keeps a transaction in at most one match.

People and cards:

- `household_members` The people in the household. They never log in; they only own cards.
- `cards` A card on an account, mapping the identifier the bank prints on each row to a household member.

Categorization:

- `categories` Budget categories, each income, expense or transfer, and deactivated through `archived_at` rather than deleted when in use. Self referencing to support a hierarchy later.
- `category_rules` Give a category to transactions whose normalized description matches a token, exactly or by containing it.

Budgeting:

- `budget_periods` A single month, keyed `YYYY-MM`, with its expected income and a state (planned, active or closed). At most one is active.
- `budget_allocations` What one expense category is allocated in one month.

Enum-like columns are `VARCHAR` with a CHECK constraint instead of a native Postgres enum. As a result, adding a value is a migration rather than a type alteration.

## Running the project

**Prerequisites**

To run locally, the following are required:

- uv
- Docker with Compose 2.1.1 or later
- make
- openssl
- Node (the version in `frontend/.nvmrc`) and npm, for the dev frontend only

**Setup**

```bash
make dev
```

On a fresh clone this does everything, in order, and stops at the first failure:

1. Installs the dependencies (`uv sync`).
2. Generates `.env` from `.env.example` with a random `POSTGRES_PASSWORD` (also placed in `DATABASE_URL`) and a random `API_TOKEN`, both from `openssl rand -hex 32`.
3. Generates `.env.test` from `.env.test.example` with the same password, so the tests use `budget_test` and never your development data.
4. Generates `docker-compose.override.yml`, which publishes the database on `localhost:5432` only (bound to `127.0.0.1`, so other machines cannot reach it).
5. Checks that `.env` has exactly one non-empty `POSTGRES_PASSWORD` and `API_TOKEN` line, free of quotes and spaces.
6. Starts Postgres and creates the `budget_test` database if it is missing.
7. Applies the migrations to the development database.
8. Runs the code checks and the tests.

A file that already exists is never overwritten, so running `make dev` again changes none of the three generated files. The secrets are never printed. Every endpoint except `/health` requires `Authorization: Bearer <API_TOKEN>`, and the tests authenticate with the same variable.

**Targets**

| Target | What it does |
| --- | --- |
| `make` or `make help` | Lists the targets |
| `make dev` | Full setup as above, then `make check` |
| `make sync` | Installs the dependencies |
| `make env-check` | Fails if `POSTGRES_PASSWORD` or `API_TOKEN` in `.env` is missing, empty, duplicated or has characters other than letters, digits and `. _ ~ -`, or if `.env.test` holds a different password |
| `make db` | Starts Postgres and creates `budget_test` if it is missing |
| `make migrate` | Applies the migrations to the development database; nothing migrates on startup, so run it after any pull that adds a migration |
| `make check` | Runs ruff, the format check, mypy and pytest |
| `make test` | Runs pytest only |
| `make run` | Starts the development server with reload |
| `make worker` | Runs the background import worker (`python -m app.worker`); uploads stay queued until one is running |
| `make frontend` | Starts the dev frontend (Vite) on http://localhost:5173, installing its dependencies first if needed |
| `make types` | Regenerates the frontend's API types (`frontend/src/api/schema.d.ts`) from `openapi.json` |

Each of `db`, `migrate`, `check`, `test`, `run` and `worker` creates any missing generated file and runs the `.env` check first. After `make run`, the API is available at http://localhost:8000/docs

**The dev frontend**

`frontend/` is a small Vite, React and TypeScript app that proves the API contract end to end: a token form and a list of accounts. Run the API and the frontend together, each in its own terminal:

```bash
make run        # the API on http://localhost:8000
make frontend   # the dev frontend on http://localhost:5173
```

Open http://localhost:5173 and paste the `API_TOKEN` from `.env` into the form. The token is kept in `localStorage` and sent as `Authorization: Bearer <token>`. A `401` clears it and returns to the form, and Sign out clears it too. Vite proxies `/v1` and `/health` to the API on `127.0.0.1:8000`, so the app calls the same paths in development and production.

The types in `frontend/src/api/schema.d.ts` are generated from the committed `openapi.json`. After an API change, regenerate the contract and then the types, and commit both:

```bash
uv run python scripts/export_openapi.py
make types
```

CI's `frontend` job runs `npm run check:types`, which fails when the generated file differs from what `openapi.json` produces. The other scripts, run from `frontend/`, are `npm run typecheck`, `npm test` and `npm run build`.

**Setup problems**

- **`.env.test` does not match `.env`.** If `.env` was deleted and regenerated, `.env.test` still holds the old password and `make` stops with a message saying so. Delete `.env.test` and run `make dev` again.
- **Port 5432 is busy.** Starting the database fails with Docker's own bind error. Change the host port in `docker-compose.override.yml`, and the port in `DATABASE_URL` in both `.env` and `.env.test`.
- **Password authentication failed.** If `make migrate` or the tests fail with a password authentication error, the Postgres volume was created with an older password than the one in `.env`. `make db` does not notice, because it talks to Postgres inside the container. `docker compose down -v` fixes it by deleting the volume and all local data, so only run it when you are happy to lose that data; the Makefile never runs it.

**Deployment Topology**

When deploying, spin up the api, the worker, Postgres and Caddy on the server.

```bash
docker compose up -d
```

Caddy serves the built frontend at `/` with a fallback to the index page for deep links, and proxies `/v1/*`, `/health`, `/docs`, `/redoc` and `/openapi.json` to the API. Its image is built from `frontend/Dockerfile` by `docker compose build`, so the deploy needs no separate frontend step. The dev frontend is public at the domain root and shows nothing without a valid token.

The deploy job tags the Caddy image `home-budgeter-caddy:last-good` only after the deploy gate passes. To roll the frontend back to it, run this on the server:

```bash
docker tag home-budgeter-caddy:last-good home-budgeter-caddy:latest
docker compose up -d --no-build caddy
```

If the npm build is broken and the API needs a hotfix, deploy the backend by hand with `docker compose build api worker` and `docker compose up -d api worker`.
