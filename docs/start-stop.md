# Starting and stopping PatchTrack gracefully

PatchTrack is five systemd services around a local PostgreSQL cluster. The
order matters: the application services and the backup worker must stop before
PostgreSQL, and PostgreSQL must be accepting connections before the services
start. A normal stop asks each process to finish what it is doing; a forced
kill can leave an interrupted report, collection or backup for the next start
to clean up.

## The normal commands

`patchtrack.service` is a compatibility wrapper that starts and stops
`patchtrack.target`. The target groups the five `patchtrack@` instances and the
backup worker; every instance requires `patchtrack-migrate.service`, which is a
one-shot that applies pending migrations before any service starts.

```bash
sudo systemctl start patchtrack      # start the whole application
sudo systemctl stop patchtrack       # stop it gracefully
sudo systemctl restart patchtrack    # stop, then start
sudo systemctl status patchtrack     # active/inactive and recent output
sudo systemctl is-enabled patchtrack # enabled at boot
```

The target is enabled at boot. To stop PatchTrack starting automatically:

```bash
sudo systemctl disable patchtrack
```

That does not stop a running instance.

### Individual units

| Unit | Role |
|---|---|
| `patchtrack@identity` | Users, roles, sessions, audit trail (port 8001) |
| `patchtrack@inventory` | Asset and patch ingestion, reconciliation (8002) |
| `patchtrack@compliance` | Evaluation engine, snapshots, findings (8003) |
| `patchtrack@reporting` | PDF generation, schedules, email delivery (8004) |
| `patchtrack@gateway` | Web UI, session/CSRF, API fan-out and TLS (8005) |
| `patchtrack-backup` | Data-archive worker |
| `patchtrack-migrate` | One-shot schema migration, required before instances |

Restart one service after a configuration change:

```bash
sudo systemctl restart patchtrack@gateway
journalctl -u patchtrack@gateway -f
```

`/etc/patchtrack/.env` and `/etc/patchtrack/ports/<instance>` are read at
start, so a restart is required after changing them.

## Logs

```bash
sudo journalctl -u 'patchtrack@*' -f          # all five services
sudo journalctl -u patchtrack-backup -f       # backup worker
sudo journalctl -u 'patchtrack@*' --since today
sudo journalctl -u 'patchtrack@*' -p warning
sudo journalctl -u postgresql --since today
```

The same output is recorded in the journal for the lifetime systemd keeps;
see [logging.md](logging.md) for retention and query recipes.

## Stop and start order

A normal stop runs in dependency order. If you stop units by hand, use:

```bash
# Stop the application first.
sudo systemctl stop patchtrack.service patchtrack.target
sudo systemctl stop patchtrack@gateway
sudo systemctl stop patchtrack@reporting patchtrack@compliance \
  patchtrack@inventory patchtrack@identity
sudo systemctl stop patchtrack-backup

# PostgreSQL last.
sudo systemctl stop postgresql
```

Start in the opposite order:

```bash
sudo systemctl start postgresql
sudo systemctl start patchtrack-migrate.service
sudo systemctl start patchtrack.target
```

`patchtrack.target` starts the backup worker and all five instances. Verify
readiness rather than relying on the command's exit status:

```bash
curl -fsSk https://127.0.0.1:8005/readyz
curl -fsSk https://127.0.0.1:8005/healthz
```

