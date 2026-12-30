# Exports

Revel supports asynchronous data exports for attendee lists, questionnaire submissions, member
registers, and revenue & VAT reports. Exports are generated as background Celery tasks, tracked through a
`FileExport` row, and delivered via a time-limited signed download link (and, for some types,
email).

Not every export is a single `.xlsx`: the attendee, questionnaire and member register exports
produce one XLSX workbook, while the **revenue & VAT report** is a multi-file **ZIP** (XLSX Summary +
Transactions, plus a per-VAT-rate PDF). See [Revenue & VAT Export](#revenue-vat-export).

!!! info "Mechanics vs. narrative"
    This page covers the **artifact mechanics** (the `FileExport` lifecycle, builders, and
    download security). The financial meaning of revenue reports — the aggregation engine, VAT
    bucketing, refund attribution, and scheduled delivery — lives in
    [Billing & VAT → Revenue & VAT Reporting](billing-and-vat.md#revenue-vat-reporting).

## Architecture

```mermaid
flowchart LR
    Controller["Controller<br/>(request export)"] --> Task["Celery Task"]
    Task --> Builder["Export Builder<br/>(openpyxl)"]
    Builder --> FileExport["FileExport model<br/>(status + file)"]
    FileExport --> Email["Email notification<br/>(signed download URL)"]
```

## FileExport Model

The `FileExport` model (`common/models/files.py`) tracks the lifecycle of every export job:

| Field | Description |
|---|---|
| `requested_by` | User who requested the export |
| `export_type` | `questionnaire_submissions`, `attendee_list`, `revenue_vat_report`, or `member_register` |
| `status` | `PENDING` → `PROCESSING` → `READY` or `FAILED` |
| `file` | `ProtectedFileField` — the generated artifact (a `.xlsx` workbook or a `.zip` bundle), served via HMAC-signed URLs |
| `parameters` | JSON dict with export-specific inputs (event ID, questionnaire ID, etc.) |
| `error_message` | Populated on failure |
| `completed_at` | Timestamp when the export finished |

The lifecycle helpers live in `common/service/export_service.py`:

- `start_export()` — transitions to `PROCESSING`
- `complete_export()` — saves the file and transitions to `READY`
- `fail_export()` — records the error and transitions to `FAILED`

## Export Types

### Attendee Export

**Location:** `events/service/export/attendee_export.py`

Generates a workbook with two sheets, and a third one when there are checkbox answers:

- **Summary** — event metadata, attendee counts (tickets vs. RSVPs, checked-in), pronoun distribution
- **Attendees** — one row per ticket/RSVP: name, email, pronouns, type, tier, status, seat, payment info, note, and one column for each checkbox
- **Checkboxes** — the full text of each checkbox column, where it was shown, and notes on the values

The "Note" cell has the note of the ticket purchase or of the RSVP. Each ticket of a purchase has the same note. The "Pronouns" cell of a ticket has the pronouns that the guest typed for it, and else the pronouns of the profile, when staff can see the profile. The pronoun counts on **Summary** use only the profiles. Everyone who can export (`manage_event`) sees the notes and the typed pronouns, also without the permission for the ticket list or the RSVP list.

The checkbox columns ("Checkbox 1", "Checkbox 2", ...) are the last columns of **Attendees**. The code is in `events/service/export/checkbox_columns.py`.

- The columns come from the stored [answers](checkboxes.md#stored-answers) of the exported rows. Without stored answers the file has no checkbox column and no third sheet.
- One column is one text in one place (the event, or the ticket tiers). A changed text is a new column. Two tiers with the same text share a column. The same text on the event and on a tier has two columns, because the buyer can answer them differently.
- The values are "Accepted", "Not accepted" (an optional checkbox) and "No answer" (not asked for this ticket or RSVP, or an optional checkbox that the client did not send).
- A ticket shows the entries of its event and tier. An RSVP shows its newest answers. A ticket shows the answers of the buyer also when it has the name of another person, and the sheet says that this person did not answer. Exception: on a group ticket only the row of the lead has the answers, and the other rows have "No answer".

A [ticket for another person](member-register.md#day-memberships-for-other-people) has the buyer in its row, with an empty "Guest Name". The export never has the person.

### Questionnaire Export

**Location:** `events/service/export/questionnaire_export.py`

Generates a workbook with two sheets:

- **Summary** — submission statistics (total, unique users, approved/rejected/pending), score distribution (avg/min/max), pronoun distribution
- **Submissions** — one row per submission: user info, evaluation status/score/comments, and one column per question (MC options joined with `;`, free-text answers, file upload filenames)

### Member Register Export

**Location:** `events/service/export/member_register_export.py` (task
`events.tasks.generate_member_register_export_task`, started by `start_member_register_export`
from `POST /organization-admin/{slug}/member-register/export`; poll `GET /exports/{id}`). The
register itself is described in [Member register](member-register.md).

`parameters` holds `org_id`, `active_on` (an ISO date or `null`) and `include_merged`. The workbook
has two sheets:

- **Summary**: organization, generation time, the "Members on" date (in the organization's
  timezone) or "All records", and counts of total, open, standard and temporary records
- **Register**: one row per `MembershipRecord`: name, email, kind, tier, valid from/until, ended
  reason, source, approximate dates, has account, questionnaire, accepted at, created at

With `active_on`, only records overlapping that calendar day (in the organization's timezone) are
exported, and merged entries are always excluded. Without it, merged entries (absorbed by a
duplicate merge) are left out unless `include_merged` is set, which adds a **Merged Into** column.
Enum labels are written in English.

### Revenue & VAT Export

**Location:** `events/service/revenue_report_service.py`

Unlike the attendee and questionnaire exports, this one bundles **multiple files into a ZIP**
(`build_zip` → `build_xlsx` + `build_pdf`):

- **XLSX** — **Summary** (per currency, one row per VAT rate, a Refunds row, and a bold
  Net-taxable-turnover total), **Transactions** (one row per sale/refund line), **Membership
  payments**, and **Documents to issue yourself** (attendee invoices and credit notes a country policy
  made Revel skip, decided in the period, #1091). On Transactions, `buyer_country` is the buyer's VAT
  country, `stripe_payment_intent_id` joins each sale to Stripe's payout reconciliation report, and
  `stripe_payout_id` is always empty: Revel does not store payout IDs, and the column stays only so
  existing column positions don't move.
- **PDF** — rendered with WeasyPrint (`reports/revenue_vat_report.html`): per-VAT-rate table,
  refunds, and net taxable turnover.

**Caching:** `get_or_generate_revenue_report()` reuses an existing READY `FileExport` whose
parameters (org, optional event, date range) and a content hash over the in-scope rows match,
unless the request passes `?refresh=true` — in which case a fresh export is always enqueued.
The actual build runs in the `events.generate_revenue_report` Celery task (dispatched on
`transaction.on_commit`); a failure marks the export `FAILED` before re-raising.

**Scheduled delivery:** the `events.send_scheduled_revenue_reports` Beat task generates and
emails the just-closed period's ZIP to opted-in orgs (the financial details live in
[Billing & VAT → Scheduled Delivery](billing-and-vat.md#scheduled-delivery)).

The aggregation logic that feeds these builders is documented in
[Billing & VAT → Revenue & VAT Reporting](billing-and-vat.md#revenue-vat-reporting).

### Shared Formatting

**Location:** `events/service/export/formatting.py`

Reusable styling utilities applied to all exports: header row styling (white-on-blue), auto-fitted column widths, and summary sheet label formatting. `sanitize_cell` removes the characters that an xlsx cell cannot hold and neutralises formulas. Pass every text of a user or an organizer through it.

## Download Security

All export files — workbooks and ZIP bundles alike — are stored as `ProtectedFileField` entries,
using the same HMAC-signed URL mechanism described in [Protected Files](protected-files.md).
For every `FileExport` type, the signed download URL is generated with a **7-day expiry**
(`EXPORT_URL_EXPIRES_IN`) once the export reaches `READY` — exposed on the export's API response
(`download_url`) and, for the attendee/questionnaire exports, delivered via email.
