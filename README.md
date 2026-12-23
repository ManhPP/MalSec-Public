# 🛡️ MalSec LMS — Malware Analysis Lab Management System

<div align="center">

![License](https://img.shields.io/badge/license-MIT-blue.svg)
![Python](https://img.shields.io/badge/backend-FastAPI%20%7C%20Python%203.11-009688.svg)
![React](https://img.shields.io/badge/frontend-React%2018%20%7C%20Vite-61DAFB.svg)
![Proxmox](https://img.shields.io/badge/hypervisor-Proxmox%20VE-E57000.svg)
![Guacamole](https://img.shields.io/badge/VDI-Apache%20Guacamole-green.svg)
![Docker](https://img.shields.io/badge/deployment-Docker%20Compose-2496ED.svg)

**A secure, modern Learning Management System (LMS) designed specifically for Malware Analysis & Cybersecurity Labs.**

*Seamless on-demand VM provisioning, in-browser zero-client VDI, multi-layer submission security scanning, and high-efficiency Speed Grader.*

</div>

---

## 🌟 Key Features

### 🖥️ On-Demand VDI Sandbox Orchestration
- **Instant Browser VDI (<1s latency)**: Students access dedicated isolated virtual machines directly in the browser via Apache Guacamole without installing any client software.
- **Automated Full-Clone Provisioning**: Dynamically clones student sandboxes from Master Templates on **Proxmox VE** with unique local-administered MAC addresses and DHCP IPs.
- **Fast Rollback & Reset**: Revert compromised malware environments to their clean baseline state with a single click.
- **Multi-Protocol Support**: Transparently handles RDP (Windows), VNC, and SSH (Linux) sessions with encrypted JSON SSO tokens.

### 🛡️ Multi-Layer Submission Security & Inspection
- **Strict File Safety Pipeline**: Validates uploaded student submissions before storage.
- **Magic Bytes & Format Verification**: Enforces valid file signatures for PCAPs, PDFs, images, and text logs.
- **DOCX Macro & OLE Inspection**: Scans Word document submissions for hidden malicious VBA macros or suspicious OLE objects before instructors open them.
- **Encrypted ZIP Handling**: Automatically manages password-protected malware sample packages (`.zip`) with anti-zipbomb checks.

### 📊 Modern Cyberpunk LMS & Speed Grader
- **Interactive Speed Grader**: Side-by-side grading workflow with a **Fast Student Switcher** dropdown for rapid evaluation without page reloads.
- **In-Browser Document Previewer**: Native preview of Word (`.docx`) reports rendered with a realistic A4 paper layout, alongside built-in PDF and image previewers.
- **Comprehensive Gradebook**: Matrix view of all student submissions, category-based weighted tags (*Assignment, Lab, Midterm*), and one-click CSV export.
- **Centralized Academic Semesters**: Filter labs, students, and performance metrics by active or archived academic terms.
- **Deadline Extension Engine**: Grant customized individual deadlines per student.

### 📈 Built-in Observability & Monitoring
- **Prometheus & Grafana**: Pre-configured dashboards for real-time tracking of container metrics and Proxmox VE hypervisor health.
- **Loki & Promtail**: Centralized log aggregation for fast incident triage and audit trail inspection.

---

## 🏛️ System Architecture

```text
       ┌────────────────────────────────────────────────────────┐
       │                 Student / Instructor                   │
       │                   Web Browser                          │
       └───────────┬────────────────────────────────┬───────────┘
                   │ HTTPS / WebSocket              │ Web VDI Session
                   ▼                                ▼
       ┌────────────────────────┐      ┌────────────────────────┐
       │   Nginx Reverse Proxy  │      │ Apache Guacamole 1.6.0 │
       │   (malsec-frontend)    │      │ (guacamole-auth-json)  │
       └─────┬────────────┬─────┘      └────────────┬───────────┘
             │            │                         │
      Static │            │ API Reverse Proxy       │ RDP / SSH
      Assets │            ▼                         ▼
             │   ┌───────────────────┐      ┌───────────────────┐
             │   │  FastAPI Backend  │      │   Sandboxed VMs   │
             │   │ (malsec-backend)  │      │   (VLAN Sandbox)  │
             │   └─────┬───────┬─────┘      └───────────────────┘
             │         │       │                      ▲
             ▼         ▼       │                      │
       ┌───────────┐ ┌──────┐  │ Proxmoxer API        │ Clone / Reset
       │ React SPA │ │  DB  │  └──────────────────────┘
       │ (Vite 18) │ │Postgr│       Proxmox VE Hypervisor
       └───────────┘ └──────┘
```

---

## 🚀 Tech Stack

| Component | Technology | Description |
|---|---|---|
| **Frontend** | React 18, Vite, Lucide Icons, Vanilla CSS | Sleek Cyberpunk dark theme UI, responsive, zero heavy UI frameworks |
| **Backend** | Python 3.11, FastAPI, SQLAlchemy, Pydantic v2 | High-performance asynchronous REST API, JWT auth, Proxmoxer API |
| **Database** | PostgreSQL 16 | Relational persistence for users, classes, labs, and submissions |
| **Hypervisor** | Proxmox VE (QEMU) | Full-clone VM lifecycle management and resource isolation |
| **VDI Proxy** | Apache Guacamole | Clientless remote desktop gateway using encrypted HMAC/JSON auth |
| **Monitoring** | Grafana, Prometheus, Loki, Promtail | Complete system metrics and log analytics stack |

---

## 🛠️ Quick Start

### 1. Prerequisites
- [Docker](https://docs.docker.com/get-docker/) (24.0+) and [Docker Compose](https://docs.docker.com/compose/) (v2+)
- A running **Proxmox VE** instance with API token configured
- A running **Apache Guacamole** instance with the `guacamole-auth-json` extension enabled

### 2. Clone the Repository
```bash
git clone https://github.com/your-username/malsec-lms.git
cd malsec-lms
```

### 3. Configure Environment Variables
Copy the sample environment file and configure your parameters:
```bash
cp .env.example .env
```

Open `.env` and fill in:
- `DB_USER`, `DB_PASSWORD`, `DB_NAME`: PostgreSQL credentials
- `JWT_SECRET`: Random 256-bit secret key for authentication
- `INITIAL_ADMIN_USERNAME`, `INITIAL_ADMIN_PASSWORD`: Credentials for the initial bootstrap admin
- `PVE_API_HOST`, `PVE_API_USER`, `PVE_TOKEN_NAME`, `PVE_TOKEN_VALUE`: Proxmox VE connection details
- `GUAC_BASE_URL`, `GUAC_JSON_SECRET`: Guacamole encrypted JSON secret key

### 4. Launch Services
Start the main LMS application:
```bash
docker compose -f docker-compose.local.yml up -d --build
```

Production uses digest-pinned images in `docker-compose.yml`. Copy
`release.example.json` to a release manifest stored outside the checkout and fill
in the approved commit and full image references (including SHA-256 digests).
The example deliberately contains no approved release. From a clean checkout of
that commit, validate and deploy with:

```bash
python scripts/deploy.py --release /path/to/approved-release.json --env-file .env --check-only
python scripts/deploy.py --release /path/to/approved-release.json --env-file .env
```

The script rejects different requested images (`--image backend=REFERENCE`) before
deployment, compares the resolved Compose images with the manifest, and checks
the running container image IDs afterward. Validation failures return a nonzero
exit code. It does not sign or approve artifacts: the manifest must come from
the trusted release approval process. Do not use the local build Compose file
as the production release gate.

### Build dependencies and proxy trust

Frontend builds use `npm ci --ignore-scripts` with `package-lock.json`; backend
builds require pinned versions and hashes from `backend/requirements.txt` and
install wheels only. Edit direct Python dependencies in `requirements.in`, then
regenerate the lock with Python 3.11 and `pip-compile --generate-hashes
--no-strip-extras requirements.in`. Review the lock before building. Build
contexts exclude local dependencies, uploads and environment files. Registry
allowlists and build-job secret permissions still depend on the deployment
environment; these changes do not establish those policies.

Set `TRUSTED_PROXY_IPS` to the actual Nginx peer IPs/CIDRs seen by the backend.
An empty value ignores forwarded client IPs. Only those peers may supply
`X-Real-IP`; Uvicorn proxy-header handling is disabled so it cannot rewrite the
peer before this check. Keep backend ports private, and do not trust a shared
Docker network. If Nginx itself is behind a proxy, configure
`NGINX_REAL_IP_FROM` for that proxy only. Nginx overwrites `X-Real-IP` with its
verified client address. Production proxy addresses must be supplied by the
operator; no production range is assumed here.

Access the application in your browser:
- **LMS Web Application**: `http://localhost:80` (or your configured domain)
- **API Documentation (Swagger)**: `http://localhost:80/docs`

### VM session authorization

Guacamole desktop traffic goes directly from Nginx to `GUAC_UPSTREAM`.
Nginx uses `auth_request` to ask the backend whether the current VM lease is valid;
the backend does not relay desktop traffic. The frontend image build checks for
`--with-http_auth_request_module`.

The workspace sends a heartbeat every 30 seconds.
`POST /api/labs/{lab_id}/vm-session` acquires VM access using the current JWT
session and returns `lease` alongside `vms`; no
separate acquire request or `X-VM-Lease` header is needed. Heartbeats send the
returned `lease.generation` in the JSON body to reject renewal from an old workspace.

During initialization, the JWT session reserves VM access for at most
`VM_CLONE_TIMEOUT_SECONDS` (900 seconds in the example), capped by the login
session expiry. The provisioning client's HTTP timeout uses the same setting.
Once Guacamole authentication succeeds, the lease starts its normal 90-second
window and the response includes that updated expiry. Initialization failures
release the reservation; invalid lab configuration is rejected before reserving.

Access expires 90 seconds after the last accepted heartbeat.
Leaving the workspace stops renewal; logout revokes
the LMS session immediately. The backend cleanup invalidates the Guacamole token
to close existing tunnels, because `auth_request` only checks a new request or
WebSocket handshake. If upstream cleanup fails, it retries and does not grant a
replacement lease until the old session has been invalidated.

Guacamole authentication is resumed through the HttpOnly `malsec_guac` cookie.
The Nginx-served storage adapter prevents Guacamole 1.5.5 from persisting
`GUAC_AUTH` in localStorage. Each frame obtains its authentication result through
the cookie and keeps it in memory while running. This protects persisted browser
storage; Guacamole still needs its token in JavaScript memory for its native
client protocol. Desktop traffic continues directly through Nginx to Guacamole.

`/guacamole/api/tokens` only confirms a token already issued by the backend and
sets an HttpOnly cookie scoped to `/guacamole/`. The cookie lets Nginx authorize
HTTP tunnel requests whose credentials are not in the query string. It does not
extend the 90-second lease. Keep Guacamole's upstream private so it cannot bypass
Nginx authorization.

Deploy both backend and frontend/Nginx. For Vite VM development, point
`VITE_API_PROXY_TARGET` at the LMS Nginx address, not directly at the backend.

### 5. Launch Monitoring (Optional)
To run the observability stack alongside MalSec:
```bash
docker compose -f docker-compose.monitoring.yml up -d
```
- **Grafana Dashboard**: `http://localhost:3000` (Default: `admin` / `admin`)
- **Prometheus**: `http://localhost:9090`

---

## 📁 Repository Structure

```text
malsec-lms/
├── docker-compose.yml              # Core production stack (Frontend, Backend, Postgres)
├── docker-compose.monitoring.yml   # Monitoring stack (Grafana, Loki, Prometheus, Promtail)
├── .env.example                    # Template environment configuration
├── backend/
│   ├── app/
│   │   ├── main.py                 # FastAPI application entrypoint & middleware
│   │   ├── config.py               # Fail-fast settings & environment validation
│   │   ├── database.py             # Database engine & session maker
│   │   ├── models.py               # SQLAlchemy ORM models
│   │   ├── schemas.py              # Pydantic validation schemas
│   │   ├── security.py             # Password hashing & JWT token generators
│   │   ├── routers/                # REST endpoints (auth, users, classes, labs, submissions)
│   │   └── services/
│   │       ├── vm_service.py       # Proxmox API integration & Guacamole token builder
│   │       ├── file_service.py     # Multi-layer file security validation & ZIP handlers
│   │       └── plagiarism.py       # Similarity and plagiarism analysis helpers
│   ├── Dockerfile
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── App.jsx                 # Main React router & global auth context
│   │   ├── index.css               # Cyberpunk design system & CSS variables
│   │   └── pages/
│   │       ├── Login.jsx           # Authentication portal
│   │       ├── StudentDashboard.jsx# Student workspace, markdown guide, VDI iframe
│   │       ├── InstructorDashboard.jsx # Speed Grader, Gradebook, Class & Lab builder
│   │       └── AdminDashboard.jsx  # User management, Semester manager, System audit
│   ├── nginx.conf.template         # Nginx reverse proxy configuration
│   └── package.json
└── monitoring/                     # Grafana dashboards & log scraping configs
```

---

## 🔒 Security & Privacy Notice

- **Malware Handling**: Sandboxes must be placed on an isolated Virtual LAN (e.g., VLAN 30) with strict egress firewall rules to prevent accidental malware infection of university or home networks.
- **Production Credentials**: Always generate strong random secrets for `JWT_SECRET`, `GUAC_JSON_SECRET`, and database passwords before running in production. Never commit `.env` files into source control.

---

## 📄 License

This project is open source and available under the [MIT License](LICENSE).
