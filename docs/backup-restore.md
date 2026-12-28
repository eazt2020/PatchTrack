# Backup and restore

Two things must be backed up: the PostgreSQL database and the report
directory. Everything else (application files, virtualenv, systemd units) can
be reinstalled from the release archive; configuration and bootstrap secrets
are small and must be protected separately.

## What lives where

| Path | Contents | Backup |
|---|---|---|
| PostgreSQL database `patchtrack` | Users, inventory, assessments, snapshots, findings, report metadata, settings | Yes |
| `/var/lib/patchtrack/reports` | Archived PDF bytes; metadata and SHA-256 are in the database | Yes |
| `/var/lib/patchtrack/backups` | Archives produced by the worker | As needed |
| `/etc/patchtrack` | `.env`, `install.json`, `secrets/`, `ports/` | Yes; it contains credentials |
| `/var/lib/patchtrack/tls` | Generated or uploaded certificate and key | Yes, or re-issue |
| `/opt/patchtrack`, `/opt/patchtrack-venv` | Release tree and runtime | No; reinstall |

The report directory and the database must be restored from the **same point
in time**. A PDF whose row is missing is unreachable; a row without its file
is reported as "file unavailable".

## In-app data archive

**Administration → Data backups** queues one portable archive. A scheduled job
(`reporting.backup`) can also queue one; `patchtrack-backup.service` writes it.
The worker runs `deploy/backup/backup-worker.sh` with the host's `pg_dump` and
`pg_restore`.

### Archive layout

```
patchtrack-backup-<UTC>-<id>.tar.gz
├── manifest.json       format, app/schema version, sizes, digests, counts
├── database.dump       pg_dump custom format (excluded tables listed below)
├── reports.tar.gz      report directory, excluding half-written *.tmp files
├── SHA256SUMS          digests of the two data files
└── RESTORE.txt         short restore instructions and the secret caveat
```

Excluded from the database dump: `identity.refresh_tokens`,
`identity.login_attempts`, `shared.backup_runs`, `shared.backup_worker`.
Secrets, `.env`, TLS keys and the database password are **not** in the archive.
The SMTP password is encrypted with the installation's
`PATCHTRACK_SECRETS_KEY`; it cannot be decrypted on a different installation,
so re-enter it after restoring.

### Worker and retention

```bash
systemctl status patchtrack-backup
journalctl -u patchtrack-backup -f
```

`PATCHTRACK_BACKUP_POLL_SECONDS` (default 10) controls polling.
`PATCHTRACK_BACKUP_RETENTION` is the initial archive count; the live value is
on the Data backups screen (1–90). The worker applies it after each successful
archive. Size `/var/lib/patchtrack/backups` for *(database + reports) ×
retention*.

Download important archives or copy the backups directory to the
organisation's backup system; the local retention count is not an off-host
backup.

### Restore from the console

A completed archive can be selected on **Administration → Data backups →
Restore**, or a downloaded archive can be uploaded there. The worker:

1. verifies the archive's SHA-256 and every digest in `SHA256SUMS`;
2. checks the application and schema versions against the running
   installation (same release, not newer schema);
3. extracts the report files and database into a temporary area;
4. snapshots the current report directory to
   `pre-restore-reports-<UTC>.tar.gz` in the backups directory;
5. creates a new database, `pg_restore`s into it, renames it over the live
   database and replaces the report directory;
6. records the result in `shared.restore_runs`.

The previous database is kept as `patchtrack_pre_restore_<UTC>`; drop it after
verification. Uploaded files are removed after the attempt.

## Manual database backup

As `patchtrack` (or root), using the URL from the secret file:

```bash
URL=$(sudo cat /etc/patchtrack/secrets/database_url | sed 's/+psycopg//')
sudo -u patchtrack pg_dump "$URL" --format=custom --no-owner --no-privileges \
  --exclude-table-data=identity.refresh_tokens \
  --exclude-table-data=identity.login_attempts \
  --exclude-table-data=shared.backup_runs \
  --exclude-table-data=shared.backup_worker \
  --file /var/lib/patchtrack/backups/manual-$(date -u +%Y%m%dT%H%M%SZ).dump
```

For a consistent pair, also archive the report directory:

```bash
sudo tar -czf /var/lib/patchtrack/backups/reports-$(date -u +%Y%m%dT%H%M%SZ).tar.gz \
  --exclude='*.tmp' -C /var/lib/patchtrack/reports .
```

## Manual full restore

Stop the writers first. PostgreSQL remains up.

```bash
URL=$(sudo cat /etc/patchtrack/secrets/database_url | sed 's/+psycopg//')
ADMIN="$(printf '%s' "$URL" | sed 's#/patchtrack?.*#/postgres#')"

sudo systemctl stop patchtrack.service patchtrack.target \
  'patchtrack@*' patchtrack-backup

# Keep the current database rather than overwriting it.
sudo -u patchtrack psql "$ADMIN" -c \
  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity \
    WHERE datname = 'patchtrack' AND pid <> pg_backend_pid()"
sudo -u patchtrack psql "$ADMIN" -c \
  'ALTER DATABASE patchtrack RENAME TO patchtrack_before_restore'
sudo -u patchtrack psql "$ADMIN" -c \
  'CREATE DATABASE patchtrack OWNER patchtrack'

sudo -u patchtrack pg_restore --dbname "$URL" --no-owner --no-privileges \
  --single-transaction /path/to/database.dump

# Replace the report directory (it is owned by patchtrack).
sudo find /var/lib/patchtrack/reports -mindepth 1 -delete
sudo tar -xzf /path/to/reports.tar.gz -C /var/lib/patchtrack/reports

sudo systemctl start patchtrack.target
curl -fsSk https://127.0.0.1:8005/readyz
```

Drop `patchtrack_before_restore` only after the restored installation has been
verified.

## Restore the database with a different PostgreSQL cluster

If the backup and the new host use the same PostgreSQL major version, the
dump restores directly. If not, use the `pg_dump`/`pg_restore` pair for the
newer major version (or a plain-format dump) rather than copying the cluster
files.

## Off-host backup

The local archive is for disaster recovery of this installation. Copy it,
together with the report archive and a protected copy of
`/etc/patchtrack/secrets` and `/var/lib/patchtrack/tls`, to the
organisation's backup system. The secrets are required to read the SMTP
password and TLS key after a rebuild; the database dump alone does not contain
them.

## Troubleshooting

| Symptom | Check |
|---|---|
| Backup stays `queued` | `systemctl status patchtrack-backup`; `journalctl -u patchtrack-backup`. The screen's worker tile turns "Not running" when no heartbeat arrives for 60 seconds. |
| `failed` with a tar error | Confirm `/var/lib/patchtrack/reports` exists, is readable by `patchtrack`, and that `*.tmp` files are being excluded. |
| Download says "file unavailable" | The row is complete but its file was removed outside PatchTrack. Restore the backups directory from an off-host copy; do not edit the digest. |
| Restore refuses the archive | The archive's application version differs, or its schema is newer. Install the matching release first. |
| Restore leaves the worker `running` | The service was interrupted. On the next start the worker marks the interrupted run failed; request the restore again. |

## Periodicity

| Data | Recommended |
|---|---|
| Database + reports | Daily at minimum; before every upgrade or OS change |
| `/etc/patchtrack` and TLS | After any configuration change |
| Off-host copy | Daily, retained per the organisation's policy |
| Restore test | Quarterly, into a scratch host or database |
