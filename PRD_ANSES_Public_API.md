# PRD: ANSES Public Certificate Distribution System

**Repo:** `anses-public-api` (backend) + `anses-public-frontend` (frontend)
**Status:** Draft v3 — revised visibility model (cert-level wins; semester-level becomes a bulk cascade)
**Last updated:** April 27, 2026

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
11. [Pipeline Integration (Webhook)](#11-pipeline-integration-webhook)
12. [Security](#12-security)
13. [Configuration & Environment](#13-configuration--environment)
14. [Infrastructure & Costs](#14-infrastructure--costs)
15. [Build Roadmap](#15-build-roadmap)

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

One sentence: **An admin imports a semester's PDFs from Google Drive into Google Cloud Storage — typically auto-triggered by the pipeline webhook on batch completion — and a public web page lets any Argentine citizen retrieve their certificate by entering their DNI.**

Four capabilities:

1. **Import** — System pulls all PDFs from a Drive folder, uploads them to GCS under a semester key, and registers each in the database. Triggered by the pipeline webhook (default) or the admin UI (manual override).
2. **Lookup** — Public citizen enters DNI on a web page; system returns a time-limited signed download URL for their certificate.
3. **Manage visibility** — Admin can hide a whole semester or a single certificate from public view without deleting data.
4. **Lifecycle** — Semester transitions (active → inactive → deleted) are driven automatically by the pipeline webhook (or by admin actions), not manual bookkeeping.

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
| Internal webhook secret (`anses_internal_webhook_secret`) | Shared | Held by all 3 local pipeline machines + this Cloud Run service. Authenticates the pipeline → public_api batch-completed notification (see §11). |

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
│  │      ▲         SemesterService  │            │      │
│  │      │         GCSClient        │            │      │
│  │      │                          │            │      │
│  │      │ POST /api/internal/      │            │      │
│  │      │ batch-completed          │            │      │
│  │      │ (Bearer-authenticated)   │            │      │
│  └──────┼──────────┬───────────────┼────────────┘      │
│         │          │               │                   │
│         │          ▼               ▼                   │
│         │     Cloud SQL     GCS Bucket                  │
│         │     (Postgres)    (PDFs + signed URLs)        │
│         │     shared        │                           │
│         │     instance)     │                           │
│         │                   ▼                           │
│         │           Google Drive API                    │
│         │      (read-only, service account auth)        │
└─────────┼──────────────────┬─────────────────────────┬─┘
          │                  │                         │
          │ webhook on       │ folder shared           │
          │ batch completion │ with service account    │
          │                  │                         │
   ┌──────┴────────┐         ▼                         │
   │  3 LOCAL      │  ┌─────────────────────────────┐  │
   │  CONSUL PCs   │  │  Consulate's Google Drive   │  │
   │  (anses-      │  │  Certificados de            │  │
   │   backend     │  │   Supervivencia/            │  │
   │   pipeline)   │  │    └── 2026/                │  │
   └───────────────┘  │        └── I SEMESTRE 2026/ │◀─┘
                      │            └── DNI 00.000…/ │
                      │                └── *.pdf    │
                      └─────────────────────────────┘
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

**Why both `status` and `is_visible`?** They answer different questions. `status` is the lifecycle state (where in its life is this semester?). `is_visible` is the *current setting of the semester-level bulk switch* — toggling it cascades the same value to every cert in the semester (see §5.2). Storing it on the semester row preserves the admin's last bulk-action intent and supports the cascade-on-change rule (a PATCH that doesn't change the value is a no-op, no cascade fires). It is **not** read by the public lookup query — the cert-level `is_visible` is the sole determinant of public visibility. See §5.2 for the full predicate and §8.2 for cascade behavior.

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
  ∧ certificate.is_visible = TRUE
```

**Why is `semester.is_visible` not in the predicate?** The cert-level field is the sole determinant of public visibility. The semester-level toggle exists as a bulk-action affordance: when the admin flips `semester.is_visible`, the new value cascades onto `certificate.is_visible` for every cert in that semester, in the same DB transaction (see §8.2). This means the admin can hide an entire semester with one click, then surgically expose one cert (e.g., for a citizen who lost their certificate from an old semester) by flipping that single cert's `is_visible` back to `TRUE`. The cert-level override survives until the next semester-level flip, at which point the cascade overwrites it — accepted behavior, since the consulate's workflow doesn't re-flip old semesters in practice.

The earlier model used an AND of all three fields (`semester.status='active' ∧ semester.is_visible ∧ cert.is_visible`). That made the semester-level switch a hard master kill switch, which prevented surgical per-cert exposure of certs in a hidden semester — the use case the consulate actually needed.

**Pre-deploy data audit (one-time, on transition to this model).** Under the old AND-predicate, a cert with `is_visible=TRUE` could be hidden by its semester having `is_visible=FALSE`. Under the new predicate, that same cert becomes publicly available. **Any deploy of this change must first audit the DB for at-risk rows:**

```sql
SELECT s.id, COUNT(c.id) AS at_risk_certs
FROM semesters s
JOIN public_certificates c ON c.semester_id = s.id
WHERE s.is_visible = FALSE AND c.is_visible = TRUE
GROUP BY s.id;
```

Any rows returned represent certs that will become unexpectedly public after the migration. The cascade behavior in the new PATCH handler ensures consistency *going forward*, but doesn't retroactively reconcile pre-existing inconsistent state. Resolution paths, in order of preference:

1. **Reconcile to the semester's stated visibility** (most common case): run a one-time `UPDATE public_certificates SET is_visible=FALSE WHERE semester_id IN (<list of hidden semesters>)`. This makes the cert rows match the admin's last semester-level intent.
2. **Reconcile in the other direction**, if the admin actually wants those certs visible: flip the semester to `is_visible=TRUE` (the cascade in the new handler will then propagate `TRUE` to all certs in that semester).
3. **Per-row decision**, if there's mixed intent within a single hidden semester.

Skipping this check risks a privacy regression — certs the admin believed were hidden suddenly becoming public on deploy. It's a five-minute query; run it.

### 5.3 `import_jobs`

Tracks asynchronous Drive → GCS imports.

```
import_jobs
├── id                UUID, PK
├── semester_id       VARCHAR(16), FK → semesters(id), ON DELETE CASCADE
├── drive_folder_id   VARCHAR(255)
├── mode              ENUM('skip_existing', 'replace')
├── status            ENUM('pending', 'running', 'completed', 'failed')
├── triggered_by      ENUM('admin', 'pipeline_webhook')   -- audit / diagnostics
├── pipeline_batch_id UUID                                -- nullable; set when triggered by webhook
├── total_files       INTEGER                   -- discovered in Drive
├── imported_count    INTEGER                   -- successfully uploaded to GCS
├── skipped_count     INTEGER                   -- already existed (skip_existing mode)
├── error_count       INTEGER
├── error_details     JSONB                     -- [{dni, filename, error}, ...]
├── started_at        TIMESTAMPTZ
├── completed_at      TIMESTAMPTZ (nullable)
└── INDEX(semester_id, started_at DESC), INDEX(pipeline_batch_id)
```

**Why its own table?** The import is a first-class operation with history, status, and failure modes that matter. Stuffing status into columns on `semesters` would force the semester row to carry import state that may be stale. An import is an event; the semester is an entity. Different lifecycles → different tables.

**Why JSONB for `error_details`?** Errors are heterogeneous (Drive API failures, malformed filenames, GCS upload errors). A flat error table would be overkill. JSONB lets us store the variable shape cleanly and query it when debugging.

**Why `triggered_by` and `pipeline_batch_id`?** When the import was kicked off by the pipeline webhook (the default flow — see §11), we want a clean audit trail back to the originating batch. The pipeline's `webhook_deliveries` table holds the outbound side; `import_jobs.pipeline_batch_id` is the inbound side. Together they give us bidirectional traceability for any batch.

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

Transitions are **lazy, action-triggered**, not cron-driven. Two trigger paths converge to the same lifecycle logic:

- **Default path — pipeline webhook:** When the pipeline finishes a batch, it POSTs to `/api/internal/batch-completed` (see §11). The webhook handler ensures the target semester exists (creating it if needed), then runs the lifecycle transitions below.
- **Override path — admin UI:** When the admin manually creates a new semester through the admin panel, the same lifecycle logic runs.

In both cases:

1. **Ensure new semester exists**: status = `active`. If it already exists, leave it alone.
2. **Find the most recent semester whose `end_date` is before the new semester's `start_date`** (the "previous semester"). If found and `status = 'active'`, transition it to `inactive`. Its GCS objects and DB records stay; public lookups return nothing.
3. **Find the semester two positions back** (status = `inactive`, further still in the past). If found, transition it to `deleted`: hard-delete all its GCS objects under `public/{semester_id}/` and delete the `public_certificates` rows. The `semesters` row can remain with status `deleted` as a historical marker, or be deleted outright — recommend keeping the row for audit.

### 6.3 Why Lazy Transitions Over Cron

The calendar triggers (01/01, 01/07) are the consul's mental model, not necessarily the system's. What actually matters is: *there is a new semester, the old one should step back*. A cron job that fires on 01/01 assumes the new semester was imported exactly on schedule — but the consulate may run the batch a week late or early. Tying state transitions to the actual batch event (whether webhook-driven or admin-driven) makes the system's state always consistent with what actually happened, whenever it happened.

Criticism of this choice: if a semester is registered for the first time but the previous one was never imported through this system (bootstrap case, or missed cycle), the transition logic has no "previous" to retire. Handling: idempotent — if no prior active semester is found, skip the demotion step without error. If no "two cycles back" semester is found, skip the deletion step without error.

### 6.4 Manual Overrides

Admin can always:
- Force-set any semester's `status` (the field is independent of `is_visible`)
- Toggle any semester's `is_visible` — this is a **bulk action** that cascades the new value to every cert in the semester (see §8.2)
- Toggle any individual cert's `is_visible` — surgical override, takes effect immediately, survives until the next semester-level cascade
- Force-delete a semester (hard delete now, not waiting for age-out)
- Re-activate an `inactive` semester (e.g., consulate decides to keep the prior semester visible for an extra month — note: this changes `status`, not `is_visible`; if the certs were cascaded to `is_visible=FALSE`, re-activating `status` alone won't make them publicly available again)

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

**Cascade behavior on PATCH `is_visible`.** When the request body changes the value of `semester.is_visible` (i.e., the new value differs from the current stored value), the handler issues a single bulk `UPDATE` against `public_certificates`, setting `is_visible` to the new value for every cert in that semester. The semester update and the cascade run in the same DB transaction — both commit or both roll back. A PATCH that includes `is_visible` with a value matching the current state is a no-op for the cascade (no cert rows are touched, no `updated_at` bumps fire). The cascade is bidirectional: flipping the semester ON cascades `TRUE`; flipping OFF cascades `FALSE`. Cert-level overrides applied between cascades are intentionally overwritten on the next cascade.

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

Note that `semester.is_visible` is **not** part of this predicate — see §5.2 for the rationale and the cascade model that maintains data consistency.

**Rate limiting:** Cloud Run's default concurrency and `max-instances=3` provide implicit throttling. Explicit rate limiting per IP is not in scope for v1 — the endpoint reveals no PII beyond the DNI the caller already knows. If abuse emerges, add a simple IP-based limiter later.

### 8.6 Internal Webhook (pipeline-to-public_api)

```
POST   /api/internal/batch-completed
  Headers: Authorization: Bearer <ANSES_INTERNAL_WEBHOOK_SECRET>
  Body:    { batch_id, drive_folder_id, semester_id, completed_at, certificate_count }
  Returns: 202 Accepted, { import_job_id }
```

Authenticated by a shared secret in Secret Manager — distinct from JWT-based admin auth. See §11 for the full contract and behavior.

### 8.7 Error Contracts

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

The **Visible** column is a binary checkbox bound to `semester.is_visible`. Toggling it triggers a backend cascade that writes the new value to every cert in that semester (see §8.2). Cert-level overrides applied via Tab 2 are intentionally overwritten on the next cascade — accepted behavior given the consulate's workflow rarely re-flips old semesters at the semester level.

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

## 11. Pipeline Integration (Webhook)

### 11.1 The Contract

The `anses-backend` pipeline runs locally on three consul workstations (residential IPs, to bypass Imperva). When a batch completes — meaning all signed PDFs are in the consulate's Drive folder — the pipeline POSTs a notification to this system:

```
POST  /api/internal/batch-completed
Headers:
  Authorization: Bearer <ANSES_INTERNAL_WEBHOOK_SECRET>
  Content-Type: application/json

Body:
{
  "batch_id":          "uuid-from-pipeline-db",
  "drive_folder_id":   "1AbCdEf...",
  "semester_id":       "2026-S1",
  "completed_at":      "2026-04-24T14:30:00Z",
  "certificate_count": 75
}

Response 202 Accepted:
{
  "import_job_id":     "uuid-from-public-api"
}
```

This is the default path that makes new certificates visible to citizens. The admin UI's manual import flow remains as an override — for re-imports, fixing botched imports, or bootstrap cases.

### 11.2 Handler Behavior

```
1. Verify Authorization header against ANSES_INTERNAL_WEBHOOK_SECRET.
   On mismatch: 401 with code='unauthorized'.

2. Validate body shape (semester_id format, drive_folder_id non-empty, etc.).
   On invalid: 400 with code='invalid_payload'.

3. Look up semester by id.
   If not found:
     a. Derive label from semester_id (e.g., "2026-S1" → "I Semestre 2026")
     b. Derive start_date / end_date from semester_id
        ("2026-S1" → start=2026-01-01, end=2026-06-30;
         "2026-S2" → start=2026-07-01, end=2026-12-31)
     c. Create row: status='active', is_visible=true, drive_folder_id=<from body>

4. Run SemesterService lifecycle transitions:
   - Previous active semester (by date) → 'inactive'
   - Two-cycles-back semester → hard-delete (GCS + DB)
   (Idempotent if the system has no prior history.)

5. Create import_jobs row:
   - mode='skip_existing'
   - triggered_by='pipeline_webhook'
   - pipeline_batch_id=<from body>
   - status='pending'

6. Kick off the existing async import background task (DriveImporter.run_import).

7. Respond 202 with import_job_id.
```

The handler is deliberately fast (no I/O blocking on the actual import). The pipeline gets a quick acknowledgment; the heavy work happens asynchronously.

### 11.3 Idempotency

The pipeline retries on transient failure (3 attempts, exponential backoff). The handler must be safe under retry:

- **Same semester, second call:** step 3 sees the existing row, doesn't recreate. Step 4 lifecycle transitions are idempotent (previous semester might already be `inactive`; that's fine). Step 5 creates a fresh `import_jobs` row — this is correct behavior, since each retry is logically a new import attempt. Step 6 runs another import in `skip_existing` mode, which finds all the GCS objects already there and exits cleanly with `skipped_count = total_files`.

- **Crash between step 5 and step 6:** the `import_jobs` row exists in `pending` status forever. The stuck-job sweeper (already specified for admin-initiated imports) handles this — any `pending` or `running` job older than the threshold is marked failed.

### 11.4 What This Section Does Not Cover

The pipeline-side concerns (when to send the webhook, retry policy, failure surfaces in the local admin UI, the `webhook_deliveries` table that holds the outbound audit log) are specified in `PRD_ANSES_System.md` §11. This section documents only the receiving end.

---

## 12. Security

| Concern | Measure |
|---|---|
| Admin password | Hashed with bcrypt in Secret Manager. Never sent to frontend. Short-lived JWT (24h) issued on login. |
| JWT | HS256 signed with secret from Secret Manager. Verified on every admin endpoint. |
| Internal webhook secret | 32-byte random in Secret Manager (`anses_internal_webhook_secret`). Required as `Authorization: Bearer <secret>` on `/api/internal/batch-completed`. Verified by constant-time comparison; failures return 401 with no body to avoid timing oracles. Distinct from JWT — the webhook is a service-to-service call, not a user session. |
| GCS bucket | Private. No public read access. Downloads exclusively via V4 signed URLs with 15-min expiry. |
| Signed URL generation | Uses IAM `signBlob` (Cloud Run has no private key locally). Requires `roles/iam.serviceAccountTokenCreator` on the service account itself. |
| Drive folder access | Granted explicitly to `anses-backend@...` service account as "Viewer". No OAuth consent flow, no user tokens. |
| Drive API scope | Read-only (`https://www.googleapis.com/auth/drive.readonly`). The service account cannot modify the consulate's Drive. |
| Public endpoint | No auth, no rate limiting in v1. Accepts only DNI; returns only certificates the caller is entitled to. No enumeration of other DNIs possible. |
| CORS | Allowlist: `https://anses.cgtel-retiro.com` + localhost for dev. Configured via `FRONTEND_URL` env var. The `/api/internal/*` endpoints are not in CORS scope (server-to-server only). |
| HTTPS | Enforced by Cloud Run and Vercel automatically. |
| SQL injection | All queries through SQLAlchemy parameterized statements. No raw SQL. |
| Logging | DNIs and certificate IDs logged for debugging. No other PII. No passwords, no JWT contents, no signed URLs, no webhook secrets. |
| Stale import jobs | Stuck-job sweeper on app startup marks any running jobs older than 60 minutes as failed. Threshold configurable via `stuck_job_threshold_minutes`. |

### 12.1 Threat Model

**Who might attack?**
- Script kiddies enumerating DNIs to download other people's certificates. Mitigated by: DNI space is 10⁸, most are unassigned; short-lived signed URLs (can't be shared permanently); no PII beyond the certificate itself.
- Someone who gets the admin password. Mitigated by: bcrypt hash, short JWT expiry, no way to escalate from admin → GCP project admin.
- Compromised service account. Mitigated by: least-privilege IAM (only `Storage Object Admin` on one bucket, `cloudsql.client`, Drive read-only on one folder). Still serious, but blast radius is bounded.
- Webhook secret leak. An attacker with the secret can POST fake batch-completed notifications, triggering import jobs that pull from a Drive folder of their choosing. But: the import only succeeds if the service account has access to that folder, and the consulate's service account is only granted access to their own Drive. The blast radius is "spurious empty/failed import jobs" — visible to admin, not citizen-facing. Rotate the secret annually.

**What's intentionally not defended?**
- A citizen being social-engineered to reveal their own DNI. Out of scope — this happens before the system is involved.
- Denial of service. Cloud Run auto-scales to `max-instances=3`; beyond that, lookups get slower but don't fail catastrophically. Not a worthwhile target anyway.

---

## 13. Configuration & Environment

### 13.1 Secret Manager Secrets

```
anses_jwt_secret                  -- HMAC key for JWT signing (REUSED from pipeline)
anses_admin_password_hash         -- bcrypt hash of admin password (REUSED from pipeline)
anses_db_url               -- Cloud SQL connection string for this service
anses_internal_webhook_secret     -- 32-byte random; verifies pipeline → public_api webhook (NEW; SHARED with pipeline)
```

Reuses existing `anses_jwt_secret` and `anses_admin_password_hash` from pipeline repo (same admin, same token scheme). The new `anses_internal_webhook_secret` is also shared with the pipeline — both systems read the same secret to authenticate the webhook channel.

**Naming convention.** Secrets specific to this system use the `anses_public_*` prefix to distinguish them from the pipeline repo's `anses_*` secrets and from an unrelated older project's ALL_CAPS secrets in the same Secret Manager. Shared secrets keep their existing pipeline-era names — same admin, same token scheme, no reason to duplicate.

### 13.2 Environment Variables (Cloud Run)

```
ENVIRONMENT=production
FRONTEND_URL=https://anses.cgtel-retiro.com
DATABASE_URL=postgresql+asyncpg://anses_user:PASSWORD@/anses_certs?host=/cloudsql/agentinian-consulate-in-israel:me-west1:anses-db
GCS_BUCKET_NAME=anses-certificates
GCP_PROJECT_ID=agentinian-consulate-in-israel
JWT_SECRET=<from secret manager>
ADMIN_PASSWORD_HASH=<from secret manager>
INTERNAL_WEBHOOK_SECRET=<from secret manager>
DRIVE_IMPORT_CONCURRENCY=10
IMPORT_PROGRESS_FLUSH_EVERY_FILES=10
IMPORT_PROGRESS_FLUSH_EVERY_SECONDS=5.0
STUCK_JOB_THRESHOLD_MINUTES=60
PDF_MIN_BYTES=1024
PDF_MAX_BYTES=10485760
```

### 13.3 IAM Permissions Needed

Service account `anses-backend@agentinian-consulate-in-israel.iam.gserviceaccount.com`:
- `roles/storage.objectAdmin` on bucket `anses-certificates` ✓ (already granted)
- `roles/cloudsql.client` on instance `anses-db` ✓ (already granted)
- `roles/secretmanager.secretAccessor` on the four secrets above
- `roles/iam.serviceAccountTokenCreator` on itself (for signed URL generation)
- Viewer access on the consulate's Drive folder (granted by user in Drive UI, not IAM)

### 13.4 Cloud Run Deployment Command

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
  --set-secrets="JWT_SECRET=anses_jwt_secret:latest,ADMIN_PASSWORD_HASH=anses_admin_password_hash:latest,DATABASE_URL=anses_db_url:latest,INTERNAL_WEBHOOK_SECRET=anses_internal_webhook_secret:latest" \
  --set-env-vars="ENVIRONMENT=production,FRONTEND_URL=https://anses.cgtel-retiro.com,GCS_BUCKET_NAME=anses-certificates,GCP_PROJECT_ID=agentinian-consulate-in-israel"
```

---

## 14. Infrastructure & Costs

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

## 15. Build Roadmap

Nine phases. Each phase produces a testable unit.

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

All HTTP endpoints implemented and tested. 78 unit tests passing. App loads with 18 routes / 18 operations. Auth, CORS, error handling, and Drive importer all working with fakes. Real integration testing pending Phase 8.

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

### Phase 7: Pipeline Webhook Integration

The webhook is the default trigger path for Drive → GCS imports (see §11). Manual admin imports remain as override.

- Migration: add `triggered_by`, `pipeline_batch_id` columns to `import_jobs`; index on `pipeline_batch_id`
- `routers/internal/webhook.py`: `POST /api/internal/batch-completed`
- `services/webhook_auth.py`: constant-time Bearer token comparison against `INTERNAL_WEBHOOK_SECRET`
- Handler logic: secret verification → semester upsert → lifecycle transitions → import_jobs creation → background task launch
- Unit tests: secret verification (valid, invalid, missing), payload validation, semester auto-creation, idempotency under retry, behavior when previous semester is missing (no-op)
- Add `INTERNAL_WEBHOOK_SECRET` to config loading; document in `.env.example`
- **Testable:** Sending a valid POST creates the semester, retires the previous, kicks off an import. Invalid secret returns 401. Duplicate POSTs are safe.

### Phase 8: Deployment
- Deploy backend to Cloud Run (`anses-api`) with the new `INTERNAL_WEBHOOK_SECRET` secret bound
- Provision the shared `anses_internal_webhook_secret` in Secret Manager (32-byte random)
- Distribute the same secret to the pipeline machines (via Secret Manager + their NSSM env)
- Deploy frontend to Vercel at `anses.cgtel-retiro.com`
- Configure CORS
- Share Drive folder with service account
- **Testable:** End-to-end from `anses.cgtel-retiro.com/certificados` to signed GCS download. Webhook fires from a pipeline test batch and ingestion completes.

### Phase 9: Real Import + Handoff
- First real semester via the pipeline → webhook → import path (no manual admin trigger)
- Verify sample downloads work
- Walk consulate staff through admin UI (override-only flows: re-import, visibility curation, manual single-cert upload)
- Document: admin user manual (Spanish), runbook for semester rollover (mostly "do nothing — webhook handles it"), runbook for webhook failure recovery (manual retry from pipeline UI)
- **Deliverable:** Live system, documented, with one real semester loaded via the auto-flow.

---

## Resolved Decisions

1. **Semester two-back deletion** — The `semesters` row is preserved as an audit trail with `status='deleted'`. Only the GCS objects and `public_certificates` rows are hard-deleted.
2. **Manual certificate upload requires explicit `semester_id`** — Admin picks the target semester in the upload form. No implicit "current semester" fallback.
3. **Same-DNI re-upload (manual)** — Errors by default (409 Conflict). A `replace=true` query parameter on `POST /api/admin/certificates/upload` enables intentional overwrite. Overwrite replaces both the GCS object and the DB row (preserving the row's `id` and `created_at`).
4. **Bulk per-certificate visibility management** — The admin certificates tab supports multi-select with a bulk "Hide selected" / "Show selected" action, in addition to per-row toggles. See §10.3 Tab 2.
5. **Default trigger is the pipeline webhook, not the admin UI** — Lifecycle transitions and imports happen automatically when the pipeline finishes a batch. The admin UI's import flow is for re-imports and exception cases (see §11).
6. **Visibility model: cert-level wins, semester-level is a bulk cascade** — The public lookup predicate uses only `cert.is_visible` (alongside `semester.status='active'`). The semester-level checkbox is a bulk action that cascades the new value onto every cert in the semester, in the same DB transaction. Bidirectional. This was chosen over a tri-state cert column (with explicit `inherit / force_visible / force_hidden`) because the consulate's workflow does not require cert-level overrides to survive semester-level flips — old semesters get their visibility set once and are then left alone. The simpler binary schema is preserved at the cost of cascade-overwrites-overrides semantics. See §5.2.

## Future Considerations

- **Webhook delivery monitoring dashboard** — Currently the pipeline owns the outbound `webhook_deliveries` table and surfaces failures in its local admin. A future enhancement could expose recent inbound webhook activity in this system's admin UI for cross-system visibility.
- **Cron fallback for missed webhooks** — In the unlikely case where all webhook retries fail and nobody manually re-fires, certificates exist in Drive but never reach GCS. A nightly Cloud Scheduler job could check for Drive folders that don't have a corresponding `import_jobs` row and surface them as a warning. Low priority — manual retry from the pipeline UI is the v1 answer.
- **Override-preserving visibility model** — If the consulate's workflow ever evolves to require frequent re-flipping of old semesters (e.g., bulk-exposing a past semester for an audit period and then re-hiding it), the current cascade-overwrites-overrides model will become annoying — every re-flip wipes the surgical exposures. The fix is a tri-state cert column (`override BOOLEAN NULL` where `NULL` means "inherit from semester") plus a `COALESCE(cert.override, semester.is_visible)` predicate. This was deferred in v3 because it isn't worth the schema complexity for the current workflow. Re-evaluate if cert-level overrides start getting destroyed in production.
- **Confirm dialog on semester-level cascade** — Currently the semester `is_visible` checkbox toggles immediately with no friction. Given the cascade now actively destroys cert-level overrides, a confirmation dialog showing affected cert count ("Esto afectará 75 certificados, ¿continuar?") would prevent accidental bulk wipes. Not blocking; add if the cascade ever bites in production.

---

*End of PRD.*