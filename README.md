# DonationTrace — End-to-End Disaster Donation Tracking Platform

**DonationTrace** is a disaster-relief donation transparency platform that allows donors to inspect verified relief requirements, donate money or materials, receive unique Donation IDs and QR codes, and trace their contributions from collection through verification, allocation, dispatch, and confirmed ground delivery.

---

## Central Workflow

```text
DONATE ➔ COLLECT ➔ VERIFY ➔ ALLOCATE ➔ DISPATCH ➔ RECEIVE ➔ DELIVER ➔ TRACK
```

1. **Donate**: Donor pledges money (demo simulated payment) or targeted relief materials.
2. **Collect & Verify**: Coordinators verify goods and payments at logistics stations.
3. **Allocate**: Matched to active verified relief camps with unmet needs.
4. **Dispatch**: Routed via logistics convoys towards destination camps.
5. **Receive & Deliver**: Camp managers confirm ground receipt, immediately updating inventory and fulfilling camp requirements.
6. **Track**: Complete chronological audit trail publicly viewable by scanning the QR code or searching the Donation ID.

---

## Key Features

- **"Donate What Is Needed"**: Real-time display of unfulfilled camp requirements (e.g. *Chennai Relief Camp — 300 kg Rice remaining*). Donating pre-selects the camp, item, and caps the quantity to prevent surplus.
- **Sequential Donation IDs**: Unique, format-compliant identifiers (e.g. `DT-2026-0001`).
- **QR Code Traceability**: Instant QR code generated upon pledge using `qrcode` and `Pillow`, pointing directly to the public tracking ledger (`/track/DT-2026-0001/`).
- **Automatic Requirement Fulfillment**: When a material donation is marked `RECEIVED` by a camp manager, the linked camp requirement is updated transactionally.
- **Privacy-Preserving Tracking**: Public tracking URLs never reveal private donor phone numbers, emails, or passwords.
- **Role-Based Portals**:
  - **Donor Dashboard** (`/dashboard/`)
  - **Coordinator Desk** (`/coordinator/`)
  - **Camp Manager Desk** (`/camp/`)
- **PDF Report Generation**: Downloadable PDF audits for Donations, Relief Requirements, and Transaction Audit History powered by `reportlab`.

---

## Primary Hackathon Demo Walkthrough

### Scenario
**Chennai Relief Camp** has an urgent requirement for **Rice**:
- **Required**: 1000 kg
- **Received**: 700 kg
- **Remaining**: 300 kg (*URGENT*)

### Demonstration Steps

1. **Step 1: Discover Need**
   - Open `/` (Homepage) or `/requirements/`.
   - Under **Urgent Relief Needs**, notice **Chennai Relief Camp — Rice (300 kg remaining)**.
   - Click **[ DONATE RICE ]**.

2. **Step 2: Pledge Material**
   - The form opens with **Rice**, **Chennai Relief Camp**, and **300 kg** pre-filled.
   - Enter your name and click **Register Material Donation**.

3. **Step 3: Verification Receipt & QR**
   - System generates **Donation ID** (`DT-2026-0001`) with initial status `CREATED`.
   - Instant QR code is displayed on the receipt.
   - Click **[ Track Donation Journey ]** to view the live timeline.

4. **Step 4: Coordinator Processing**
   - Log in with your coordinator or admin account (`admin`).
   - Navigate to `/coordinator/`.
   - Open donation `DT-2026-0001`.
   - Click **[ Mark as VERIFIED ]** ➔ Status advances to `VERIFIED`.
   - Select *Chennai Relief Camp* and click **[ Mark as ALLOCATED ]** ➔ Status advances to `ALLOCATED`.
   - Click **[ Mark as DISPATCHED ]** ➔ Status advances to `DISPATCHED`.

5. **Step 5: Camp Ground Receipt & Auto-Fulfillment**
   - Navigate to `/camp/` (Camp Manager Desk).
   - Under **Incoming Donations**, spot `DT-2026-0001` (300 kg Rice).
   - Click **[ Confirm Received ]**.
   - **Result**:
     - Donation status advances to `RECEIVED` and `DELIVERED`.
     - Rice requirement updates from 700/1000 kg to **1000/1000 kg (100% FULFILLED)**!

6. **Step 6: Public Audit Verification**
   - Open `/track/DT-2026-0001/` or scan the QR code.
   - Review the complete 7-step timeline from `CREATED` to `DELIVERED` with timestamps and logistics nodes.

7. **Step 7: Download PDF Audit Reports**
   - Visit `/reports/` and click **[ Download PDF ]** on any of the three reports (Donations, Requirements, or Audit Trail).

---

## Production Database, Backup & Recovery

### Production Database Configuration
- Local development uses SQLite (`db.sqlite3`) by default (`DB_ENGINE=sqlite3`, foreign-key checks enabled via `PRAGMA foreign_keys = ON` and configurable `SQLITE_TIMEOUT_SECONDS`).
- **SQLite is not recommended for multi-worker production workloads.** For production or concurrent multi-worker WSGI/ASGI deployments, configure PostgreSQL via `.env` (`DB_ENGINE=postgresql`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `DB_SSLMODE=require`).

### Safe SQLite Backup Procedure
Never store database backups inside `media/`, `static/`, or `staticfiles/` (which could expose files through web serving). Store backups in a dedicated private directory outside web roots (for example `../backups/` or `/var/backups/donationtrace/`, with `backups/`, `*.sqlite3`, `*.sql`, `*.bak`, `*.db`, and `*.dump` excluded in `.gitignore`) and use SQLite's online backup API instead of copying `db.sqlite3` blindly:

```powershell
.\venv\Scripts\python.exe -c "import sqlite3; src=sqlite3.connect('db.sqlite3'); dst=sqlite3.connect('..\\backups\\donationtrace_backup.sqlite3'); src.backup(dst); dst.close(); src.close()"
```

Restrict filesystem permissions on backup files and encrypt backups containing donor PII, transaction IDs, and user password hashes before off-host archival.

### Recovery & Restore Procedure
1. Stop active application processes serving writes.
2. Verify backup integrity before restoring:
   `.\venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect('..\\backups\\donationtrace_backup.sqlite3'); print(c.execute('PRAGMA integrity_check').fetchall())"`
3. Preserve the current database file before replacement, restore the verified backup to the configured `DB_ENGINE` target (`db.sqlite3` or `pg_restore` for PostgreSQL), and verify schema consistency with `.\venv\Scripts\python.exe manage.py check` and `.\venv\Scripts\python.exe manage.py migrate --check`.
