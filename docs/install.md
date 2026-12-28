# Installation

PatchTrack is installed natively on RHEL 9 or Rocky Linux 9 with SELinux
enforcing. Five small FastAPI services run under systemd around one local
PostgreSQL cluster. There is no container runtime, no Compose project and no
image to build.

Two installation paths produce the same native deployment:

- **RPM** — recommended for Red Hat Satellite and air-gapped hosts. The RPM
  carries the application, systemd units and pinned wheelhouse;
  `patchtrack-setup` provisions the database, secrets and services. See
  [rpm-package.md](rpm-package.md).
- **Tarball installer** — the guided `install.sh` described below. It checks
  the host and every dependency before changing anything, installs missing
  distribution packages, initialises PostgreSQL, creates the service account
  and database, installs the virtualenv, writes the systemd units, starts the
  services and verifies the result end to end. Every step is recorded and
  reversed, newest first, if the installation fails.

## Guided installation (recommended)

```bash
sudo ./install.sh            # interactive
sudo ./install.sh --check    # preflight only; changes nothing
```

The installer asks for:

| Prompt | Default | Notes |
|---|---|---|
| Application directory | `/opt/patchtrack` | Release tree and migrations; must be new or empty |
| Configuration directory | `/etc/patchtrack` | `.env`, `install.json`, `secrets/`, `ports/` |
| Data directory | `/var/lib/patchtrack` | Reports, backups, restore uploads, Solaris inbox, TLS |
| Virtualenv directory | `/opt/patchtrack-venv` | Python runtime for the five services |
| Service account | `patchtrack` | Created if missing; the services never run as root |
| Gateway bind address | `0.0.0.0` | Backends always bind `127.0.0.1` |
| HTTPS gateway port | `8005` | Firewalld is reported but not modified |
| Certificate hostname | the host's FQDN | Placed in the generated self-signed certificate |
| External database URL | blank | Blank creates a local PostgreSQL database |
| Database name / role | `patchtrack` / `patchtrack` | Used only for the local database |
| Proxy URL | blank | Used by dnf, pip and the services |
| First administrator | prompted | Password read without echo; never written to disk |
| Sample data | no | Synthetic only; record it as such in every screen |

Preflight checks root, RHEL/Rocky 9, architecture, systemd, dnf, Python 3.10+,
the PostgreSQL client and server packages, ports 8001–8005, target directories,
existing unit files, memory (4 GiB), free disk (10 GiB), SELinux and (when not
offline) the Python and distribution package repositories. A failure stops
before anything is changed.

What the installer does, in order:

1. installs `python3.12`, `python3.12-pip`, `postgresql-server`, `postgresql`
   and `postgresql-contrib` when they are missing;
2. initialises `/var/lib/pgsql/data` if needed, starts and enables
   `postgresql`, creates the role and database, and adds a managed
   `pg_hba.conf` block allowing the role from `127.0.0.1`;
3. creates the `patchtrack` account and the application, configuration and
   data directories;
4. copies the release tree, creates the virtualenv and installs the hashed
   runtime requirements;
5. writes `/etc/patchtrack/.env`, the file-backed secrets in
   `/etc/patchtrack/secrets/`, the per-instance `ports/` files and
   `install.json`;
6. installs and enables `patchtrack.target`, the five `patchtrack@` instances,
   `patchtrack-migrate.service`, `patchtrack-backup.service` and the
   `patchtrack.service` compatibility wrapper;
7. starts the target, which runs migrations before any service can serve a
   request, and waits for `/readyz`;
8. creates and verifies the first administrator, then records the verified
   version in `install.json`.

Open `https://<host>:8005`. The gateway generates a self-signed certificate on
first start; accept the browser warning until an administrator installs the
organisation's certificate at **Settings → HTTPS certificate**.

### Sample data for evaluation

```bash
sudo ./install.sh --sample-data
sudo ./install.sh --sample-assets 250 --sample-years 3
```

Every row is synthetic and marked as such. Remove it later with:

```bash
sudo ./uninstall.sh --purge-sample-data
```

### Non-interactive use

```bash
sudo PATCHTRACK_INSTALL_ADMIN_PASSWORD='a long password' \
  ./install.sh --yes
```

The `--yes` path reads these variables (all optional except the password when
an administrator is to be created):

