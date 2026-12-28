# PatchTrack

PatchTrack records and reports server patch-compliance status. It is a
read-only observer: it consumes inventory from ManagedEngine AssetExplorer and
patch assessments from Red Hat Satellite, Microsoft SCCM/ConfigMgr and an
approved Solaris file drop, evaluates them against configurable policy, and
presents the result on a dashboard, through an API, and in archivable PDF
reports.

It does **not** deploy patches, reboot servers, execute commands, or modify
Satellite, SCCM or AssetExplorer. It never claims a patch is installed without
evidence, and it never declares regulatory compliance on the organisation's
behalf.

Its own inventory mirror accepts two operator annotations — an exclusion from
scope and a local correction to environment or business service — both with a
mandatory reason, both audited, and neither written back to a source system or
overwritten by the next sync. The environment and business-service values an
operator can choose are a curated list maintained in Settings, so a correction
cannot introduce a second spelling of an existing value. Renaming a value there
propagates to every server holding it, without rewriting what the source system
reported and without the next sync undoing it.

## Capabilities

- **Compliance view** — dashboard KPIs, monthly/quarterly/yearly trends,
  recorded snapshots for past periods, server and remediation registers with
  search, filtering, sorting and CSV export, inventory overrides and
  verification evidence.
- **Reporting** — branded PDF reports on monthly or quarterly schedules.
  Scheduled reports can be emailed through an SMTP relay configured in
  Settings; the password is write-only and encrypted at rest. **Export
  Dashboard** turns the board the reader is looking at into one landscape page
  for a management audience: headline measures, the trend against target, the
  backlog by severity, compliance by environment, business service and
  operating system, and the two widest outstanding advisories from each
  platform, so no operating system disappears behind another's backlog.
- **Scheduling** — collection, daily snapshot, audit purge, report tick and
  report-retention jobs run inside the services and are listed at
  **Reporting → Schedules → System jobs**, where an administrator can change an
  interval or disable a job. No cron entry or systemd timer is involved.
- **Administration** — users and roles, policy versions, integrations,
  reconciliation, audit trail, report branding, retention windows, placement
  lists and the deployment timezone in the UI.
- **Data backup** — **Administration → Data backups** creates, on demand or on
  a schedule, one portable `.tar.gz` of the database and report files for
  disaster recovery or migration to a new host on the same release. A
  dedicated systemd worker (`patchtrack-backup.service`) writes it; the archive
  carries the release and schema version, digests and restore instructions, and
  never carries the deployment's secrets.
- **Installation** — `install.sh` guides a fresh native deployment through its
  parameters, checks every dependency first, installs PostgreSQL, Python and
  the systemd units, verifies HTTPS, migrations, all services and the first
  administrator afterwards, and automatically reverses its own changes if any
  step fails. It can route package downloads through an HTTP(S) proxy and
  supports Satellite-only and fully air-gapped installs from a bundle of the
  release, Python wheels and RPMs. `uninstall.sh` prechecks the
  installed deployment, removes only what the installation created, preserves
  the data directory and database unless `--purge-data` is given, and verifies
  the result. `upgrade.sh` backs up the tree, configuration and database,
  replaces every file in the tree, rebuilds the virtualenv, applies
  migrations, verifies the services and restores everything automatically if
  any step fails. It only upgrades from a published release (3.0.3, 3.0.7 or 3.1.0);
  a host on the retracted 3.0.5 is refused and must be reinstalled on a
  published release with its data restored.
- **Transport and secrets** — HTTPS from first start with a generated
  certificate, replacement with the organisation's own certificate in
  Settings, and file-backed bootstrap secrets under `/etc/patchtrack/secrets`.
- **Operations** — on install, `patchtrack.service` (a wrapper around
  `patchtrack.target`) is enabled; `systemctl start|stop|restart patchtrack`
  is the normal start and stop procedure. `journalctl -u 'patchtrack@*' -f`
  shows the service logs and `journalctl -u patchtrack-backup -f` shows the
  archive worker.

## What is in this repository

