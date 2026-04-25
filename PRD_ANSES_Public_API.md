# PRD: ANSES Public Certificate Distribution System

**Repo:** `anses-public-api` (backend) + `anses-public-frontend` (frontend)
**Status:** Draft v1
**Last updated:** April 24, 2026

---

## Table of Contents

1. [Problem](#1-problem)
2. [Solution](#2-solution)
3. [Scope & Non-Goals](#3-scope--non-goals)
4. [Architecture](#4-architecture)
5. [Data Model](#5-data-model)
6. [Semester Lifecycle](#6-semester-lifecycle)
7. [DNI Normalization](#7-dni-normalization)
8. [API Design](#8-api-design)
9. [Core Services](#9-core-services)
10. [Frontend](#10-frontend)
11. [Security](#11-security)
12. [Configuration & Environment](#12-configuration--environment)
13. [Infrastructure & Costs](#13-infrastructure--costs)
14. [Build Roadmap](#14-build-roadmap)

---

## 1. Problem

### 1.1 Observation

Twice a year, the Argentine Consulate in Tel Aviv produces a batch of "certificados de supervivencia" (survival certificates) for Argentine citizens living in Israel who receive ANSES social security payments. Each certificate is a signed PDF. The batch currently sits in a hierarchical Google Drive folder (e.g., `I SEMESTRE 2026`) with DNI-range subfolders and individual PDF files named by DNI (`06.897.304.pdf`).

Citizens currently retrieve their certificate by contacting the consulate directly — by email, phone, or in person. This is high-friction, high-latency, and scales poorly with demand. It also forces the consulate to act as a human router between a filename in Drive and a person requesting it.

### 1.2 Contradiction

The existing full-pipeline PRD (`anses-backend` repo) describes a system that *produces* certificates: crawls ANSES via Playwright, signs them, uploads them to Drive, emails a ZIP backup. That system runs twice a year, carries heavy dependencies (Playwright, 2Captcha, residential proxy, PDF signing), and is under active iteration for its core problem (bypassing Imperva's WAF).

The naive extension is to bolt a public lookup feature onto that system. But this conflates two fundamentally different concerns:

| Concern | Production Pipeline | Public Distribution |
|---|---|---|
| Runs | Twice a year | Continuously (per citizen request) |
| Dependencies | Playwright, 2Captcha, pyhanko, proxy | FastAPI, GCS, Drive API |
| Failure mode | Single long-running batch job | Horizontal request scaling |
| Iteration cadence | Slow, guarded (touches external gov system) | Fast, UX-driven |
| Target runtime | Likely Raspberry Pi (local egress) | Cloud Run (always-on) |
| Operators | One technical batch-runner | One admin + thousands of public citizens |

Bundling them creates complection: every public lookup request carries the mental and binary weight of Playwright. Every UI tweak risks touching pipeline code. The Dockerfile must satisfy both masters. Deploy cadence is forced into lockstep even though the two systems want opposite cadences.

### 1.3 Good Explanation

**Distribution is a separate problem from production.** The PDFs already exist. The question "how does a citizen get their PDF given their DNI?" is independent of how the PDF got produced. A good architecture treats it as such: a dedicated, lightweight, independently-deployed system whose only job is to serve PDFs to citizens by DNI, with an admin surface for managing which PDFs are publicly visible.

---

## 2. Solution

One sentence: **An admin imports a semester's PDFs from Google Drive into Google Cloud Storage, and a public web page lets any Argentine citizen retrieve their certificate by entering their DNI.**

Four capabilities:

1. **Import** — Admin points the system at a Drive folder; system recursively downloads all PDFs and uploads them to GCS under a semester key, registering each in the database.
2. **Lookup** — Public citizen enters DNI on a web page; system returns a time-limited signed download URL for their certificate.
3. **Manage visibility** — Admin can hide a whole semester or a single certificate from public view without deleting data.
4. **Lifecycle** — Semester transitions (active → inactive → deleted) are driven by calendar and admin actions, not manual bookkeeping.

---

## 3. Scope & Non-Goals

### 3.1 In Scope

- Google Drive → GCS import (recursive, idempotent)
- DNI-based public lookup with signed download URLs
- Admin panel: semester management, certificate management, single PDF upload, import trigger
- Admin authentication (JWT, single shared password — same pattern as pipeline repo)
- Semester lifecycle: auto-transition on new semester import
- Per-semester and per-certificate visibility toggles
- Hard deletion of certificates older than one semester back

### 3.2 Not in Scope (owned by `anses-backend`)

- ANSES crawler, reCAPTCHA solving, Imperva bypass
- PDF cryptographic signing
- XLSX batch processing
- Email/ZIP backup delivery
- Signature (`.p12/.pfx`) management
- Batch orchestration and WebSocket progress streaming
- The `batches`, `batch_citizens`, `certificates`, `signatures` tables

### 3.3 Shared Resources (not shared code)

| Resource | Ownership | Notes |
|---|---|---|
| Cloud SQL instance `anses-db` | Shared | Different table sets per repo; no migration overlap |
| GCS bucket `anses-certificates` | Shared | Different path prefixes: `public/` (this repo) vs. `signed/`, `unsigned/`, `zips/` (pipeline) |
| Service account `anses-backend@...` | Shared | Already has `Storage Object Admin` and `cloudsql.client` |
| GCP project `agentinian-consulate-in-israel` | Shared | Same project, different Cloud Run services |

---

## 4. Architecture

### 4.1 Deployment Topology

```
┌────────────────────────────────────────────────────────┐
│                       VERCEL                           │
│              anses.cgtel-retiro.com                    │
│                                                        │
│   /certificados   (public citizen lookup, no auth)     │
│   /admin          (password-protected admin panel)     │
│                                                        │
│              Next.js 16 + React 19 + Tailwind 4        │
└────────────────────┬───────────────────────────────────┘
                     │ HTTPS
                     ▼
┌────────────────────────────────────────────────────────┐
│                    GOOGLE CLOUD                        │
│                                                        │
│  ┌──────────────────────────────────────────────┐      │
│  │         Cloud Run: anses-api                 │      │
│  │         FastAPI + SQLAlchemy async           │      │
│  │         512 MB RAM, 1 CPU, scale 0–3         │      │
│  │                                              │      │
│  │   REST API ─── DriveImporter ───┐            │      │
│  │                SemesterService  │            │      │
│  │                GCSClient        │            │      │
│  └──────┬──────────┬───────────────┼────────────┘      │
│         │          │               │                   │
│         ▼          ▼               ▼                   │
│   Cloud SQL    GCS Bucket     Secret Manager           │
│   (Postgres)   (PDFs +        (JWT secret,             │
│   shared       signed URLs)   admin password hash)     │
│   instance)                                            │
│                    │                                   │
│                    │                                   │
│                    ▼                                   │
│            Google Drive API                            │
│       (read-only, service account auth)                │
└────────────────────────────────────────────────────────┘
                     ▲
                     │ folder shared with service account
┌────────────────────┴───────────────────────────────────┐
│            Consulate's Google Drive                    │
│    Certificados de Supervivencia/                      │
│      └── 2026/                                         │
│          └── I SEMESTRE 2026/                          │
│              ├── DNI 00.000.001 a 01.999.999/          │
│              │   ├── 01.234.567.pdf                    │
│              │   └── ...                               │
│              ├── DNI 02.000.000 a 03.999.999/          │
│              └── ...                                   │
└────────────────────────────────────────────────────────┘
```

### 4.2 Tech Choices with Reasoning

**FastAPI over Flask/Django.** Matches the pipeline repo's stack. Native async is essential — the import job runs many concurrent Drive API calls and GCS uploads. Pydantic schemas give us typed request/response contracts for free.

**SQLAlchemy async + asyncpg.** Same stack as the pipeline repo. Lets us share conceptual patterns across both codebases even though the code itself is separate.

**Alembic for migrations.** Each repo owns its own migration history against a disjoint set of tables. No coordination problem because no table overlap.

**Cloud Run over GCE/GKE.** This is a low-traffic admin + public API. Scale-to-zero saves cost. Auto-scaling handles unpredictable citizen request spikes (a semester launch announcement could drive a brief burst). No operational overhead.

**Separate Cloud Run service (`anses-api`) from the pipeline's `anses-backend`.** The pipeline's container carries ~1 GB of Playwright and browser dependencies. This API needs none of that. A lightweight `python:3.12-slim` base image gives us <200 MB images and sub-second cold starts.

**Cloud SQL shared instance, separate tables.** Provisioning a second `db-f1-micro` for three tables would be wasted spend and extra ops. The tables are disjoint, so shared-instance-different-tables gives us isolation where it matters (migration scope, schema ownership) without the overhead.

> **Migration isolation convention.** Because the `anses_certs` database is shared with the pipeline repo, each codebase owns its own Alembic version-tracking table via the `version_table` config option. The pipeline repo uses the default `alembic_version`; this repo uses `alembic_version_public`. Without this, both repos' Alembic runners would clobber each other's migration history on every upgrade. Configured in `alembic/env.py` on both `context.configure(...)` calls. Anyone adding a third repo against this database must do the same (`alembic_version_<repo_name>`).

**GCS bucket shared, path prefix separation.** `public/{semester_id}/{dni}.pdf` for this system, `signed/{batch_id}/{dni}.pdf` etc. for the pipeline. Zero overlap. IAM on the bucket is sufficient; path prefix is organizational.

**Signed URLs over bucket public access.** The bucket stays private. Each public lookup generates a V4 signed URL with 15-minute expiry. Citizens can't enumerate DNIs by guessing URLs, and links can't be shared permanently. The existing `gcs_client.py` already implements this correctly (using IAM `signBlob` for Cloud Run, which lacks a local private key).

**Next.js 16 + React 19 + Tailwind 4.** Already in your `package.json`. No new choices.

**Vercel for frontend hosting.** Zero-config deploys, automatic HTTPS, previews on branches, integration with custom domain (`anses.cgtel-retiro.com`).

**Background tasks over synchronous import.** A full semester is up to ~750 PDFs at ~160KB each, taking 3–5 minutes wall-clock at concurrency=10. Holding an HTTP request open for that duration is fragile. The import endpoint returns a job ID immediately; the frontend polls. Robustness against instance death is provided by a stuck-job sweeper that runs on app startup: any import_jobs with status='running' older than 60 minutes is automatically marked failed. The admin sees the failure in the UI and retries with mode='skip_existing', which resumes cleanly thanks to GCS+DB idempotency. This pattern keeps the system Hickey-simple — one process owns the job, state is durable in the DB, recovery is built in via mode semantics — without standing up a real queue (Cloud Tasks, Celery) until volume justifies it.

---

## 5. Data Model

Three tables. Deliberately few.

### 5.1 `semesters`

The lifecycle-bearing entity. One row per semester the consulate has ever imported.

```
semesters
├── id             VARCHAR(16), PK           -- e.g., "2026-S1", "2026-S2"
├── label          VARCHAR(255)              -- e.g., "I Semestre 2026"
├── start_date     DATE                      -- inclusive, e.g., 2026-01-01
├── end_date       DATE                      -- inclusive, e.g., 2026-06-30
├── status         ENUM('active', 'inactive', 'deleted')
├── is_visible     BOOLEAN, default TRUE     -- admin manual override
├── drive_folder_id VARCHAR(255)             -- Drive folder ID used for import
├── created_at     TIMESTAMPTZ
└── updated_at     TIMESTAMPTZ
```

**Why a string PK instead of UUID?** The semester identifier is a natural key with semantic meaning (`2026-S1`), used in GCS paths, UI URLs, and admin mental models. UUIDs would obscure this without gaining anything. Collisions are impossible — there is exactly one `2026-S1` in human history.

**Why both `status` and `is_visible`?** They answer different questions. `status` is a lifecycle state (where in its life is this semester?). `is_visible` is an admin override (is this publicly accessible right now, regardless of lifecycle?). Example: a new semester might be imported but temporarily hidden until the consulate officially announces it — `status='active'`, `is_visible=false`. Merging them into one field conflates two independent axes.

**Why `drive_folder_id` on the semester?** Allows re-imports without re-entering the folder ID. Audit trail of where data came from.

### 5.2 `public_certificates`

One row per PDF available for public lookup.

```
public_certificates
├── id             UUID, PK
├── semester_id    VARCHAR(16), FK → semesters(id), ON DELETE CASCADE
├── dni            VARCHAR(8)                -- normalized, zero-padded, digits only
├── gcs_path       VARCHAR(500)              -- e.g., "public/2026-S1/06897304.pdf"
├── source         ENUM('import', 'manual')  -- Drive import or admin upload
├── is_visible     BOOLEAN, default TRUE     -- per-certificate override
├── file_size      INTEGER                   -- bytes, for display/diagnostics
├── created_at     TIMESTAMPTZ
└── UNIQUE(semester_id, dni)                 -- one cert per DNI per semester
└── INDEX(dni, semester_id)                  -- public lookup path
```

**Why separate from the pipeline's `certificates` table?** The pipeline's `certificates` has concerns this table doesn't share: `batch_citizen_id`, `signature_id`, `unsigned_gcs` vs. `signed_gcs`, `gdrive_file_id`, denormalized names. Merging would force half these columns to be nullable, and the meaning of "what is this row?" would depend on which columns are populated — the model's invariants become implicit. Two tables, each with a single clear purpose, is simpler.

**Why `UNIQUE(semester_id, dni)`?** One DNI can appear in multiple semesters (the same citizen gets a new certificate every six months), but only once per semester. This constraint also makes the import idempotent safely — a re-import on the same folder won't create duplicates.

**Why store `file_size`?** Cheap, useful for admin diagnostics ("why is this PDF 2KB when others are 150KB?"), and helps catch Drive download failures silently producing empty files.

**Effective visibility formula:**
```
certificate is publicly available
  ⇔ semester.status = 'active'
  ∧ semester.is_visible = TRUE
  ∧ certificate.is_visible = TRUE
```

### 5.3 `import_jobs`

Tracks asynchronous Drive → GCS imports.

```
import_jobs
├── id             UUID, PK
├── semester_id    VARCHAR(16), FK → semesters(id), ON DELETE CASCADE
├── drive_folder_id VARCHAR(255)
├── mode           ENUM('skip_existing', 'replace')
├── status         ENUM('pending', 'running', 'completed', 'failed')
├── total_files    INTEGER                   -- discovered in Drive
├── imported_count INTEGER                   -- successfully uploaded to GCS
├── skipped_count  INTEGER                   -- already existed (skip_existing mode)
├── error_count    INTEGER
├── error_details  JSONB                     -- [{dni, filename, error}, ...]
├── started_at     TIMESTAMPTZ
├── completed_at   TIMESTAMPTZ (nullable)
└── INDEX(semester_id, started_at DESC)
```

**Why its own table?** The import is a first-class operation with history, status, and failure modes that matter. Stuffing status into columns on `semesters` would force the semester row to carry import state that may be stale. An import is an event; the semester is an entity. Different lifecycles → different tables.

**Why JSONB for `error_details`?** Errors are heterogeneous (Drive API failures, malformed filenames, GCS upload errors). A flat error table would be overkill. JSONB lets us store the variable shape cleanly and query it when debugging.

### 5.4 What's Deliberately Absent

- **No `users` table.** Single shared admin password, stored hashed in Secret Manager. Same pattern as pipeline repo.
- **No `citizen_visibility` table** (the one in the pipeline repo with `mode` and date ranges). That table solves a problem this system doesn't have — "among multiple certificates for the same DNI across many batches, which are visible?". Here, visibility is per-semester + per-certificate, which two booleans handle fully.
- **No `audit_log` table.** Not in scope for v1. If compliance requires it later, it's additive.

---

## 6. Semester Lifecycle

### 6.1 The State Machine

```
           ┌──────────┐
  create   │          │    next semester         age out
  ────────▶│  active  │──────imported──────▶ inactive ────────▶ deleted
           │          │                                          (hard)
           └──────────┘
```

Three states, two automatic transitions.

### 6.2 Transition Rules

Transitions are **lazy, admin-action-triggered**, not cron-driven. When the admin initiates an import for a new semester:

1. **Create new semester**: status = `active`
2. **Find the most recent semester whose `end_date` is before the new semester's `start_date`** (the "previous semester"). If found and `status = 'active'`, transition it to `inactive`. Its GCS objects and DB records stay; public lookups return nothing.
3. **Find the semester two positions back** (status = `inactive`, further still in the past). If found, transition it to `deleted`: hard-delete all its GCS objects under `public/{semester_id}/` and delete the `public_certificates` rows. The `semesters` row can remain with status `deleted` as a historical marker, or be deleted outright — recommend keeping the row for audit.

### 6.3 Why Lazy Transitions Over Cron

The calendar triggers (01/01, 01/07) in the clarification are the admin's mental model, not necessarily the system's. What actually matters is: *there is a new semester, the old one should step back*. A cron job that fires on 01/01 assumes the new semester was imported exactly on schedule — but the consulate may import it a week late, or early. Tying state transitions to the admin's import action makes the system's state always consistent with what the admin intended, whenever they intended it.

Criticism of this choice: if a semester is imported but the previous one was never imported through this system (bootstrap case, or missed cycle), the transition logic has no "previous" to retire. Handling: idempotent — if no prior active semester is found, skip the demotion step without error. If no "two cycles back" semester is found, skip the deletion step without error.

### 6.4 Manual Overrides

Admin can always:
- Force-set any semester's `status` and `is_visible`
- Force-delete a semester (hard delete now, not waiting for age-out)
- Re-activate an `inactive` semester (e.g., consulate decides to keep the prior semester visible for an extra month)

### 6.5 Import Job Lifecycle

```
    ┌───────────┐
    │  pending  │ (created on POST trigger, before background task picks up)
    └─────┬─────┘
          │
          ▼
    ┌───────────┐    on success    ┌─────────────┐
    │  running  │ ────────────────▶│  completed  │
    └─────┬─────┘                  └─────────────┘
          │
          │ on unhandled error
          │ or stuck-job sweep
          ▼
    ┌───────────┐
    │  failed   │
    └───────────┘
```

A job's `error_details` JSON accumulates per-file failures during the run; if the whole job dies, a final entry is appended explaining the catastrophic cause (or that the sweeper marked it failed for being too old).

---

## 7. DNI Normalization

### 7.1 The Problem

Input DNI formats in the wild:
- `6897304` (raw, no zero padding, no separators)
- `06897304` (zero-padded, no separators)
- `06.897.304` (zero-padded, Argentine dot format — matches filenames in Drive)
- `6.897.304` (dot format without zero padding)
- ` 06897304 ` (with whitespace)
- `06-897-304` (hyphens, rare but possible)

### 7.2 The Rule

A single normalization function, applied at every system boundary:

```
normalize_dni(raw: str) -> str:
    1. Strip all non-digit characters
    2. If result has 7 digits, prepend "0" to make 8
    3. If result has 8 digits, use as-is
    4. If result has any other length, raise ValueError
```

### 7.3 Where It Applies

| Boundary | Input | Output |
|---|---|---|
| Drive filename parsing | `06.897.304.pdf` | `06897304` |
| GCS path construction | `06897304` | `public/2026-S1/06897304.pdf` |
| Public lookup input | `6.897.304` or `6897304` | `06897304` before DB query |
| Admin single upload | whatever admin types | normalized before DB insert |
| DB storage | always the 8-digit normalized form | — |

### 7.4 Why Normalize at Boundaries, Not in DB

The database stores the canonical form. Callers are responsible for normalizing before they write or query. This keeps the DB layer dumb and predictable — no magic string transformations in the ORM. A single `normalize_dni()` utility in `app/services/dni.py` is imported at each boundary.

### 7.5 Historical DNIs (pre-1968, <7 digits)

Not in scope. Current ANSES certificates are all 7–8 digit DNIs. If a 6-digit DNI ever appears, the system raises a validation error and logs it — a human decides what to do.

---

## 8. API Design

### 8.1 Authentication

Same pattern as pipeline repo: single shared admin password, JWT on login, token in `Authorization: Bearer <jwt>` header for all admin endpoints.

```
POST   /api/auth/login              { password }                  → { token }
POST   /api/auth/verify                                           → 204 / 401
```

### 8.2 Semester Management (admin)

```
GET    /api/admin/semesters                                       → [Semester]
POST   /api/admin/semesters         { id, label,                  → Semester
                                      start_date, end_date,
                                      drive_folder_id? }
PATCH  /api/admin/semesters/:id     { status?, is_visible? }      → Semester
DELETE /api/admin/semesters/:id                                   → 204
                                                                    (hard delete:
                                                                     GCS + DB)
```

### 8.3 Import (admin)

```
POST   /api/admin/semesters/:id/import
  body: { drive_folder_id, mode: 'skip_existing' | 'replace' }
  returns: ImportJob (status='pending')
  side effect: background task kicks off

GET    /api/admin/import-jobs/:id                                 → ImportJob
GET    /api/admin/semesters/:id/import-jobs                       → [ImportJob]
```

The import job runs asynchronously. The frontend polls `/api/admin/import-jobs/:id` every 2 seconds until `status ∈ {completed, failed}`.

### 8.4 Certificate Management (admin)

```
GET    /api/admin/certificates?semester_id=X&dni=Y&is_visible=Z   → [Certificate]
                                     (all filters optional)

POST   /api/admin/certificates/upload?replace=false               → Certificate
  (multipart/form-data)
  fields: semester_id, dni, file (PDF)
  creates source='manual' certificate
  returns 409 if (semester_id, dni) exists and replace=false

PATCH  /api/admin/certificates/:id              { is_visible? }           → Certificate
PATCH  /api/admin/certificates/bulk/visibility  { ids: [UUID],            → { affected: int }
                                                  is_visible: bool }
DELETE /api/admin/certificates/:id                                        → 204
                                                                            (hard delete:
                                                                             GCS + DB row)
DELETE /api/admin/certificates/bulk             { ids: [UUID] }           → { affected: int }
```

### 8.5 Public Lookup (no auth)

```
GET    /api/public/certificates?dni=X
  1. Normalize DNI
  2. Find all public_certificates where
     dni = X
     AND semester.status = 'active'
     AND semester.is_visible = true
     AND certificate.is_visible = true
  3. For each match, generate signed URL (15-min expiry)
  4. Return:
     [
       {
         semester_id: "2026-S1",
         semester_label: "I Semestre 2026",
         dni: "06897304",
         download_url: "https://storage.googleapis.com/.../...",
         expires_at: "2026-04-24T14:30:00Z"
       }
     ]
```

**Rate limiting:** Cloud Run's default concurrency and `max-instances=3` provide implicit throttling. Explicit rate limiting per IP is not in scope for v1 — the endpoint reveals no PII beyond the DNI the caller already knows. If abuse emerges, add a simple IP-based limiter later.

### 8.6 Error Contracts

All errors return:
```json
{ "detail": "<human-readable message>", "code": "<machine-readable tag>" }
```

Specific codes for the public endpoint:
- `invalid_dni` — malformed input (wrong length, non-digits after stripping)
- `not_found` — no certificate matching
- `rate_limited` — reserved for future use

---

## 9. Core Services

### 9.1 `services/dni.py`

Pure function. No I/O. Trivial to test.

```python
def normalize_dni(raw: str) -> str:
    """
    Strip non-digits, zero-pad to 8 digits.
    Raises ValueError if result is not 7 or 8 digits.
    """
```

### 9.2 `services/gcs_client.py`

Ported from pipeline repo (it's already correct). Unchanged methods:
- `upload_bytes(gcs_path, data, content_type)`
- `download_bytes(gcs_path)`
- `generate_signed_url(gcs_path, expiry_minutes=15)`

Added methods for this repo:
- `delete_prefix(prefix: str) -> int` — bulk delete all objects under a prefix, returns count. Used on semester hard-delete.
- `object_exists(gcs_path: str) -> bool` — used by import's `skip_existing` mode.

### 9.3 `services/drive_importer.py`

The heart of the import flow.

```python
class DriveImporter:
    def __init__(self, drive_service, gcs_client, db_session):
        ...

    async def run_import(
        self,
        job_id: UUID,
        semester_id: str,
        drive_folder_id: str,
        mode: Literal['skip_existing', 'replace'],
    ) -> None:
        """
        1. Update job status to 'running'
        2. Recursively discover all PDF files under the folder
        3. Update job.total_files
        4. For each file (with bounded concurrency):
             a. Extract DNI from filename → normalize
             b. If mode='skip_existing' and public_certificates
                (semester_id, dni) exists: skip, increment skipped_count
             c. Download PDF bytes from Drive
             d. Validate it's a real PDF (starts with %PDF-)
             e. Upload to GCS at public/{semester_id}/{dni}.pdf
             f. Insert public_certificates row
             g. Increment imported_count
           On error: append to error_details, increment error_count, continue
        5. Update job status to 'completed' (or 'failed' if total errors > threshold)
        """
```

**Concurrency:** Use `asyncio.Semaphore(10)` to limit concurrent Drive downloads + GCS uploads to 10. Prevents hammering either API while still parallelizing meaningfully.

**Drive folder traversal:** Drive API's `files.list` supports `q='<parent_id>' in parents and trashed=false`. Recurse into subfolders (mimeType `application/vnd.google-apps.folder`), collect PDFs (mimeType `application/pdf`).

**Filename → DNI extraction:**
```
"06.897.304.pdf" → strip ".pdf" → "06.897.304" → normalize_dni → "06897304"
"06.437.282.PDF" → case-insensitive extension strip → same
"6.897.304.pdf"  → normalize_dni zero-pads → "06897304"
"README.pdf"     → normalize_dni raises ValueError → recorded as error, skipped
```

**Why validate PDF magic bytes?** Drive API can return empty/corrupt payloads silently in edge cases. Catching this early puts the problem in `error_details` where the admin sees it, instead of a citizen downloading a broken PDF months later.

### 9.4 `services/semester_service.py`

Encapsulates the lifecycle state machine.

```python
class SemesterService:
    async def create_with_lifecycle(
        self,
        new_semester: SemesterCreate,
    ) -> Semester:
        """
        Atomically:
        1. Insert new semester (status='active')
        2. Find previous active semester by date → demote to 'inactive'
        3. Find semester two cycles back (status='inactive') → hard-delete
        Wrapped in a single DB transaction. GCS deletions happen after commit
        (best-effort; orphaned GCS objects are handled by a reconciler — see 9.5).
        """
```

### 9.5 Orphan Reconciler (Optional v1.1)

If GCS deletions fail after DB commit (network hiccup, quota), we end up with orphaned GCS objects under deleted semesters. A simple reconciler can be added later:

```
For each top-level prefix in public/:
  If no semester row with that ID exists → delete the prefix
```

Not in v1 — log the failure, alert the admin, they can run it manually.

### 9.6 `services/secret_manager.py`

Ported from pipeline repo. Loads secrets at startup:
- `jwt_secret` → signs JWTs
- `admin_password_hash` → bcrypt hash for login comparison

---

## 10. Frontend

### 10.1 `/certificados` (Public Page)

Single page. Spanish only. Institutional look, matching consulate identity.

**Layout:**
- Header: consulate logo, Spanish "Consulado General de la República Argentina en Tel Aviv", small subtitle "Certificados de Supervivencia".
- Main content: centered card with
  - Instruction text: "Ingrese su DNI para descargar su certificado de supervivencia."
  - DNI input field (accepts any format; real-time client-side normalization preview).
  - "Consultar" button.
- Results area (below search):
  - Loading state while fetching.
  - Success: one card per certificate, showing semester label, DNI, and "Descargar" button (opens signed URL in new tab).
  - Empty: "No se encontraron certificados asociados a este DNI. Verifique el número ingresado o contacte al consulado."
  - Error: generic "Ocurrió un error. Intente nuevamente."
- Footer: consulate contact info (address, phone, email).

**State:** Local component state only. No global store needed. `useState` for DNI input, loading, results.

**Accessibility:** Semantic HTML. Proper labels. Keyboard-navigable. The consulate serves elderly citizens — don't assume mouse use.

### 10.2 `/admin/login`

Single password field + "Ingresar" button. On success: store JWT in `sessionStorage`, redirect to `/admin`. On failure: show error.

Why `sessionStorage` over `localStorage`? Token disappears on tab close. Better default for a shared consulate computer. Admin can always log in again.

### 10.3 `/admin`

Auth guard: on mount, call `/api/auth/verify`. If 401, redirect to `/admin/login`.

**Layout:** Top navigation with tabs, logout button. Below: tab content.

**Tab 1 — Semesters (default)**

Table:
| ID | Label | Dates | Status | Visible | Actions |
|---|---|---|---|---|---|
| 2026-S1 | I Semestre 2026 | 2026-01-01 → 2026-06-30 | active | ✓ | [Import] [Toggle] [Delete] |
| 2025-S2 | II Semestre 2025 | 2025-07-01 → 2025-12-31 | inactive | ✓ | [Toggle] [Delete] |

Above the table: **"+ Nuevo Semestre"** button → modal:
- ID (e.g., `2026-S2`) — with format hint
- Label (e.g., `II Semestre 2026`)
- Start date, End date (date pickers)
- Drive folder ID (optional at creation, required at import)
- Submit → creates semester (status=active, triggers lifecycle transitions)

**"Import"** action → modal:
- Drive folder ID (pre-filled from semester if set)
- Mode: radio — "Skip existing" (default) | "Replace all"
- Submit → POSTs to `/api/admin/semesters/:id/import`
- Switch to progress view: live polling of job status, progress bar (imported+skipped+errored / total), and live-updating error list

**Tab 2 — Certificates**

Semester selector dropdown. Below:
- Search bar: filter by DNI
- Visibility filter: All / Visible / Hidden
- **Bulk selection:** checkboxes per row, "Select all" checkbox in header
- **Bulk actions bar** (appears when ≥1 row selected): "Ocultar seleccionados" / "Mostrar seleccionados" / "Eliminar seleccionados"
- Table:
  | ☐ | DNI | Source | Visible | Size | Created | Actions |
  |---|---|---|---|---|---|---|
  | ☐ | 06897304 | import | ✓ | 158 KB | 2026-02-24 | [Toggle] [Download] [Delete] |
  | ... | | | | | | |

Per-row actions remain available for one-off changes. Bulk actions are the efficient path when the admin needs to hide, show, or delete many certificates at once (e.g., "hide all certificates where the citizen reported an issue").

Above table: **"+ Subir Certificado Manualmente"** button → modal:
- Semester selector (required, explicit — no implicit default)
- DNI input (normalized on blur)
- File picker (PDF only, client-side validation: starts with `%PDF-`)
- Submit → multipart POST. On 409 conflict (DNI already exists in that semester): inline confirmation "Ya existe un certificado para este DNI en este semestre. ¿Reemplazar?" → re-POSTs with `replace=true`.

**Download** action: admin version — fetches a signed URL and opens it. Same endpoint the public uses, bypassing visibility filters.

### 10.4 State Management

Deliberately lightweight:
- Page-level state with `useState` + `useEffect`
- `fetch` directly, no React Query / SWR in v1 (overkill for this surface)
- Auth token passed via a small `api.ts` helper that injects the `Authorization` header and redirects to login on 401

### 10.5 Styling

Tailwind 4 (already in `package.json`). No UI component library in v1 — handcrafted components keep the surface small and the bundle lean. If the admin UI grows substantially, consider `shadcn/ui` later.

---

## 11. Security

| Concern | Measure |
|---|---|
| Admin password | Hashed with bcrypt in Secret Manager. Never sent to frontend. Short-lived JWT (24h) issued on login. |
| JWT | HS256 signed with secret from Secret Manager. Verified on every admin endpoint. |
| GCS bucket | Private. No public read access. Downloads exclusively via V4 signed URLs with 15-min expiry. |
| Signed URL generation | Uses IAM `signBlob` (Cloud Run has no private key locally). Requires `roles/iam.serviceAccountTokenCreator` on the service account itself. |
| Drive folder access | Granted explicitly to `anses-backend@...` service account as "Viewer". No OAuth consent flow, no user tokens. |
| Drive API scope | Read-only (`https://www.googleapis.com/auth/drive.readonly`). The service account cannot modify the consulate's Drive. |
| Public endpoint | No auth, no rate limiting in v1. Accepts only DNI; returns only certificates the caller is entitled to. No enumeration of other DNIs possible. |
| CORS | Allowlist: `https://anses.cgtel-retiro.com` + localhost for dev. Configured via `FRONTEND_URL` env var. |
| HTTPS | Enforced by Cloud Run and Vercel automatically. |
| SQL injection | All queries through SQLAlchemy parameterized statements. No raw SQL. |
| Logging | DNIs and certificate IDs logged for debugging. No other PII. No passwords, no JWT contents, no signed URLs. |
| Stale import jobs | Stuck-job sweeper on app startup marks any running jobs older than 60 minutes as failed. Threshold configurable via `stuck_job_threshold_minutes`. |

### 11.1 Threat Model

**Who might attack?**
- Script kiddies enumerating DNIs to download other people's certificates. Mitigated by: DNI space is 10⁸, most are unassigned; short-lived signed URLs (can't be shared permanently); no PII beyond the certificate itself.
- Someone who gets the admin password. Mitigated by: bcrypt hash, short JWT expiry, no way to escalate from admin → GCP project admin.
- Compromised service account. Mitigated by: least-privilege IAM (only `Storage Object Admin` on one bucket, `cloudsql.client`, Drive read-only on one folder). Still serious, but blast radius is bounded.

**What's intentionally not defended?**
- A citizen being social-engineered to reveal their own DNI. Out of scope — this happens before the system is involved.
- Denial of service. Cloud Run auto-scales to `max-instances=3`; beyond that, lookups get slower but don't fail catastrophically. Not a worthwhile target anyway.

---

## 12. Configuration & Environment

### 12.1 Secret Manager Secrets

```
anses_jwt_secret              -- HMAC key for JWT signing (REUSED from pipeline)
anses_admin_password_hash     -- bcrypt hash of admin password (REUSED from pipeline)
anses_public_db_url           -- Cloud SQL connection string for this service (NEW)
```

Reuses existing `anses_jwt_secret` and `anses_admin_password_hash` from pipeline repo (same admin, same token scheme).

**Naming convention.** Secrets specific to this system use the `anses_public_*` prefix to distinguish them from the pipeline repo's `anses_*` secrets and from an unrelated older project's ALL_CAPS secrets in the same Secret Manager. Shared secrets (the JWT signing key and the admin password hash) keep their existing pipeline-era names — same admin, same token scheme, no reason to duplicate.

### 12.2 Environment Variables (Cloud Run)

```
ENVIRONMENT=production
FRONTEND_URL=https://anses.cgtel-retiro.com
DATABASE_URL=postgresql+asyncpg://anses_user:PASSWORD@/anses_certs?host=/cloudsql/agentinian-consulate-in-israel:me-west1:anses-db
GCS_BUCKET_NAME=anses-certificates
GCP_PROJECT_ID=agentinian-consulate-in-israel
JWT_SECRET=<from secret manager>
ADMIN_PASSWORD_HASH=<from secret manager>
DRIVE_IMPORT_CONCURRENCY=10
IMPORT_PROGRESS_FLUSH_EVERY_FILES=10
IMPORT_PROGRESS_FLUSH_EVERY_SECONDS=5.0
STUCK_JOB_THRESHOLD_MINUTES=60
PDF_MIN_BYTES=1024
PDF_MAX_BYTES=10485760
```

### 12.3 IAM Permissions Needed

Service account `anses-backend@agentinian-consulate-in-israel.iam.gserviceaccount.com`:
- `roles/storage.objectAdmin` on bucket `anses-certificates` ✓ (already granted)
- `roles/cloudsql.client` on instance `anses-db` ✓ (already granted)
- `roles/secretmanager.secretAccessor` on the three secrets above
- `roles/iam.serviceAccountTokenCreator` on itself (for signed URL generation)
- Viewer access on the consulate's Drive folder (granted by user in Drive UI, not IAM)

### 12.4 Cloud Run Deployment Command

```bash
gcloud run deploy anses-api \
  --source=. \
  --project=agentinian-consulate-in-israel \
  --region=me-west1 \
  --service-account=anses-backend@agentinian-consulate-in-israel.iam.gserviceaccount.com \
  --allow-unauthenticated \
  --memory=512Mi --cpu=1 \
  --max-instances=3 \
  --min-instances=0 \
  --timeout=600 \
  --add-cloudsql-instances=agentinian-consulate-in-israel:me-west1:anses-db \
  --set-secrets="JWT_SECRET=anses_jwt_secret:latest,ADMIN_PASSWORD_HASH=anses_admin_password_hash:latest,DATABASE_URL=anses_db_url_api:latest" \
  --set-env-vars="ENVIRONMENT=production,FRONTEND_URL=https://anses.cgtel-retiro.com,GCS_BUCKET_NAME=anses-certificates,GCP_PROJECT_ID=agentinian-consulate-in-israel"
```

---

## 13. Infrastructure & Costs

| Component | Monthly Cost |
|---|---|
| Cloud Run (`anses-api`) | ~$0–2 (scales to zero, sporadic traffic) |
| Cloud SQL (shared with pipeline) | $0 marginal (already provisioned) |
| GCS storage | ~$0.50 (1–2 GB of PDFs at $0.020/GB) |
| GCS operations | ~$0.10 (low request volume) |
| Secret Manager | ~$0.06 per secret (3 secrets = $0.18) |
| Egress | ~$0.12/GB; citizen downloads ~75 × 160KB × 2 semesters = ~24 MB/semester, negligible |
| Vercel (frontend) | $0 (Hobby tier sufficient for this traffic) |
| **Total marginal** | **~$1–3/month** |

This system adds essentially nothing to the existing cost envelope.

---

## 14. Build Roadmap

Eight phases. Each phase produces a testable unit.

### Phase 1: Repo Bootstrap
- Initialize `anses-public-api` repo
- Python 3.12 + Poetry or `pip-tools` (match pipeline repo's choice)
- FastAPI skeleton: `app/main.py`, routers directory, schemas directory
- Alembic init + initial migration with three tables
- `config.py`, `database.py`, `auth.py` ported from pipeline repo (trimmed)
- `gcs_client.py` ported from pipeline repo (enhanced with `delete_prefix`, `object_exists`)
- Dockerfile (`python:3.12-slim` base)
- Local dev setup: `.env.example`, README with setup steps
- **Testable:** Can run locally, hit `/health`, hit DB, hit GCS, hit Drive API with service account creds

### Phase 2: Core Services
- `services/dni.py` with `normalize_dni()` + unit tests
- `services/drive_importer.py` (discovery + filename parsing, no upload yet)
- `services/semester_service.py` (lifecycle state machine) + unit tests
- **Testable:** Can enumerate a Drive folder and print the DNIs found. State machine transitions work in tests.

### Phase 3: Admin API + Public API + Importer ✅ COMPLETE

All HTTP endpoints implemented and tested. 78 unit tests passing. App loads with 18 routes / 18 operations. Auth, CORS, error handling, and Drive importer all working with fakes. Real integration testing pending Phase 7.

- `routers/auth.py`, `routers/admin/semesters.py`, `routers/admin/certificates.py`, `routers/admin/imports.py`, `routers/public.py`
- `services/drive_importer.py` — full Drive walk, download, GCS upload, batched progress flush, stuck-job sweeper
- `app/auth.py`, `app/errors.py`, `app/main.py`, `app/schemas/`
- Background task integration; import lock (409 if another job already running)

### Phase 4: Public API ✅ COMPLETE (merged into Phase 3)

- `routers/public.py` with DNI lookup + signed URL generation
- **Testable:** Lookup returns correct signed URLs for visible certificates, empty array for invisible/missing.

### Phase 5: Frontend Scaffold
- Initialize `anses-public-frontend` if not exists, or clean the existing skeleton
- `app/certificados/page.tsx`: DNI input + lookup + download
- `app/admin/login/page.tsx`: login form
- `app/admin/page.tsx`: tab shell with auth guard
- Shared `lib/api.ts`: fetch wrapper with JWT injection and 401 redirect
- **Testable:** Public page works against local backend. Admin login works.

### Phase 6: Admin UI
- Semesters tab: table, create modal, lifecycle actions
- Import modal with progress polling
- Certificates tab: list, filter, upload modal, visibility toggle
- **Testable:** Full semester lifecycle executed via UI. Manual certificate upload works.

### Phase 7: Deployment
- Deploy backend to Cloud Run (`anses-api`)
- Deploy frontend to Vercel at `anses.cgtel-retiro.com`
- Configure CORS
- Populate Secret Manager (if not reusing pipeline secrets)
- Share Drive folder with service account
- **Testable:** End-to-end from `anses.cgtel-retiro.com/certificados` to signed GCS download.

### Phase 8: Real Import + Handoff
- Import the 2026-S1 Drive folder for real
- Verify sample downloads work
- Walk consulate staff through admin UI
- Document: admin user manual (Spanish), runbook for semester rollover
- **Deliverable:** Live system, documented, with one real semester loaded.

---

## Resolved Decisions

1. **Semester two-back deletion** — The `semesters` row is preserved as an audit trail with `status='deleted'`. Only the GCS objects and `public_certificates` rows are hard-deleted.
2. **Manual certificate upload requires explicit `semester_id`** — Admin picks the target semester in the upload form. No implicit "current semester" fallback.
3. **Same-DNI re-upload (manual)** — Errors by default (409 Conflict). A `replace=true` query parameter on `POST /api/admin/certificates/upload` enables intentional overwrite. Overwrite replaces both the GCS object and the DB row (preserving the row's `id` and `created_at`).
4. **Bulk per-certificate visibility management** — The admin certificates tab supports multi-select with a bulk "Hide selected" / "Show selected" action, in addition to per-row toggles. See §10.3 Tab 2.

## Future Considerations

- **Cron-based lifecycle transitions** — The current design transitions semesters on admin import action. A future enhancement may add a scheduled job (Cloud Scheduler → Cloud Run endpoint) that independently retires the previous semester at midnight on 01/01 and 01/07. When added, both triggers (admin action and cron) should converge to the same state — the state machine remains the source of truth; the cron is just another input.

---

*End of PRD.*