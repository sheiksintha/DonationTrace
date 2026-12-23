# DonationTrace — End-to-End Disaster Donation Tracking Platform

**DonationTrace** is a disaster-relief donation transparency platform that allows donors to inspect verified relief requirements, donate money or materials, receive unique Donation IDs and QR codes, and trace their contributions from collection through verification, allocation, dispatch, and confirmed ground delivery.

---

## Central Workflow

```text
DONATE → COLLECT → VERIFY → ALLOCATE → DISPATCH → RECEIVE → DELIVER → TRACK
```

1. **Donate:** Donors can pledge money through a simulated demo payment process or donate targeted relief materials. No real payment is processed.
2. **Collect & Verify:** Coordinators verify goods and payments at logistics stations.
3. **Allocate:** Donations are matched to active verified relief camps with unmet needs.
4. **Dispatch:** Verified donations are dispatched towards destination camps.
5. **Receive & Deliver:** Camp managers confirm ground receipt, updating inventory and fulfilling camp requirements.
6. **Track:** A chronological audit trail is available through the public tracking page and QR code.

---

## Key Features

- **Need-Based Donations:** Displays unfulfilled camp requirements, such as Chennai Relief Camp — 300 kg Rice remaining.
- **Sequential Donation IDs:** Generates unique identifiers such as `DT-2026-0001`.
- **QR Code Traceability:** Generates QR codes using `qrcode` and Pillow, linking directly to donation tracking pages.
- **Automatic Requirement Fulfillment:** Updates linked camp requirements when material donations are confirmed as received.
- **Privacy-Preserving Tracking:** Public tracking pages do not expose donor phone numbers, email addresses, or passwords.
- **Role-Based Portals:**
  - Donor Dashboard: `/dashboard/`
  - Coordinator Desk: `/coordinator/`
  - Camp Manager Desk: `/camp/`
- **PDF Report Generation:** Generates downloadable reports for Donations, Relief Requirements, and Transaction Audit History using ReportLab.
- **Donation Journey Timeline:** Displays donation progress and status updates.
- **Responsive Interface:** Supports different screen sizes.

---

## Primary Hackathon Demo Walkthrough

> **Note:** Chennai Relief Camp and its quantities are illustrative demonstration data. Actual requirements depend on the information configured in the application.

### Scenario

Chennai Relief Camp has an urgent requirement for Rice.

| Description | Quantity |
|---|---:|
| Required | 1000 kg |
| Received | 700 kg |
| Remaining | 300 kg |

### Demonstration Steps

**Step 1: Discover Relief Needs**

- Open the homepage `/` or `/requirements/`.
- Find Chennai Relief Camp — Rice (300 kg remaining).
- Select the Donate Rice option.

**Step 2: Register Material Donation**

- The donation form opens with the camp, item, and quantity pre-filled.
- Enter the donor name.
- Register the material donation.

**Step 3: Generate Donation Receipt**

- The system generates a unique Donation ID.
- Example: `DT-2026-0001`.
- An initial donation status is created.
- A QR code is generated for tracking.

**Step 4: Coordinator Processing**

- Log in using a coordinator or administrator account.
- Open `/coordinator/`.
- Locate the donation.
- Verify the donation.
- Allocate it to the destination camp.
- Mark it as dispatched.

**Step 5: Confirm Ground Receipt**

- Open `/camp/`.
- Locate the incoming donation.
- Confirm that the donation has been received.
- The system updates the donation status and linked relief requirement.

Expected result:

- Donation progresses to `RECEIVED` and `DELIVERED`, according to the application workflow.
- Rice received increases from 700 kg to 1000 kg.
- Remaining requirement becomes zero.

**Step 6: Public Donation Tracking**

- Open the donation tracking page.
- Example: `/track/DT-2026-0001/`.
- Review the donation timeline and available audit information.
- Alternatively, scan the generated QR code.

**Step 7: Download PDF Reports**