| Path | Contents |
|------|----------|
| `LICENSE` | GNU Affero General Public License, version 3 |
| `install.sh` | Guided production installer with preflight, verification and automatic rollback |
| `uninstall.sh` | Guided uninstaller with preflight, data-preserving removal and post-uninstallation checks |
| `upgrade.sh` | Guided upgrade with preflight, mandatory backup, staged replacement, verification and automatic rollback |
| `services/identity` | Users, roles, sessions, audit trail (port 8001) |
| `services/inventory` | Asset and patch ingestion, reconciliation (8002) |
| `services/compliance` | Evaluation engine, snapshots, findings (8003) |
| `services/reporting` | PDF generation, schedules, email delivery (8004) |
| `services/gateway` | Web UI, session/CSRF handling, API fan-out and TLS termination (8005) |
| `services/common` | Config, file-backed secrets, database and scheduler helpers, security, TLS, migrations |
| `deploy/postgres` | SQL migrations |
| `deploy/backup` | Data-archive worker (`patchtrack-backup.service`) |
| `deploy/requirements` | Pinned runtime, lock and development requirements |
| `deploy/systemd` | Native `patchtrack.target`, instance, migration and backup units |
| `packaging/rpm` | RPM spec and `patchtrack-setup` wrapper |
| `scripts` | HTTPS development launcher, demo data, manual job runner, RPM/offline bundle builders |
| `tests` | Unit tests, database integration tests, browser smoke test |
| `docs` | Requirements, design, operations and user documentation |

## Quick start (development)

Requires Python 3.12 and a local PostgreSQL 13 with a `patchtrack` database.

```bash
python3.12 -m venv /opt/patchtrack-venv
/opt/patchtrack-venv/bin/pip install -r deploy/requirements/requirements-dev.txt

scripts/dev-run.sh start      # migrations + five services on 8001-8005
scripts/dev-run.sh status
```

