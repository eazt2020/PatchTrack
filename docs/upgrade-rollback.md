# Upgrade and rollback

An upgrade replaces the installed application tree and virtualenv, refreshes
the installer-owned systemd units, applies database migrations and starts the
same five services again. It is not a rolling upgrade: every service stops
before the tree is swapped, and the target is started once the new tree is in
place.

`upgrade.sh` takes a mandatory backup first and automatically restores the
previous tree, virtualenv, units, configuration and database if any step
fails. The backup is never deleted automatically.

## Migrating from the former container deployment

This release cannot upgrade a container installation in place. Move the data:

1. On the old host, create a data archive from **Administration → Data
   backups**, or take a `pg_dump --format=custom` and a tar of the report
   volume/exported report directory. Copy `/etc/patchtrack` as well; it holds
   the secrets and the SMTP key.
2. On the new host, run the native `install.sh` (a separate host is simplest;
   the old stack can stay up while the new one is verified).
3. Stop the new services, restore the database and report files with
   [backup-restore.md](backup-restore.md), and start them again.
4. Keep the old host and its volumes until the new installation has been
   verified, including a report download and a backup.

`uninstall.sh` in this release refuses a container manifest rather than
silently leaving containers behind; use the previous release's uninstaller for
the old host.

## Before you start

- The host must run a **native** installation created by this release's
  `install.sh`. A container installation is refused; export its data and
  reinstall natively instead.
- Only a published release may be the source. This release recognises 3.0.3, 3.0.7 and 3.1.0. A host on the retracted 3.0.5 is refused and must be reinstalled
  on a published release with its data restored.
- Run `upgrade.sh` from the unpacked **new** release directory, not from the
  installed `/opt/patchtrack` tree.
- The database role needs `CREATEDB` and `CONNECT` on the maintenance
  database so a failed migration can be rolled back.
- Keep at least twice the application-tree size plus the virtualenv size free
  under the backup directory; the preflight checks this.

## Preflight and backup

```bash
sudo ./upgrade.sh --version 3.1.0 --check   # preflight only
sudo ./upgrade.sh --version 3.1.0          # perform the upgrade
```

The target version can also be supplied with `PATCHTRACK_UPGRADE_VERSION` or
`PATCHTRACK_VERSION`. The preflight checks root, the manifest, the source and
target paths, the current and new versions, the service account, the
installer-owned units, `psql`/`pg_dump`/`pg_restore`, the maintenance
connection, PostgreSQL reachability, current readiness, free space and the
staging paths.

The backup is written under `/var/lib/patchtrack/upgrades/upgrade-<UTC>/`:

| Path | Contents |
|---|---|
| `app/` | The previous application tree |
| `config/` | `/etc/patchtrack` (`.env`, `install.json`, secrets, ports) |
| `database.dump` | `pg_dump --format=custom` of the whole database |
| `upgrade.json` | Versions, paths and timestamp |

## What the upgrade does

1. copies the new release beside the installed tree and swaps it in;
2. verifies every managed file matches the new release, so a partial copy is
   caught before any service starts;
3. refreshes the installer-owned units (`patchtrack@.service`, the migration,
   backup and target units, and the wrapper) and reloads systemd;
4. updates `PATCHTRACK_VERSION` in `/etc/patchtrack/.env`;
5. stops `patchtrack.service`/`patchtrack.target`, the five instances and the
   backup worker; PostgreSQL stays up;
6. renames the old virtualenv aside, creates the new one and installs the
   hashed requirements from the new release;
7. restarts `patchtrack-migrate.service` and checks it succeeded;
8. starts `patchtrack.target` and waits for `/readyz`;
9. verifies `/healthz`, the sign-in page and `/api/version` equals the target
   release;
10. records the new version in `install.json` and removes the previous tree
    and virtualenv (the backup remains).

## Verification