`readyz` is `ready` when the four backend services answer and the database is
usable. The sign-in page should also load. On first start the gateway
generates a self-signed certificate, so `-k` (or the organisation's CA) is
expected.

Do not stop PostgreSQL first, and do not use `kill -9` or `systemctl kill` on
a healthy service. Those skip graceful shutdown and can require database crash
recovery, leave a half-written report or leave a backup row in `running` until
the worker's next start marks it failed.

## Restart semantics

```bash
# One service, keeping the others up:
sudo systemctl restart patchtrack@reporting

# Restart everything after editing .env:
sudo systemctl restart patchtrack.target patchtrack-backup

# Re-run migrations without rebuilding anything:
sudo systemctl restart patchtrack-migrate.service
```

`restart` sends `SIGTERM`, waits for the process to exit within
`TimeoutStopSec=30`, then starts it again. Uvicorn finishes in-flight requests;
the in-app scheduler stops within about five seconds.

Changes to database schema only take effect through the migration unit, which
`patchtrack.target` starts. `restart` of an individual service does not run
migrations.

## Scheduled work across a stop

- An in-flight collection or snapshot may outlive the shutdown window. The
  scheduler deliberately stops waiting after five seconds; the job's
  `next_run_at` is still pending, so it runs after the next start. No data is
  marked collected that was not.
- A report being generated may be interrupted. On restart, a report left in
  `generating` is detectable on the Reports screen; generate it again. A
  completed report and its file are independent of the stop.
- A backup archive interrupted by the stop is left incomplete and is marked
  failed on the worker's next start. The database row says failed; create a new
  backup. Do not download the partial file (it is not listed as completed).
- Stopping PostgreSQL while the application is still writing can abort a
  transaction. The application's next request fails and is retried; stop the
  services first as above.

## Check that everything stopped

```bash
systemctl status 'patchtrack@*' patchtrack-backup patchtrack-migrate \
  --no-pager
sudo journalctl -u 'patchtrack@*' -n 20
sudo systemctl status postgresql
```

The gateway's last lines should show a clean shutdown, and PostgreSQL's log a
`database system is shut down` message. If a unit remains `active` after the
timeout, inspect its log before escalating.

## Host reboot

The units are enabled at boot. PostgreSQL starts first (every application unit
has `After=postgresql.service`), migrations run, then the services and the
backup worker start. The scheduler resumes due work and the backup worker
resumes polling its queue. After a reboot, check `/readyz` and
`systemctl status 'patchtrack@*'`.

## Maintenance windows

| Change | Downtime? | Required action |
|---|---|---|
| Application configuration in `.env` | Brief | `systemctl restart patchtrack.target patchtrack-backup` |
| Per-instance port file | Brief | Restart that instance |
| Gateway certificate upload | None | Applies to new connections; no restart |
| SMTP relay saved in Settings | None | Applies to the next delivery |
| Retention or timezone saved in Settings | None | Applied by the next scheduler pass or report |
| New migration (upgrade) | Yes | `upgrade.sh` stops the services, migrates, verifies and restarts |
| Database restore | Yes | Stop all writers first; see [backup-restore.md](backup-restore.md) |
| Rotating the JWT secret or service token | Brief | Restart every service that consumes it; users sign in again for the JWT |
| Rotating the PostgreSQL password | Brief | Update the secret file and restart every service, or the connection fails |
| Kernel/host reboot | Yes | Units start at boot; verify afterwards |

For a planned maintenance stop, disable the scheduler first if a long-running
job must not start during the window, or set the relevant job's enabled flag at
**Reporting → Schedules → System jobs**. A normal stop already interrupts new
scheduler work; disabling is useful when the window is long and jobs would
otherwise start immediately after the restart.

## Recovering from an ungraceful stop

If the host lost power or a process was killed:

1. Start PostgreSQL first and let crash recovery finish before starting the
   application. `pg_isready` reports when it is accepting connections.
2. Start the application normally. The migration unit verifies the schema.
3. Check `shared.scheduled_jobs` for a job whose `last_started_at` is newer
   than its `last_finished_at`, and `shared.backup_runs` for a `running`
   archive. The backup worker marks its own interrupted runs failed at
   startup; a scheduled job whose process died is retried because its
   `next_run_at` was not advanced when it did not finish.
4. Check **Operational health**, the Reports screen for `generating`, and the
   audit trail for the last events before the stop.
5. Generate a fresh report or backup if an interrupted one matters; do not
   reuse a partially written file.

Never delete a `-wal` file or the PostgreSQL data directory to "fix" a crash.
Let PostgreSQL recover, then use the documented restore procedure if the
database is genuinely corrupt.