- Visit `/reports/`.
- Download the available Donations, Requirements, and Audit Trail reports.

---

## Technologies Used

### Backend
- Python
- Django 6.1.4

### Frontend
- HTML5
- CSS3
- JavaScript
- Bootstrap

### Database
- SQLite — Local development
- PostgreSQL — Supported production database

### Libraries and Tools
- Chart.js — Charts and analytics
- ReportLab — PDF report generation
- qrcode — QR code generation
- Pillow — Image processing
- psycopg — PostgreSQL database connectivity
- Redis — Optional caching
- Git and GitHub — Version control

---

## Installation and Setup

### 1. Clone the Repository

```bash
git clone https://github.com/sheiksintha/DonationTrace.git
cd DonationTrace
```

### 2. Create a Virtual Environment

```bash
python -m venv venv
```

### 3. Activate the Virtual Environment

For Windows PowerShell:

```powershell
.\venv\Scripts\Activate.ps1
```

### 4. Install Dependencies

```bash
pip install -r requirements.txt
```

### 5. Configure Environment Variables

Create a `.env` file in the project root using `.env.example` as a reference.

Configure your local environment variables, including a newly generated Django secret key.

**Important:** Never upload your actual `.env` file or private credentials to GitHub.

### 6. Configure the Database

The default local database is SQLite.

PostgreSQL can also be configured through the supported database environment variables in `donationtrace/settings.py`.

### 7. Apply Database Migrations

```bash
python manage.py migrate
```

### 8. Create an Administrator Account

```bash
python manage.py createsuperuser
```

### 9. Run the Development Server

```bash
python manage.py runserver
```

Open the application:

```text
http://127.0.0.1:8000/
```

---

## Testing

DonationTrace includes automated tests covering application functionality and donation workflows.

Run the test suite:

```bash
python manage.py test
```

### Project Verification Results

The completed development verification included:

- 103 automated tests passed.
- Django system check completed without issues.
- No pending model migrations detected.
- Browser testing across 22 routes.
- Responsive testing across multiple screen sizes.
- No horizontal overflow issues detected during responsive testing.

---

## Project Structure

```text
DonationTrace/
│
├── donations/
│   ├── migrations/
│   ├── templates/
│   ├── static/
│   ├── models.py
│   ├── views.py
│   ├── forms.py
│   ├── urls.py
│   └── tests.py
│
├── donationtrace/
│   ├── settings.py
│   ├── urls.py
│   ├── wsgi.py
│   └── asgi.py
│
├── media/
├── static/
├── templates/
├── venv/
│
├── .env
├── .env.example
├── .gitignore
├── manage.py
├── requirements.txt
└── README.md
```

---

## Security and Privacy

- Environment secrets are stored outside the public source code.
- `.env` is excluded from Git using `.gitignore`.
- Public donation tracking does not expose private donor credentials or contact details.
- Role-based access controls protect management portals.
- Login and password-reset rate-limiting configurations are supported.
- Session and HTTPS security settings can be configured through environment variables.

For production deployment, configure `DEBUG=False`, valid allowed hosts, HTTPS, secure cookies, and an appropriate production database and cache.

---

## Important Notes

- Money donations use a simulated demonstration payment process; no real payment gateway transaction is performed.
- Chennai Relief Camp quantities are sample demonstration data.
- SQLite is the default local database; PostgreSQL is supported.
- Redis caching is optional and depends on the deployment configuration.
- Production deployment requires appropriate infrastructure and security configuration.

---

## Future Enhancements

- Integration with a real payment gateway.
- Live logistics and delivery tracking.
- SMS and email notifications.
- Mobile application support.
- Advanced analytics and reporting.
- Integration with additional relief organizations.

---

## Author

**Sheik Sintha M**

- GitHub: https://github.com/sheiksintha
- Project: DonationTrace

---

*Built to improve transparency, accountability, and traceability in disaster-relief donations.*