```bash
curl -fsSk https://127.0.0.1:8005/readyz
curl -fsSk https://127.0.0.1:8005/api/version
sudo systemctl status 'patchtrack@*' patchtrack-backup --no-pager
sudo journalctl -u 'patchtrack@*' -u patchtrack-backup --since '15 minutes ago'
```

| Check | Expected |
|---|---|
| `/readyz` | `status: ready`, four services `ok` |
| `/api/version` | the new release tag |
| Units | every `patchtrack@` instance and the backup worker active |
| Logs | no traceback in the last 15 minutes |
| Reports | the Reports screen lists the existing history; a new PDF generates |
| Data | snapshot history and the audit trail are unchanged |

## Automatic rollback

If any step fails, the upgrader:

1. stops the services it started;
2. restores `.env` and `install.json` from `config/`;
3. restores the previous unit files and reloads systemd;
4. restores or re-copies the previous application tree;
5. restores the previous virtualenv;
6. if migrations had started, terminates the failed database's connections,
   renames it to `patchtrack_failed_upgrade_<UTC>`, creates a new database and
   runs `pg_restore` from `database.dump`;
7. starts `patchtrack.target` and waits for readiness.

The failed database is deliberately kept beside the restored one so an
investigation does not lose evidence. Drop it after verification.

## Manual rollback

If the automatic rollback cannot finish, restore from the backup by hand:

```bash
BACKUP=/var/lib/patchtrack/upgrades/upgrade-<UTC>

sudo systemctl stop patchtrack.service patchtrack.target \
  'patchtrack@*' patchtrack-backup

# Application tree and virtualenv. The upgrader may have left the previous
# tree and virtualenv beside the new ones as *.upgrade-old; use those when
# present, otherwise rebuild them from the backup.
sudo rm -rf /opt/patchtrack /opt/patchtrack-venv
if [ -d /opt/patchtrack.upgrade-old ]; then
  sudo mv /opt/patchtrack.upgrade-old /opt/patchtrack
else
  sudo cp -a "$BACKUP/app" /opt/patchtrack
fi
if [ -d /opt/patchtrack-venv.upgrade-old ]; then
  sudo mv /opt/patchtrack-venv.upgrade-old /opt/patchtrack-venv
else
  sudo python3.12 -m venv /opt/patchtrack-venv
  sudo /opt/patchtrack-venv/bin/pip install --require-hashes \
    -r /opt/patchtrack/deploy/requirements/requirements.lock.txt
fi

# Configuration.
sudo cp -a "$BACKUP/config/." /etc/patchtrack/

# Database.
sudo runuser -u postgres -- psql -c \
  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity \
    WHERE datname = 'patchtrack' AND pid <> pg_backend_pid()"
sudo runuser -u postgres -- psql -c \
  'ALTER DATABASE patchtrack RENAME TO patchtrack_failed_upgrade'
sudo runuser -u postgres -- psql -c \
  'CREATE DATABASE patchtrack OWNER patchtrack'
sudo pg_restore --dbname 'postgresql://patchtrack:<password>@127.0.0.1:5432/patchtrack' \
  --no-owner --no-privileges --single-transaction "$BACKUP/database.dump"

sudo systemctl daemon-reload
sudo systemctl start patchtrack.target
curl -fsSk https://127.0.0.1:8005/readyz
```

Replace `<password>` with the value in
`/etc/patchtrack/secrets/database_url`, or use that URL directly.

## Offline upgrades

The installer records `installation_mode=offline` and the wheelhouse path in
`install.json`. `upgrade.sh` reuses them when rebuilding the virtualenv. Keep
the new release's wheels in that directory before starting the upgrade; a
missing wheel fails the upgrade and triggers rollback. See
[offline-deployment.md](offline-deployment.md).

## Reporting a failed upgrade

Keep the entire `upgrade-<UTC>` directory and the failed database until the
investigation closes. The run log is under `/var/log/patchtrack/upgrade-*.log`
(see [logging.md](logging.md)).