`PATCHTRACK_INSTALL_DIR`, `PATCHTRACK_INSTALL_CONFIG_DIR`,
`PATCHTRACK_INSTALL_DATA_DIR`, `PATCHTRACK_INSTALL_VENV_DIR`,
`PATCHTRACK_INSTALL_SERVICE_USER`, `PATCHTRACK_INSTALL_BIND_ADDRESS`,
`PATCHTRACK_INSTALL_GATEWAY_PORT`, `PATCHTRACK_INSTALL_TLS_HOSTNAME`,
`PATCHTRACK_INSTALL_DATABASE_URL`, `PATCHTRACK_INSTALL_DB_NAME`,
`PATCHTRACK_INSTALL_DB_ROLE`, `PATCHTRACK_INSTALL_PROXY`,
`PATCHTRACK_INSTALL_NO_PROXY`, `PATCHTRACK_INSTALL_ADMIN_USERNAME`,
`PATCHTRACK_INSTALL_ADMIN_DISPLAY_NAME`, `PATCHTRACK_INSTALL_ADMIN_EMAIL`,
`PATCHTRACK_INSTALL_ADMIN_PASSWORD`, `PATCHTRACK_INSTALL_SAMPLE_DATA`,
`PATCHTRACK_INSTALL_SAMPLE_ASSETS`, `PATCHTRACK_INSTALL_SAMPLE_YEARS`,
`PATCHTRACK_INSTALL_OFFLINE`, `PATCHTRACK_INSTALL_WHEELHOUSE`,
`PATCHTRACK_INSTALL_RPM_DIR`,
`PATCHTRACK_INSTALL_MIN_DISK_GB`, `PATCHTRACK_INSTALL_MIN_MEMORY_GB`.

Without `PATCHTRACK_INSTALL_ADMIN_PASSWORD`, the one-time "create
administrator" form appears at the sign-in page and the installer does not
claim it created an account.

### Hosts behind an HTTP proxy

Pass the proxy to the installer so dnf and pip use it:

```bash
sudo PATCHTRACK_INSTALL_PROXY=http://proxy.example.com:3128 \
  PATCHTRACK_INSTALL_NO_PROXY='localhost,127.0.0.1,::1' \
  ./install.sh
```

The same proxy values are written to `/etc/patchtrack/.env` for the services,
so outbound integrations and SMTP use them. The proxy URL is stored in plain
text; prefer one without credentials, or protect the file.

### Offline installation

Build one bundle on a connected host:

```bash
sudo dnf install -y dnf-plugins-core python3.12 python3.12-pip
scripts/build-offline-bundle.sh 3.1.0 /srv/patchtrack-offline-3.1.0
```

The bundle contains the release archive, every pinned Python wheel, and the
RPMs (`python3.12`, `python3.12-pip`, `postgresql-server`, `postgresql`,
`postgresql-contrib`, `tzdata`, `ca-certificates` and dependencies).

**Satellite-connected host** (RPMs from Satellite, wheels from the bundle):

```bash
sudo ./install.sh --offline \
  --wheelhouse /srv/patchtrack-offline-3.1.0/wheels
```

**Fully air-gapped host** (no repositories contacted at all):

```bash
sudo ./install.sh --offline \
  --wheelhouse /srv/patchtrack-offline-3.1.0/wheels \
  --rpm-dir /srv/patchtrack-offline-3.1.0/rpms
```

`--offline` skips the PyPI and internet probes. Without `--rpm-dir`, dnf uses
the host's configured Satellite/local repositories; with `--rpm-dir`, every
repository is disabled and only the bundle's RPMs are installed. Satellite
does not carry the application's Python dependencies, so the wheelhouse is
required in both cases. See
[offline-deployment.md](offline-deployment.md) for the full procedure,
verification checklist and architecture notes.

For a Satellite content view, the [RPM package](rpm-package.md) is usually
simpler: it carries the wheels itself and installs with `dnf install
patchtrack`, followed by `patchtrack-setup`.

## Manual installation

The guided installer is the supported path. The manual procedure below is the
same sequence for an operator who needs to control each step. Run it as root.

### 1. Preconditions