Open <https://127.0.0.1:8005>. The development stack serves HTTPS with a
self-signed certificate generated under `.runtime/tls`, so the browser warns
until you accept it (or install the organisation's certificate in Settings).
On a fresh database the login page shows a one-time "create administrator"
form. There is no shipped default password.

To browse from another machine, publish the gateway on this host's address
instead of loopback. Only the gateway moves; the four backends stay on
127.0.0.1 so the session, CSRF and permission checks cannot be bypassed.

```bash
PATCHTRACK_BIND_ADDRESS=<this host's IP> scripts/dev-run.sh start
```

The generated certificate includes the bind address in its SANs, so browsing
by IP matches the certificate. Set `PATCHTRACK_TLS_ENABLED=false` to develop
over plain HTTP; the launcher then sets the cookie policy to `never`
automatically, because browsers discard `Secure` cookies over HTTP.
For anything beyond a development test, run the gateway with
`PATCHTRACK_TLS_ENABLED=true` (the default in `.env.example`): it serves HTTPS
with a certificate generated at first start, which an administrator replaces
with the organisation's own at **Settings → HTTPS certificate**. With an
external proxy, set it to `false`. Leave the cookie policy at its default
`auto`.

Optional demo data (synthetic, never production figures):

```bash
PATCHTRACK_JWT_SECRET=$(openssl rand -hex 32) \
  /opt/patchtrack-venv/bin/python scripts/seed-demo.py --reset --assets 100 --years 5
```

The default seed is 100 assets and five years of daily snapshots. The history
follows an explicit month/quarter/year scenario — at every basis some periods
meet the 95% target and some miss it, and one quarter shows a collection
outage — so the trend, history views and period picker have varied, internally
consistent observations to display. Every snapshot records
`synthetic_history` in its methodology.

## Screens

These captures come from the development stack running the 100-asset,
five-year demo seed above. Every record is synthetic; the layout, figures and
workflows are the application's own.

**Executive dashboard.** The live estate: six headline measures, the monthly
trend against the 95% target, server compliance, and breakdowns by environment,
operating system and business service, with the most overdue advisories,
remediation SLA, data freshness, movers and recent non-compliant servers below.
**Export Dashboard** produces the one-page management sheet from the same
figures.

![Executive dashboard showing live compliance KPIs and breakdown charts](docs/images/dashboard.png)

**Recorded period.** The same dashboard for September 2026, read from the
immutable snapshot captured in that month. Dimension filters are disabled here
because a snapshot stores group totals rather than server rows.

![Executive dashboard showing a recorded September 2026 snapshot](docs/images/dashboard-period.png)

**History & trends.** Monthly and quarterly compliance against the 95% target,
with the retained snapshot ledger behind the charts. Green quarters meet the
target; orange quarters miss it.

![History and trends charts with the snapshot ledger](docs/images/trends.png)

**Patch status.** The server register behind the tiles, with state tabs
(non-compliant, compliant, unknown, stale), filters by environment, business
service, application and operating system, search, sorting and CSV export; a
hostname opens its full assessment.

![Patch status register with state tabs and filters](docs/images/servers.png)

**Remediation.** Outstanding findings by severity, the active policy's
remediation windows and the finding register.

![Remediation findings by severity and register](docs/images/remediation.png)

**Server inventory.** The authoritative inventory mirror with lifecycle, patch
source, current state and audited local placement overrides.

![Server inventory list with compliance state](docs/images/inventory.png)

**Reports.** Server-side PDF generation and the retained report history,
including the delivery status and recorded hash.

![Report generation and report history](docs/images/reports.png)

**Management summary.** The one-page landscape sheet from **Export
Dashboard**: what the estate stands at, how the backlog is moving, where
exposure concentrates, and which patches remain. Advisories are faceted by
operating system, so RHEL, Windows and Solaris each keep two rows in the
capped list.

![One-page landscape management summary PDF](docs/images/management-summary.png)

## Deployment

Production deployment is native on RHEL 9 or Rocky 9 with SELinux enforcing:
five systemd services around a local PostgreSQL cluster. There is no
container runtime. Deploy with the RPM (recommended for Satellite) or the
tarball installer. The guided installer is the recommended path: it checks
the host and dependencies, installs PostgreSQL and Python with your approval,
creates the database and service account, generates the secrets, starts and
verifies the services, and rolls back its own changes on failure. See
[docs/install.md](docs/install.md) and
[docs/configuration.md](docs/configuration.md).

```bash
sudo ./install.sh          # guided; sudo ./install.sh --check for preflight only
```

For a Satellite or air-gapped host, [build the RPM](docs/rpm-package.md) and
install it with `dnf`:

```bash
scripts/build-rpm.sh 3.1.0
sudo dnf install patchtrack-3.1.0-1.el9.x86_64.rpm
sudo patchtrack-setup
```

The equivalent manual procedure remains available:

```bash
# install Python 3.12, postgresql-server, postgresql and postgresql-contrib
python3.12 -m venv /opt/patchtrack-venv
/opt/patchtrack-venv/bin/pip install \
  --require-hashes -r deploy/requirements/requirements.lock.txt
# create the role and database, write /etc/patchtrack/.env and the secret
# files, then install and enable deploy/systemd/*
```

Open `https://<host>:8005`. The gateway terminates TLS itself. On first start
it generates a self-signed certificate in `/var/lib/patchtrack/tls`, so the
sign-in page is never served over plain HTTP; accept the browser warning until
an administrator installs the organisation's certificate at **Settings → HTTPS
certificate**. Set `PATCHTRACK_TLS_ENABLED=false` when a reverse proxy
terminates TLS instead; see
[TLS configuration](docs/configuration.md#8-tls-termination) and
[TLS troubleshooting](docs/troubleshooting.md#the-browser-warns-the-certificate-is-not-trusted).

Bootstrap credentials live in file-backed secrets under
`/etc/patchtrack/secrets/` (mode 0600, owned by the service account). The
shared `/etc/patchtrack/.env` names them with `*_FILE` variables; see
[secret files](docs/security.md#secret-files).

The application is managed as one target:

```bash
sudo systemctl start|stop|restart patchtrack
sudo journalctl -u 'patchtrack@*' -f
sudo journalctl -u patchtrack-backup -f
```

## Documentation

- [Business requirements](docs/business-requirements.md)
- [Functional requirements](docs/functional-requirements.md)
- [Architecture](docs/architecture.md)
- [Data model](docs/data-model.md)
- [Compliance methodology](docs/compliance-methodology.md)
- Integrations: [AssetExplorer](docs/integration-assetexplorer.md),
  [Satellite](docs/integration-satellite.md), [SCCM](docs/integration-sccm.md),
  [Solaris](docs/integration-solaris.md)
- [Reporting specification](docs/reporting.md)
- [Security design](docs/security.md)
- [Role model](docs/roles.md)
- [Installation](docs/install.md) · [RPM package](docs/rpm-package.md) ·
  [Configuration](docs/configuration.md) ·
  [Offline deployment](docs/offline-deployment.md)
- [Backup and restore](docs/backup-restore.md) ·
  [Upgrade and rollback](docs/upgrade-rollback.md)
- [Logging](docs/logging.md) · [Start and stop](docs/start-stop.md)
- [Operations runbook](docs/operations-runbook.md) ·
  [Troubleshooting](docs/troubleshooting.md)
- [User guide](docs/user-guide.md) · [Release notes](docs/release-notes.md)
- [Requirements traceability](docs/traceability-matrix.md) ·
  [User stories](docs/user-stories.md) · [Roadmap](docs/roadmap.md) ·
  [Testing strategy](docs/testing-strategy.md)

## Tests

```bash
/opt/patchtrack-venv/bin/python -m pytest                 # unit + integration
/opt/patchtrack-venv/bin/python -m pytest tests/unit      # no database needed
PATCHTRACK_TEST_DATABASE_URL=postgresql+psycopg://patchtrack@/patchtrack_test?host=/tmp \
  /opt/patchtrack-venv/bin/python -m pytest tests/integration
```

The suite is split into unit tests (no database) and database integration
tests. Integration tests create and drop their own scratch database; never
point them at a database holding real data.

Browser smoke test (needs Playwright and Chromium, development only):

```bash
PATCHTRACK_URL=https://127.0.0.1:8005 PATCHTRACK_USER=admin \
PATCHTRACK_PASSWORD=... python tests/ui/smoke.py
```

It ignores certificate errors so it can run against the development stack's
self-signed certificate. Point it at an `http://` URL with
`PATCHTRACK_TLS_ENABLED=false scripts/dev-run.sh restart` to test a plain-HTTP
stack instead.

Component/API acceptance and the user-acceptance walkthrough run against a
running stack, not pytest:

```bash
PATCHTRACK_URL=http://127.0.0.1:8005 PATCHTRACK_USER=admin \
  PATCHTRACK_PASSWORD=... python tests/api/acceptance.py
PATCHTRACK_URL=http://127.0.0.1:8005 PATCHTRACK_USER=admin \
  PATCHTRACK_PASSWORD=... python tests/uat/acceptance.py
PATCHTRACK_URL=http://127.0.0.1:8005 PATCHTRACK_USER=admin \
  PATCHTRACK_PASSWORD=... LOAD_SECONDS=30 LOAD_WORKERS=8 \
  python tests/perf/load.py
PATCHTRACK_URL=http://127.0.0.1:8005 PATCHTRACK_USER=admin \
  PATCHTRACK_PASSWORD=... python tests/security/acceptance.py
```

The API script checks sessions, CSRF, role boundaries, every read endpoint and
both PDF paths; the UAT script follows the user stories in a browser and needs
a populated dataset with a monthly snapshot; the load script measures p50/p95
latency, throughput and concurrent PDF export; the security script checks
headers, cookies, CSRF, injection and traversal handling, request limits,
enumeration, lockout and throttling. All four create throwaway accounts and
should be aimed at a development or demo stack. Run the security script last:
it deliberately trips the login throttle for the client address.

## License

PatchTrack is licensed under the GNU Affero General Public License, version 3
(AGPL-3.0-only). The full text is in [LICENSE](LICENSE).