- RHEL 9 or Rocky Linux 9, x86_64 or aarch64, systemd, SELinux enforcing.
- Python 3.10+ (3.12 recommended).
- PostgreSQL 13+ server and client, including `pg_dump` and `pg_restore`.
- The gateway port free; the four backend ports 8001–8004 free on loopback.
- 4 GiB RAM and 10 GiB free disk for the application, reports and backups.
- If `firewalld` is active, allow the gateway port; the installer reports it
  but does not change the firewall:
  `firewall-cmd --permanent --add-port=8005/tcp && firewall-cmd --reload`.

```bash
sudo dnf install -y python3.12 python3.12-pip \
  postgresql-server postgresql postgresql-contrib
```

### 2. Create the service account and directories

```bash
sudo groupadd -r patchtrack
sudo useradd -r -g patchtrack -d /opt/patchtrack -s /sbin/nologin patchtrack
sudo install -d -o root -g patchtrack -m 0750 /etc/patchtrack
sudo install -d -o root -g patchtrack -m 0750 /etc/patchtrack/secrets
sudo install -d -o patchtrack -g patchtrack -m 0750 \
  /var/lib/patchtrack \
  /var/lib/patchtrack/reports \
  /var/lib/patchtrack/backups \
  /var/lib/patchtrack/restore-uploads \
  /var/lib/patchtrack/solaris-inbox \
  /var/lib/patchtrack/tls
```

### 3. Install the application files and virtualenv

```bash
sudo install -d -o patchtrack -g patchtrack -m 0750 /opt/patchtrack
sudo cp -a . /opt/patchtrack/
sudo chown -R patchtrack:patchtrack /opt/patchtrack
sudo python3.12 -m venv /opt/patchtrack-venv
sudo /opt/patchtrack-venv/bin/pip install --require-hashes \
  -r /opt/patchtrack/deploy/requirements/requirements.lock.txt
```

### 4. Prepare PostgreSQL

```bash
sudo postgresql-setup --initdb
sudo systemctl enable --now postgresql
sudo runuser -u postgres -- psql -c \
  "SET password_encryption = 'scram-sha-256'; \
   CREATE ROLE patchtrack LOGIN CREATEDB PASSWORD 'replace-with-hex';"
sudo runuser -u postgres -- psql -c \
  'CREATE DATABASE patchtrack OWNER patchtrack;'
```

Allow the role to connect over loopback. Add this block to the **top** of
`/var/lib/pgsql/data/pg_hba.conf` (it must precede broader rules), then reload:

```
# BEGIN PATCHTRACK MANAGED
host all "patchtrack" 127.0.0.1/32 scram-sha-256
host all "patchtrack" ::1/128 scram-sha-256
# END PATCHTRACK MANAGED
```

`all` databases is deliberate: the backup worker and upgrader connect to the
maintenance database to create or rename the scratch database during a restore
or rollback. The role has no privileges in other databases.

```bash
sudo runuser -u postgres -- psql -c 'SELECT pg_reload_conf();'
```

The role needs `CREATEDB` so an upgrade can roll back a failed migration.

### 5. Create the environment file and secrets

```bash
sudo install -o root -g patchtrack -m 0640 .env.example /etc/patchtrack/.env
sudo install -o patchtrack -g patchtrack -m 0600 /dev/null \
  /etc/patchtrack/secrets/database_url
```

Fill in `/etc/patchtrack/.env` and the secret files:

- `secrets/database_url`: `postgresql+psycopg://patchtrack:<password>@127.0.0.1:5432/patchtrack?sslmode=prefer`
- `secrets/jwt_secret`: 32 random bytes, hex
- `secrets/service_token`: 32 random bytes, hex
- `secrets/secrets_key`: 32 random bytes, hex

```bash
for name in jwt_secret service_token secrets_key; do
  sudo install -o patchtrack -g patchtrack -m 0600 /dev/null \
    "/etc/patchtrack/secrets/$name"
  openssl rand -hex 32 | sudo tee "/etc/patchtrack/secrets/$name" >/dev/null
done
```

Write the per-instance port files:

```bash
sudo install -d -o root -g patchtrack -m 0755 /etc/patchtrack/ports
for pair in identity:8001 inventory:8002 compliance:8003 reporting:8004 \
            gateway:8005; do
  name="${pair%%:*}"; port="${pair##*:}"
  host=127.0.0.1
  [ "$name" = gateway ] && host=0.0.0.0
  printf 'PORT=%s\nHOST=%s\n' "$port" "$host" \
    | sudo tee "/etc/patchtrack/ports/$name" >/dev/null
done
```

Link the environment file where the source tree expects it:

```bash
sudo ln -s /etc/patchtrack/.env /opt/patchtrack/.env
```

### 6. Install and start the systemd units

```bash
sudo install -m 0644 \
  /opt/patchtrack/deploy/systemd/patchtrack.target \
  /opt/patchtrack/deploy/systemd/patchtrack.service \
  /opt/patchtrack/deploy/systemd/patchtrack@.service \
  /opt/patchtrack/deploy/systemd/patchtrack-migrate.service \
  /opt/patchtrack/deploy/systemd/patchtrack-backup.service \
  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable patchtrack-migrate.service patchtrack.target \
  patchtrack.service \
  patchtrack@identity patchtrack@inventory patchtrack@compliance \
  patchtrack@reporting patchtrack@gateway patchtrack-backup.service
sudo systemctl start patchtrack.target
```

`patchtrack@.service` is a template. The instance name selects the service
directory and the per-instance `ports/` file. `patchtrack-migrate.service` runs
first; every instance requires it. `patchtrack-backup.service` runs the data
archive worker.

### 7. Verify

```bash
curl -fsSk https://127.0.0.1:8005/readyz
curl -fsSk https://127.0.0.1:8005/healthz
systemctl status 'patchtrack@*' patchtrack-backup --no-pager
journalctl -u 'patchtrack@*' -u patchtrack-backup --since '10 minutes ago'
```

`readyz` is `ready` when the gateway can reach identity, inventory, compliance
and reporting and the database answers. The sign-in page should load. Open
`https://<host>:8005` and use the one-time "create administrator" form.

### 8. Create the first administrator

The browser form is the normal path. To create one non-interactively, use the
gateway's bootstrap endpoint exactly as the installer does; it works only while
zero users exist:

```bash
curl -fsSk -X POST https://127.0.0.1:8005/api/session/bootstrap \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"a long password","display_name":"Administrator"}'
```

The account is forced to change its password at first sign-in.

### 9. Configure integrations and policy

Use the console: **Administration → Integrations**, **Administration →
Policy**, **Administration → Organisation**, **Reporting → Schedules**. The
in-app scheduler runs collection, the daily snapshot, audit purge and report
jobs; no cron entry or systemd timer is involved.

### 10. Manual uninstallation

```bash
sudo systemctl disable --now patchtrack.service patchtrack.target \
  'patchtrack@*' patchtrack-backup.service patchtrack-migrate.service
sudo rm -f /etc/systemd/system/patchtrack*.service \
  /etc/systemd/system/patchtrack.target
sudo systemctl daemon-reload
sudo rm -rf /opt/patchtrack /opt/patchtrack-venv
```

Configuration is in `/etc/patchtrack`, reports and backups in
`/var/lib/patchtrack`, and the database is in the PostgreSQL cluster. The
guided uninstaller below removes only what the installer created and preserves
data by default.

## Guided uninstallation (recommended)

```bash
sudo ./uninstall.sh --check
sudo ./uninstall.sh
sudo ./uninstall.sh --purge-data
```

The uninstaller reads `/etc/patchtrack/install.json`, stops and disables the
systemd units, removes the installer-owned unit files, application tree,
virtualenv and managed configuration, and verifies the result. It **preserves
the database and the data directory** unless `--purge-data` is given. Files in
the configuration directory that the installer did not create are reported and
left in place. `--keep-account` leaves the service account.

`--purge-data` drops the local database and role created by the installer and
deletes `/var/lib/patchtrack` (reports, backups, restore uploads, Solaris
inbox, TLS certificate). An external database is never touched.

The distribution packages stay installed, because they may be shared with
other software on the host: `python3.12`, `python3.12-pip`,
`postgresql-server`, `postgresql`, `postgresql-contrib`, `tzdata` and
`ca-certificates`. Remove them with `dnf` only after checking nothing else
uses them. The PostgreSQL data directory is not deleted by the uninstaller.

### Removing sample data without uninstalling

```bash
sudo ./uninstall.sh --purge-sample-data
```

This deletes only rows marked as synthetic and the PDFs generated from those
snapshots. The application, services, database and configuration stay in
place.

## Upgrade

See [upgrade-rollback.md](upgrade-rollback.md). The upgrader takes a backup,
stages the new tree, rebuilds the virtualenv, applies migrations and restores
the previous tree, virtualenv and database if any step fails.
