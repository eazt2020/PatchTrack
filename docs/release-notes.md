# Release notes

## 3.1.0 — 2026-12-28

- **The container deployment was removed.** PatchTrack now ships only the native RHEL/Rocky 9 installation: five systemd services around a local PostgreSQL cluster, a `patchtrack-backup.service` worker and a `patchtrack.target` grouping them. There is no Dockerfile, Compose file, image or container runtime.
- **RPM package.** `scripts/build-rpm.sh` builds a `patchtrack-3.1.0` architecture-specific RPM containing the application tree, systemd units and the pinned Python wheelhouse. `dnf install patchtrack` provisions the virtualenv; `patchtrack-setup` creates the database, secrets and services. The RPM is suitable for a Satellite content view and for an air-gapped local repository.
- `install.sh`, `uninstall.sh` and `upgrade.sh` were rewritten for the native layout. They manage the local database, the virtualenv, file-backed secrets and the systemd units, and preserve data unless `--purge-data` is given.
- Requirements moved from `deploy/container/` to `deploy/requirements/`. Offline installation uses a wheelhouse and, for fully air-gapped hosts, a local RPM directory; image bundles are gone.
- `scripts/build-offline-bundle.sh` builds one bundle containing the release archive, every pinned Python wheel and the required RPMs. `install.sh --offline --wheelhouse ...` covers Satellite-only hosts; adding `--rpm-dir ...` disables every dnf repository for a fully air-gapped host.
- Existing container installations cannot be upgraded in place by this release's `upgrade.sh`; export the data and install natively. The release notes below describe the historical container deployment and are retained for audit.

## Release assets

- `patchtrack-3.1.0-1.el9.x86_64.rpm` — native systemd application, five systemd units and the pinned Python wheelhouse.
- `patchtrack-setup` — the provisioning command installed at `/usr/bin/patchtrack-setup`; it creates the database, secrets, virtualenv and services.
- `SHA256SUMS` — verify both files before use.

## Install

Satellite-connected host:

```bash
sudo dnf install ./patchtrack-3.1.0-1.el9.x86_64.rpm
sudo patchtrack-setup
```

Fully air-gapped host: install the RPM together with its dependency RPMs using `dnf --disablerepo='*' --noplugins --setopt=install_weak_deps=False install /path/to/rpms/*.rpm`, then run `sudo patchtrack-setup`.

The RPM is unsigned; sign it for the organisation's repository if required. Build one RPM per architecture; this asset is x86_64.

## 3.0.7 — 2026-11-01

Executive dashboard insights and lower request latency. Migrations
`023_report_board_pack`, `024_solaris_ssh_targets` and `025_search_indexes` are
applied by the migrate service on start-up.

### Executive dashboard

- **Remediation SLA.** Current findings are bucketed by the due date stored on
  each finding — overdue, due within seven days, on track and undated — with the
  oldest overdue advisories and their affected server counts. The findings list
  now filters overdue by the same stored date instead of assuming 30 days from
  release.
- **Findings severity mix and gap-to-target.** The dashboard shows the severity
  breakdown in the same panel grid, while the target tile states how many
  servers are short of the target and the quarterly target.
- **Top movers, concentration and exclusions.** Business-service movement is
  compared across the two most recent recorded months; the missing-patch curve
  shows how much of the backlog sits on the most affected servers; and excluded
  assets are grouped by the reason they left the denominator.
- **Data freshness by source.** Every configured integration is listed with
  its last successful collection, age and freshness verdict, including sources
  that have never synced.
- **Click-through.** KPI tiles, business-service rows and status charts open
  the server register narrowed to the same state, group or filter.
- **Board pack export.** **Export board pack** queues the new `board_pack`
  report from the latest daily snapshot and downloads it when ready.
- **Rearrangeable panels.** **Arrange panels** turns on drag handles on every
  dashboard panel. Drag a panel anywhere in the grid, or focus its handle and
  use the arrow keys, Home and End; the order is remembered per browser, and
  **Reset layout** restores the default.
- **Neon console theme.** The interface now uses the reference board's palette:
  a near-black indigo canvas with magenta, violet and cyan washes, gradient KPI
  values and chart marks, and colour-coded status pills. The chart palette was
  retuned with it, including a previously missing `critical` status colour.
- **Reports match the theme.** PDF reports carry the same magenta–violet–cyan
  accent band, violet headings and colour-coded KPIs and status cells, with
  print-safe darkened tones. The page itself stays white so reports print and
  photocopy cleanly.
- **Product branding.** The PatchTrack mark is now part of the console: the
  logo with the *Track · Monitor · Stay Compliant* tagline on the sign-in page
  and report cover, and the square mark in the sidebar, PDF running header and
  browser tab. An organisation logo uploaded under Settings still takes
  precedence in reports.
- **Optional sample data at installation, removable on its own.** The guided
  installer can seed a synthetic estate (default 100 servers, five years) after
  the stack starts; `--sample-data`, `--sample-assets` and `--sample-years`
  cover non-interactive use. `uninstall.sh --purge-sample-data` removes only
  the rows the seed marked synthetic — assets, assessments, findings, demo
  snapshots, reconciliation conflicts and reports generated from them, with
  their PDFs — and leaves the application, containers, images, volumes,
  configuration and real data in place.
- **AssetExplorer collection matches the published V3 API.** The connector
  now calls `GET /api/v3/asset_servers` with `input_data` paging
  (`start_index`/`row_count`, 100 rows maximum), sends the on-premise
  integration key in the `AUTHORIZATION` header, and reads the
  `response_status` / `list_info.has_more_rows` envelope with rows under
  `asset_servers`. The previous probe used a path and `page`/`size`
  parameters that AssetExplorer does not serve. Older builds remain selectable
  with `extra.api_path=/api/v3/assets`.
- **Satellite collection works in Simple Content Access organisations.** The
  connector no longer sends an implicit `subscription_status = valid` host
  filter, which returned zero hosts when Satellite reports SCA hosts as
  `unknown`/`disabled`; `extra.host_search` replaces it for administrators who
  want a narrower scope. Foreman-style `2026-09-30 16:30:00 UTC` timestamps
  are now parsed as UTC instead of being discarded, and `extra.workers`
  controls errata concurrency (the previous setting was never read).
- **SCCM collection rejects an empty or error-shaped response.** A 200 body
  without a `value` array (an error envelope, `{}`, a proxy page) now fails the
  run instead of reporting a fully patched estate. `extra.api_path` points the
  connector at a facade route other than `/SMS_REST/DeviceCompliance`, the
  first address from the native `IPAddresses` array is used for matching, and
  updates without an identifier are dropped. The documentation now states that
  the native Administration Service cannot serve this contract directly: its
  `Device` class has no missing-updates projection and it requires
  Windows-integrated authentication.
- **Solaris is collected directly from each host.** The Solaris integration now
  manages many SSH targets instead of depending on a central configuration
  manager: each host has its own address, key reference and pinned SHA-256 host
  key, and a sync contacts enabled targets concurrently. Solaris 11.4+ hosts
  report the latest IPS SRU as a pending finding; Solaris 10 hosts, which can
  only enumerate installed patches, are diffed against an administrator-supplied
  baseline — with no baseline the host is Unknown and no assessment is written.
  A failed host never becomes a zero-finding assessment, and the watched-inbox
  ingestion remains available when no SSH targets are configured. Hosts run the
  new read-only `deploy/solaris/collect-solaris` collector through an SSH forced
  command.
- **Remediation due dates are recorded.** Findings now store the policy due
  date at evaluation time, so the SLA buckets and the overdue filter populate
  for collected data. Existing undated findings are backfilled on the next
  compliance refresh; a date already recorded is never rewritten.

### Performance

- **Compliance refresh writes the population in one round trip.** The state
  upsert was one statement per asset; a thousand-asset estate made a scheduled
  refresh take roughly 440 ms. It is now a single `executemany` (about 70 ms
  for the whole refresh, including evaluation).
- **Dashboard panels make fewer queries.** The freshness panel resolves both
  headline tiles and every source in two queries instead of four, the movers
  panel reads both months and their groups in two instead of five, and the
  server register derives its page total from the stats query unless a
  compliance-state filter is applied.
- **Reports no longer query deliveries per row.** A reports page loads the
  five most recent delivery attempts for every report in one query instead of
  one query per report, and the integrations list resolves each source's
  latest and latest-successful run together.
- **Substring search has trigram indexes.** Migration `025_search_indexes`
  adds `pg_trgm` GIN indexes on hostname, FQDN, owner, department and location
  so the register's leading-wildcard search can use an index instead of a
  sequential scan as the estate grows.

### Upgrade

- **Only published releases can be upgraded from.** The retracted 3.0.5 is no
  longer a valid source; 3.0.3 and 3.0.7 are the published releases. A host on
  3.0.5 is refused with an instruction to reinstall a published release and
  restore its data, and 3.0.5 can no longer be selected as a target.
- **The upgrade replaces everything, all at once.** Every managed file and
  symlink in the installed tree is compared with the staged release before any
  container starts, and an installer-owned `patchtrack.service` unit is
  refreshed. All containers are then recreated simultaneously from the new
  image with `--force-recreate --remove-orphans`; no rolling replacement is
  used, so no old component keeps serving beside the new release.

## 3.0.6 — 2026-10-30

Console, backup and operations release. It adds migrations `021_restore_runs`
and `022_restore_uploads`; the migrate service applies them on start-up and no
manual step is needed.

### Restore from the console

- **Data backups can be restored in place.** Archives now have a **Restore**
  action next to Download. A dialog requires typing `RESTORE`; the request is
  audited, queued in `shared.restore_runs` and performed by the backup worker.
  Only one restore runs at a time, and new backups wait for it to finish.
- **Restore a downloaded archive too.** **Restore from a downloaded archive**
  accepts the `.tar.gz` saved earlier, streams it to a separate
  `restore-uploads` volume, checks its manifest before queueing and deletes the
  upload after the attempt. Ordinary requests keep the 64 MiB body limit;
  only this route accepts the larger `PATCHTRACK_RESTORE_UPLOAD_MAX_BYTES`
  (4 GiB default).
- **Guarded and reversible.** The worker verifies the archive's SHA-256 and
  internal checksums, refuses another release's archive or a newer schema, keeps
  the previous database as `patchtrack_pre_restore_<UTC>`, snapshots the report
  volume before replacing it, and records the result in a new Restore history
  table on the screen. Failed restores change nothing.
- **The worker gets three capabilities.** `CHOWN`, `DAC_OVERRIDE` and `FOWNER`
  let its `tar` write the report volume as `1001:0`; every other capability
  remains dropped.

### Operations

- **Operational health probes readiness, not liveness.** Each service row now
  calls `/readyz`, so a service whose database connection is down shows
  unreachable instead of healthy. The database and backup worker appear as
  their own rows, and the backup worker's heartbeat clears only when it is
  running.
- **Status colours everywhere.** Operational health, audit outcomes and backup
  states use green for good, red for failure, amber for pending and grey for
  unknown.
- **Report dates are unambiguous.** PDFs print DD/MM/YYYY with no time or
  timezone abbreviation, after converting to the display timezone.

### Console

- **Create user works again.** The new-account form reused element IDs that the
  user table and sidebar already used, so the button submitted an empty
  username and the service returned `422`. The form now has its own IDs.
- **Fluid motion.** Page content enters with a short easing curve, navigation
  glides between items, buttons lift on hover, dialogs fade in over a blurred
  backdrop, meters animate to their value and the mobile filter panel expands
  smoothly. All of it is disabled under `prefers-reduced-motion`, and the route
  entrance is removed after it plays so silent refreshes do not replay it.

## 3.0.5 — 2026-10-30 (withdrawn)

This release was retracted after publication and is not a supported install or
upgrade source. Reinstall a published release (3.0.3 or 3.0.7) and restore the
deployment's data instead of upgrading from 3.0.5.

Console-only release; no database migration is required.

- **KPI percentages line up.** The Compliant tile on the executive dashboard and
  Server inventory now right-aligns its share like the neighbouring tiles, in
  bold green.
- **Unknown share stands out.** The "Unknown / no data" percentage uses the same
  amber as its meter bar, in bold, instead of neutral grey.

## 3.0.4 — 2026-10-30

Console and deployment release. No database migration is required.

### Deployment

- **Grafana removed.** The optional dashboard service, its provisioning,
  dashboards, read-only database role and `PATCHTRACK_GF_*` / `GF_*` settings
  are gone. The built-in console is the only dashboard. Existing deployments
  that set those variables can drop them; they are ignored.
- **Services start again after the dependency upgrade.** Starlette 1.10 removed
  `add_event_handler`, which the in-app scheduler used; every service failed at
  start-up. The scheduler now composes into the application lifespan and shuts
  down cleanly.

### Console

- **Mobile navigation.** Below 1000px the sidebar becomes an off-canvas drawer
  with a hamburger button, backdrop, Escape handling and `aria-expanded`.
  Previously the sidebar was hidden outright, leaving no way to change area.
- **No horizontal page scroll on phones.** The top bar wraps, TV mode is hidden
  below 560px, and tables and wide charts scroll inside their own panes.
- **Two-up KPI rows.** The dashboard and inventory tiles stay two per row on a
  phone instead of stacking five deep; filters collapse behind a "Filters"
  disclosure below 700px.
- **Visible sign-in field fixed.** The login page no longer displays the hidden
  "Full name" field.
- **Table readability.** Asset IDs no longer break mid-token, operating systems
  read `RHEL 9.4` / `Windows Server 2022` / `SLES` / `Solaris` (full value in
  the tooltip), wide tables show a "Scroll →" hint and are keyboard-scrollable,
  and headers carry column scope.
- **Dialogs and announcements.** Modals trap Tab, focus their first input,
  restore focus on close and swallow Escape; the forced password dialog cannot
  be dismissed. Error alerts now use `role="alert"`, charts carry accessible
  names, and a skip link and visible focus outlines aid keyboard use.
- **Contrast.** Small critical text uses a lighter red (8.5:1) instead of the
  3.6:1 fill colour.

## 3.0.3 — 2026-10-30

Corrective release. It supersedes 3.0.0, 3.0.1 and 3.0.2, which are withdrawn:
each carried defects that could fail a fresh installation or misreport the
installed release. Install 3.0.3 or later, and replace any 3.0.0–3.0.2
deployment.

The release also carries everything that had accumulated in the unreleased
security and integrity work, so the sections below describe the complete
content of 3.0.3 rather than only its corrections.

### Licensing, installer usability and documentation

- **GNU AGPL-3.0.** PatchTrack is licensed under the GNU Affero General
  Public License, version 3 (`AGPL-3.0-only`). The full text is in `LICENSE`
  at the root of the source archive and is copied into the application image
  at `/opt/patchtrack/LICENSE`; the image also carries the
  `org.opencontainers.image.licenses` label.
- **Installer remediation guidance.** `install.sh --check` and the guided
  installer now print a `how to fix` line under every failed or warning
  preflight check. It names the setting, package, repository, proxy or
  air-gap alternative that resolves the problem instead of leaving the
  operator with a bare warning. The same output is shared by `upgrade.sh` and
  `uninstall.sh`, so their prechecks gain the same guidance.
- **Sample screens in the README.** The README now shows the executive
  dashboard (live and recorded period), history and trends, the non-compliant
  register, remediation, inventory and reports, captured from the 100-asset,
  five-year demo seed. Every record in those images is labelled synthetic.
- **Documentation counts.** The README and testing strategy record the current
  suite: 613 tests — 472 unit and 141 database integration.

### Corrections that make 3.0.3 a release

- **Fresh online installation.** Three defects stopped a clean installation on
  a host with no prior PatchTrack data: rollback removed a container data
  directory the host already had, the bootstrap secret files were written with
  an ownership the application containers could not read, and the installer
  accepted an administrator email address that the identity service refuses.
  Each is fixed and covered by an installer test.
- **Reported release.** The console printed a hardcoded `PatchTrack 1.0.0` and
  every FastAPI service advertised `1.0.0`. Both now report the release the
  running image was built from, read from `PATCHTRACK_VERSION`, so a rebuilt
  deployment cannot show a stale version. `GET /api/version` serves the value
  without authentication for monitoring.
- **Withdrawn releases.** 3.0.0, 3.0.1 and 3.0.2 were recalled before use and
  their tags and release archives were deleted. Do not install them.

### In-app data archive for disaster recovery

- **Portable backups from the console.** **Administration → Data backups**
  creates on demand, and the `reporting.backup` system job creates on a
  schedule, one `.tar.gz` containing a `pg_dump` custom-format database dump,
  the report volume, a manifest (application and schema versions, counts,
  digests), `SHA256SUMS` and `RESTORE.txt`. It is intended to rebuild a
  same-release installation after corruption or on a replacement host; full
  restore and migration steps are in
  [backup-restore.md](backup-restore.md#in-app-data-archive).
- **A dedicated worker, not the application image.** The `backup` Compose
  service runs the PostgreSQL image already required by the deployment, so
  `pg_dump` matches the server major version and the air-gap bundle needs no
  new asset. The reporting service only queues work and serves downloads from
  a read-only mount; the worker polls `shared.backup_runs`, writes to a
  temporary directory, and renames the archive into place only after the
  digest is known. A heartbeat distinguishes "queued" from "worker not
  running".
- **Exclusive queue.** A partial unique index permits one queued or running
  archive; a manual request during a scheduled run returns `409` rather than
  starting a second dump.
- **Retention and safety.** The worker keeps the newest N completed archives
  (1–90, default 7, `PATCHTRACK_BACKUP_RETENTION`), removes older rows and
  files after a successful archive, and deletes an archive if its database row
  cannot be completed. Live session tables (`identity.refresh_tokens`,
  `identity.login_attempts`) and the backup queue itself are excluded from the
  dump; no `.env`, JWT secret, service token, TLS key or database password is
  archived. The SMTP password travels encrypted but must be re-entered after a
  restore because its key does not.
- **Migration `020_data_backups.sql`** creates `shared.backup_runs` and
  `shared.backup_worker`. The Compose stack gains a `backup` service and a
  `backups` volume; the reporting service reads that volume read-only. No
  existing table is altered. `PATCHTRACK_VERSION` is now recorded in each
  archive.

### Guided installer with preflight and automatic rollback

- `install.sh` now performs a guided production installation. It asks for the
  application and configuration paths, service account, bind address, HTTPS
  port, certificate name and first administrator, then installs a missing
  Docker runtime with `dnf` after confirmation.
- Every dependency is checked before the first change: OS and architecture,
  root access, SELinux, CPU, memory, disk, account tools, the container
  runtime, the published port, target directories, an existing Compose project
  and (as warnings) the image/package endpoints.
- Bootstrap credentials are generated by the installer and stored as
  file-backed Compose secrets, not in `.env`. The stack is always started with
  `docker-compose.secrets.yml`.
- The post-install check waits for `/readyz` (all four backends), confirms the
  HTTPS sign-in page, signs in as the first administrator, verifies the session
  and the forced password-change flag. If anything fails, the installer
  reverses its recorded changes in reverse order, including the Compose
  project, image, files, account, service state and package transactions; it
  refuses to touch an existing deployment.
- The installer supports hosts whose only outbound route is an HTTP(S) proxy.
  It asks for the URL (or reads `PATCHTRACK_INSTALL_PROXY`), checks that the
  proxy is reachable, runs `dnf` and the image build through it, configures a
  Docker daemon systemd drop-in for image pulls, and adds `HTTP_PROXY`,
  `HTTPS_PROXY` and `NO_PROXY` to the generated `.env` for the services. The
  proxy URL's credentials are redacted from all output, and rollback removes
  the drop-in and restarts Docker.
- The installer supports air-gapped hosts with `--airgap --bundle-dir PATH`
  (or `PATCHTRACK_INSTALL_AIRGAP` and `PATCHTRACK_INSTALL_BUNDLE_DIR`). It
  verifies the bundle's `SHA256SUMS`, checks the required image archives,
  skips every outbound probe, does not add a remote Docker repository, loads
  the application and PostgreSQL images when needed, skips the build when the
  application image is supplied, and starts Compose with pulls disabled. The
  mode and bundle path are recorded in `install.json`.
- File-backed Compose secrets are written `root:root` with mode `0640`.
  Compose bind-mounts a file secret with the host file's ownership, and the
  application image runs as UID 1001 / GID 0, so the previous
  `root:patchtrack` ownership made every container fail to read
  `/run/secrets/database_url`. The manual instructions in
  [security.md](security.md#secret-files) and `docker-compose.secrets.yml`
  say the same.
- Rollback removes `/var/lib/containerd` as well as `/var/lib/docker` when
  the installation created them. Docker's containerd image store kept the
  downloaded base image and build layers outside the directory the installer
  previously cleaned up, so a failed build left hundreds of megabytes behind.
- The installer rejects administrator email addresses with reserved suffixes
  (`.invalid`, `.test`, `.local`, `.localhost`, `.onion`, `.arpa`) in
  preflight. The identity service refuses them with `EmailStr`, so accepting
  them here made a completed install fail at the first-administrator step.
  When the API still rejects a value, the reported error now includes its
  validation message instead of only "administrator creation failed".
- `install.sh --check` runs the same preflight without changing the host.
- `uninstall.sh` reverses an installation from its manifest. It prechecks the
  manifest, paths, runtime, compose project, image, account and configuration
  leftovers; removes the containers, network, image, application tree and only
  the installer-created configuration; keeps an account that pre-dated the
  installation and any operator-created file. Data volumes are preserved unless
  `--purge-data` is given. Post-uninstallation checks verify each removal and
  report preserved volumes and files. It reads `installation_mode` from the
  manifest and, for an air-gap installation, reports and preserves the bundle
  while removing the application image it installed.
- `upgrade.sh` upgrades an existing deployment from the unpacked new
  release. It preflights the manifest, paths, target version, service account,
  runtime, Compose project, current readiness and free space; takes a mandatory
  backup of the application tree, configuration and a PostgreSQL dump; stages
  and swaps in the new tree; updates `PATCHTRACK_VERSION`; builds the new image;
  stops writes, runs migrations and starts the stack; then verifies `/readyz`,
  `/healthz`, the sign-in page and the migration table. On any failure it
  restores the previous tree, `.env`, manifest and database dump, starts the
  previous version and verifies it. The backup is retained under
  `/var/lib/patchtrack/upgrades`, and downgrades are refused because they need
  a restore rather than an upgrade.

### Run logs and graceful start and stop

- **Installation, upgrade and uninstallation now leave a log.** The three
  maintenance wrappers run their Python tool through
  `scripts/patchtrack-run-logged.sh`, which copies everything printed on the
  terminal — including `dnf`, the container runtime, `pg_dump` and `psql`
  output — to `/var/log/patchtrack/<tool>-<UTC>-<pid>.log`. Files are mode
  0600, the directory 0750, and `<tool>.log` links to the newest run. Each file
  records the command line, invoking user, host, start and end times and the
  tool's exit status. Logs are kept for 90 days. `PATCHTRACK_LOG_DIR` changes
  the directory; if it is not writable the wrapper falls back to the per-user
  state directory and says so, and it never blocks an installation over a
  logging failure. No environment file, password, token or key is logged. The
  uninstaller's log is written before removal and the directory is not in the
  installation manifest, so the record survives uninstallation.
- **Where every kind of log lives is now documented.** [logging.md](logging.md)
  covers the installer logs, per-service container or journal output, Compose
  log rotation (`20m` × 5), PostgreSQL logging in both deployments, the backup
  worker, retention, support collection and log troubleshooting.
- **Graceful stop and start are documented.** [start-stop.md](start-stop.md)
  gives the dependency order (gateway first, backends next, PostgreSQL last),
  verification after start, stop timeouts, what happens to scheduled
  collections, reports and backups across a stop, host reboot behaviour and
  recovery from an ungraceful stop.
- **One systemd service for the container deployment.** The installer now
  writes and enables `/etc/systemd/system/patchtrack.service`, which owns the
  whole Compose stack. An administrator starts and stops PatchTrack with
  `systemctl start|stop|restart patchtrack`, checks it with
  `systemctl status patchtrack`, and reads its output with
  `journalctl -u patchtrack` — no Compose commands are needed. The unit runs
  Compose in the foreground, so systemd's active state follows the running
  stack; `uninstall.sh` stops, disables and removes it. The reference unit is
  in `deploy/systemd/patchtrack.service`. See
  [start-stop.md](start-stop.md#systemd-service-recommended).
- **Stop grace periods match that behaviour.** Application services get
  `stop_grace_period: 30s` so uvicorn can finish in-flight requests and the
  scheduler's five-second shutdown; PostgreSQL gets `60s` for a fast shutdown.
  The backup worker traps `SIGTERM`, finishes the archive or dump already
  running, records it and exits at the top of its loop; a run still cut short
  is marked failed and its temporary directory removed on the next start.

### Secret files for bootstrap credentials

- `PATCHTRACK_DATABASE_URL`, `PATCHTRACK_JWT_SECRET`,
  `PATCHTRACK_SECRETS_KEY`, `PATCHTRACK_SERVICE_TOKEN` and the SMTP password
  fallback may now be supplied by a `*_FILE` sibling variable. The file value
  wins over the plain variable; a missing or unreadable file stops start-up
  rather than falling back, and an empty `_FILE` value means "not configured".
  Files readable by group/others are logged without their content. Existing
  `.env` deployments are unchanged.
- `docker-compose.secrets.yml` is an opt-in override that mounts the database
  URL, JWT secret, service token and PostgreSQL password as Compose secrets and
  masks the plain variables in the container environment. Native deployments
  can use `LoadCredential` / `LoadCredentialEncrypted` with the same
  variables. See [security.md](security.md#secret-files).

### HTTPS from first start

- **The gateway now serves HTTPS itself.** With `PATCHTRACK_TLS_ENABLED=true`
  (the value in `.env.example`, so new installations get it), the first start
  generates a self-signed certificate in `PATCHTRACK_TLS_DIR` (default
  `/var/lib/patchtrack/tls`), so a fresh installation is never exposed over
  plain HTTP. Browsers warn until the organisation's certificate is installed.
- **Administrators can install their own certificate in the UI.** **Settings →
  HTTPS certificate** accepts a PEM certificate (with chain) and unencrypted
  key. The pair is validated before replacing anything, written atomically
  (key mode 0600), loaded into the live listener without a restart, and
  audited as `settings.tls_updated` with public metadata only. `GET/PUT
  /api/tls`; only the `administrator` role may upload, and the session is
  re-confirmed with identity.
- A missing or mismatched half of the pair is refused rather than regenerated,
  and a passphrase-protected key is refused. TLS 1.2 is the floor; HSTS is now
  emitted by the application when a request arrives over HTTPS.
- The gateway and systemd entrypoints use the new
  `python -m patchtrack_common.serve` launcher, which is what applies a
  replaced certificate to the running listener. A gateway started with the
  plain uvicorn CLI still stores the files but requires a restart. An upgraded
  deployment that keeps an external proxy must set
  `PATCHTRACK_TLS_ENABLED=false` in its existing `.env`; unset means the
  previous plain-HTTP behaviour, so upgrades are not switched silently.
- Container and compose changes: the image creates `/var/lib/patchtrack/tls`,
  compose mounts the `tls` volume, and the health check uses HTTPS for the
  gateway. No database migration is required. `starlette` is now an explicit
  image dependency because the gateway imports it directly.

### Email delivery

- **Scheduled reports can now be emailed through an SMTP relay configured in
  the UI.** **Settings → Email delivery** stores host, port, STARTTLS,
  username, password and sender in `shared.app_settings` under `smtp_relay`;
  a saved change applies to the next delivery without a restart. The
  `PATCHTRACK_SMTP_*` environment variables remain the fallback until a relay
  is saved, and the first save carries over an unchanged environment username
  and password.
- The SMTP password is write-only and encrypted at rest with Fernet. The key is
  derived from the new optional `PATCHTRACK_SECRETS_KEY`, falling back to
  `PATCHTRACK_JWT_SECRET`; it is never stored beside the ciphertext. Rotating
  either key makes the saved password unreadable, and delivery reports that
  instead of falling back to unauthenticated mail.
- New endpoints `GET/PUT /settings/smtp` and `POST /settings/smtp/test`
  (`settings:manage`). The test route sends a short message without saving
  anything, and audit events record the host and whether the password changed —
  never the password itself.
- No migration is required: `shared.app_settings` already exists.

### Scheduling

- **Scheduled work now runs inside the services.** Inventory collection,
  the daily compliance snapshot, report schedules and both retention purges are
  executed by an in-app scheduler loop in the owning service. The
  `patchtrack-tick.timer` and `patchtrack-tick.service` units and
  `scripts/patchtrack-tick.sh` are removed; a deployment must remove any
  installed copies (`systemctl disable --now patchtrack-tick.timer`) after
  upgrading, or it will run the old external runner alongside the new loop.
- Due state is stored in `shared.scheduled_jobs` (migration
  `017_scheduled_jobs.sql`), so restarting a service does not replay jobs that
  just ran. A failed job is retried after
  `PATCHTRACK_SCHEDULER_RETRY_SECONDS` (default 300) rather than waiting for
  its full interval.
- A PostgreSQL advisory lock is held for the duration of each job, so two
  replicas cannot execute it at the same time.
- Every job's interval and enabled flag can now be changed at **Reporting →
  Schedules → System jobs** (administrators). The stored value takes effect on
  the next poll without a restart and is recorded as `scheduler.updated`.
  Migration `019_scheduler_ui.sql` adds `enabled` and `updated_by`.
- Cadence is configured with `PATCHTRACK_*_INTERVAL` environment variables
  (see [configuration.md](configuration.md#5-scheduler)). `/etc/patchtrack/tick.env`
  is no longer read. `scripts/patchtrack-job.sh` remains as a manual tool for
  running one job immediately.

### Performance

- The scheduler reads due state for all of a service's jobs in one query per
  poll instead of opening a connection per job.
- Report-file retention is a daily `reporting.retention` job rather than part
  of the 60-second schedule tick, so the report table is no longer scanned
  every minute. The sweep marks all expired files in one statement instead of
  one connection per file.
- Migration `018_performance_indexes.sql` indexes the due-schedule lookup,
  report-expiry sweep, report and sync-run orderings, and snapshot lookup by
  period.

### Session and sign-in

- **Signing out now revokes the access token.** Previously the gateway only
  deleted the browser cookie, so a copied token kept working until it expired.
  Every token carries `identity.users.token_version`; signing out, changing or
  resetting a password, changing a role and deactivating an account increment
  it, and all services refuse a token that carries an old value. Migration
  `016_user_token_version.sql` adds the column. Existing sessions are invalid
  after the upgrade and users sign in once more.
- Administrator password resets and role/deactivation changes also revoke the
  account's refresh tokens, not only its access token.
- Failed sign-ins no longer reveal whether an account exists. Unknown,
  inactive, locked and single-sign-on accounts receive the same **401** body,
  and a dummy password hash is verified for accounts that cannot sign in so
  response timing matches too.
- Failed sign-ins are throttled to 10 per address/account pair and 50 per
  address in 15 minutes, answering **429** with `Retry-After`. Spraying one
  password across many accounts no longer bypasses the per-account lockout.

### Report rendering and export

- Group names, hostnames and branding text are XML-escaped before ReportLab
  parses them, so markup in imported inventory or Settings cannot corrupt or
  inject into a generated PDF.
- CSV exports neutralise cells beginning with `=`, `+`, `-`, `@`, tab or
  carriage return by prefixing an apostrophe, so an imported value cannot
  execute as a spreadsheet formula when an analyst opens the file.

### Request handling

- Request bodies are capped at 64 MiB (`PATCHTRACK_MAX_REQUEST_BYTES`), counted
  as they stream rather than trusted from `Content-Length`. A parser
  `RecursionError` from a deeply nested payload returns **422**.
- `/api/*` paths containing dot segments (including encoded and
  double-encoded forms) are rejected with **400**, closing a route-normalisation
  gap where `auth/../users` could reach a closed identity endpoint.

### Reporting periods

- A quarterly report now covers the **previous calendar quarter**. The old
  calculation produced a two-month window and raised `ValueError` in January.
- The reporting period is a local calendar date. A schedule's time zone
  decides *when* the report runs, never *which* period it selects, so a
  midnight run in Asia/Kuala_Lumpur can no longer look up the previous day and
  miss its snapshot.
- A duplicate claim is still treated as "already running", but a connection,
  permission or timeout failure is now raised instead of silently skipping a
  scheduled report.

### Data integrity

- Satellite and SCCM no longer substitute `datetime.now()` for a missing or
  malformed assessment timestamp. The timestamp is stored as `NULL` ("unknown")
  and the compliance engine evaluates it as unknown, not fresh. Migration
  `013_optional_assessed_at` makes the column nullable; any existing fabricated
  timestamps cannot be distinguished and should be treated as suspect during
  verification.
- An assessment with no timestamp is always re-evaluated rather than deduplicated
  against the previous row.

### Reports

- While a report is queued or generating, **Report history** refreshes its own
  table every few seconds and stops once the report finishes, so the status
  changes from *generating* to *completed* without a browser reload or
  navigating away and back. The operator's search, sort and selection are
  preserved because only the table is repainted.
- Administrators can select archived reports in **Reports → Report history**
  and delete them, individually or with a select-all over the rows currently
  shown. The PDF and metadata are removed together, delivery history cascades,
  and every deletion is audited. A report still queued or generating is
  refused. `reports:delete` is administrator-only; Report Manager keeps
  generation and scheduling but cannot destroy the archive.

### Security

- Chart legends and tooltips render inventory and organisation values as text
  nodes. A business-service name containing HTML can no longer execute script
  in the dashboard.
- PostgreSQL default is now 17 (13 is end-of-life), Grafana default is 13.0.2
  (10.2 is end-of-life), and the UBI Python base image is pinned to a build tag
  instead of `:latest`.
- `scripts/build-release.sh` builds a release archive from a committed tree and
  rejects `.env`, private keys, database data, runtime state and logs. Never
  ship a hand-made ZIP of the working directory again: archives already
  distributed may contain credentials and must be rotated (database password,
  `PATCHTRACK_JWT_SECRET`, `PATCHTRACK_SERVICE_TOKEN`, Grafana admin/DB
  credentials, and any TLS key that was inside the archive).

### Operations

- Every service exposes Prometheus metrics at `/metrics`, with alert rules and
  an optional `monitoring` compose profile (`deploy/monitoring/`).
- **Settings → Platform** reports the release the running image was built
  from, served by `/api/version` from `PATCHTRACK_VERSION`. It previously
  printed a hardcoded "PatchTrack 1.0.0" regardless of the installed release.
  The FastAPI metadata of all five services uses the same value, so the API
  schema at `/docs` no longer reports a separate version.

### System timezone

- **Settings → Platform** now chooses one IANA timezone for the whole
  installation. It sets the local day a daily snapshot covers, the calendar
  boundaries of monthly and quarterly periods, the default zone for new
  schedules, and the timestamps shown in the console and generated PDFs.
- Instants stay stored in UTC; the setting changes interpretation, not
  storage. Existing snapshots and reports are not rewritten.
- The obsolete `PATCHTRACK_APP_TIMEZONE` environment variable has been
  removed; the database setting is authoritative for every service.

### Verification and justification

- A non-compliant, stale or unknown server can now carry a recorded
  verification from Operations or an Administrator: reason, statement,
  remediation plan and target date, plus up to five evidence files (PDF,
  image, text, CSV or Office, 5 MB each).
- Records are versioned. Posting a new verification supersedes the previous
  one and withdrawal retains the history, so the claim that applied when a
  report was produced can still be recovered. Evidence downloads stay behind
  authentication and the `inventory:detail` permission, and every action is
  audited.
- A justification explains a failing state; it does not change the state, the
  dashboard figures or the report numbers.
- Generated reports now contain a **Verified exceptions and remediation**
  section. It lists every failing server in two tables: those with a current
  justification (statement, remediation plan, target, recorder and evidence
  inside the table) and those without one (state, compliance reason and patch
  count). The section is omitted when no server is failing.

### Reports

- Generated PDFs include an **Abbreviations and definitions** page immediately
  after the contents, and the contents lists it. The abbreviation table is
  static; report-specific terms are still defined where they first appear.

### Dashboard

- TV mode now hides the header as well as the navigation, leaving only the
  dashboard on a wall display. Hovering the top edge of the window (or moving
  keyboard focus into it) reveals the header again.

`install.sh` now defaults to version 3.0.3, as does `docker-compose.yml` and
`.env.example`. An installation upgraded from 3.0.0–3.0.2 applies the new
migrations listed above, including `020_data_backups.sql`.

## Withdrawn releases

The notes below are kept for historical reference only. These releases are
withdrawn and must not be installed; 3.0.3 supersedes all of them.

## 3.0.1 — 2026-10-29 (withdrawn)

Post-release hardening for the guided installer's air-gap support.

- Bundle verification now requires the application and PostgreSQL archives to
  be listed in `SHA256SUMS`. An empty or partial checksum file can no longer
  vouch for nothing, and a removed optional artifact (pinned base, Grafana,
  source archive or wheels) no longer invalidates an otherwise complete
  bundle.
- A bundle installation always loads the application and PostgreSQL images
  from the verified archives. A stale local image carrying the same tag can no
  longer replace the verified image.
- The installer and uninstaller refuse a bundle directory that overlaps the
  application or configuration directory. Uninstalling the application can no
  longer delete the only copy of the bundle on an air-gapped host.
- Declining air-gap mode interactively now clears any bundle directory carried
  over from options or environment variables.
- Removed the unreachable air-gap local-build fallback and redundant runtime
  probes.

`install.sh` now defaults to version 3.0.1, as does `docker-compose.yml`.

## 3.0.0 — 2026-10-26 (withdrawn)

First release.

### Capabilities

- **Inventory.** ManagedEngine AssetExplorer connector with a configurable
  field map, immutable `assetexplorer_id`, alias history for renames, and
  reconciliation that refuses to guess when a match is ambiguous.
- **Patch collection.** Red Hat Satellite (host errata), Microsoft
  Configuration Manager (missing updates), and Solaris via an approved
  read-only file drop. No SSH collection anywhere.
- **Local placement overrides.** Operations and administrators can correct a
  server's environment or business service when AssetExplorer is late or wrong.
  The correction is stored beside the source value (`inventory.asset_overrides`),
  the sync keeps running and keeps updating its own columns, and every reader —
  lists, the compliance engine, reports and Grafana — uses the effective value
  through `inventory.asset_effective`. A reason is mandatory, the change is
  audited, the row is marked `LOCAL` with the source value in its tooltip, and
  clearing it returns the AssetExplorer value without a re-sync.
- **Curated placement lists.** Administrators maintain the environment and
  business-service values an operator can choose in **Settings**
  (`inventory.placement_options`): add, rename and delete, with duplicate
  values rejected case-insensitively and the current usage count shown before
  a change. The editor offers the list instead of free text, so a correction
  cannot introduce a second spelling of an existing value. A **rename
  propagates**: the old spelling is recorded in
  `inventory.placement_aliases` and resolved on read by
  `inventory.asset_effective`, so the inventory, filters, dashboard panels,
  compliance engine, reports and Grafana all show the new name while the source
  value is preserved as `*_source` and the next sync cannot restore it. A value
  still in use cannot be deleted — rename it. The AssetExplorer sync never
  writes either table.
- **Integration self-test.** Each integration card and the configuration editor
  can test the source without collecting: endpoint reachability, TLS, credential
  and the first page's shape are checked and reported with a reason and
  duration. A draft can be tested before saving. The probe writes no asset,
  assessment or sync run, so a failed test cannot disturb compliance or the
  integration's health; it is audited as `integration.tested`. For Solaris the
  test verifies the inbox exists, is readable and every waiting document parses.
- **Compliance engine.** Five states (Compliant, Non-compliant, Unknown,
  Stale, Excluded) with a documented numerator and denominator. Unknown and
  stale are counted against compliance. Server percentage and patch counts are
  never blended. Policy is versioned, and every snapshot records the version in
  force.
- **Immutable history.** Daily snapshots with a per-day unique constraint;
  monthly, quarterly and on-demand snapshots; a trend derived from snapshots.
- **Reporting.** Monthly management, quarterly compliance and inventory register
  PDFs, with a generated table of contents, executive summary, breakdowns,
  remediation overview, trend, data-quality statement and methodology.
  Every breakdown, the top-server table and the trend are followed by a
  management statement derived from the same figures, and data quality and
  methodology sit together under **System data integrity**. Validated before publication,
  archived with a SHA-256. Monthly and quarterly schedules with idempotent
  execution. Email delivery tracked separately; a failed send never invalidates
  a report. Reports open with a branded cover — the organisation logo and name,
  title, period and classification — and close with an **Approval and
  sign-off** page carrying separate **Prepared by** and **Concurred by**
  blocks. The organisation name, logo (PNG/JPEG, up to 1 MB, stored in
  `shared.app_settings`) and both signatories are configured in **Settings →
  Report branding**; the logo is verified as an image before it can be
  embedded, and a name-only save preserves it. Report file retention is set at
  **Settings → Retention → Report file retention** and applied immediately — saving
  recalculates the expiry of existing reports and purges already-expired files
  without a restart, while the metadata and SHA-256 remain as a tombstone.
- **Dashboard.** A vanilla-ES-module SPA served by the gateway, plus a
  provisioned Grafana dashboard reading the same tables through a read-only
  role. The application works with Grafana stopped. The executive view offers a
  **Period** control that switches the tiles and breakdowns between the live
  estate and any past month, quarter or year with a recorded snapshot. A
  historical view is built from the latest immutable daily snapshot captured
  inside that period, names the snapshot and the number of daily snapshots it
  rests on, never re-evaluates today's estate under a past label, and refuses a
  dimension filter (a snapshot stores group totals, not server rows). Empty
  periods are not offered. The same view offers a monthly (12 points),
  quarterly (8) or yearly (5) trend basis derived from the
  immutable daily snapshots — each point is the average of the snapshots in
  that calendar period, with the sample count shown — an optional
  auto-refresh (30 s, 1 min, 5 min; pauses while the tab is hidden or a dialog
  is open), and a TV/wall mode that hides the navigation for NOC/SOC displays
  (button, `K`, `Esc`, and the `#/dashboard?tv=1` deep link).
- **Filterable, sortable registers.** Every list — non-compliant servers,
  remediation, the snapshot ledger, server inventory, reconciliation, report
  history, schedules, integrations, compliance policy, users and the audit
  trail — carries a search box, per-field filters and a sort field with a
  direction toggle. Search spans **every column of the row**, flattened,
  rather than a nominated field: one term can match a hostname, an operating
  system, an environment, a business service, a status, an owner, a location or
  a note. Registers held in the page narrow and re-order locally and report
  "showing X of Y rows"; the two paged registers (server list, inventory) pass
  the term and a whitelisted sort key to the API, whose SQL matches the same
  set of columns, so the whole result set is filtered and ordered, not just the
  25 rows on screen.
- **Audit retention.** The retention window is set in **Settings → Retention → Audit trail
  retention** (30–36,500 days, default 2,555) and stored in
  `shared.app_settings`, so a change needs no restart. A daily job deletes
  events older than the cutoff through `shared.purge_audit_events()`; the
  function enforces the range itself and takes no cutoff argument. Everything
  else about the trail remains append-only, and both the setting change and
  each purge are audited.
- **Access control.** Four roles enforced by the backend on every route;
  Argon2id passwords; account lockout; HttpOnly session cookie; CSRF
  double-submit; strict CSP; append-only audit trail with configurable
  retention.

### Deployment

- Docker/Podman Compose on RHEL 9.8 and Rocky 9.8 with SELinux enforcing.
- Native systemd units in `deploy/systemd/` for hosts where containers are
  prohibited: a oneshot migration unit that every service requires, and a
  templated per-service unit with no built-in port so five instances cannot
  collide. The hourly timer is documented in the runbook rather than shipped.
  Validated with `systemd-analyze verify` and pinned by unit tests; never
  started here.
- Single UBI9 python-312 image for all five services, running as UID 1001,
  read-only root filesystem, all capabilities dropped.
- Offline installation from a verified image and wheel bundle.
- No credential, key or default password ships with the product. The first
  administrator is created through a one-time form.

### Database migrations

| Version | Change |
|---------|--------|
| `000_extensions` | `citext`, `pgcrypto` |
| `001_bootstrap_shared` | Schemas, migrations ledger, audit table + immutability trigger, settings |
| `002_identity` | Users, refresh tokens, login attempts |
| `003_inventory` | Integrations, sync runs, assets, aliases, source links, conflicts |
| `004_compliance` | Policies, versions, assessments, findings, states, snapshots, groups, Solaris uploads |
| `005_reporting` | Reports, schedules, delivery attempts, job executions |
| `006_integration_catalogue` | Four integrations seeded disabled, no endpoint, no credential |
| `007_snapshot_dimensions` | Aligned the snapshot group dimension constraint with what the evaluator emits |
| `008_asset_overrides` | Local environment / business-service overrides and the `inventory.asset_effective` view |
| `009_placement_options` | Environment / business-service picker values, seeded from the values already present in the inventory |
| `010_placement_aliases` | Previous names of a placement value, resolved on read by `inventory.asset_effective`, so a Settings rename reaches every reader and survives the next sync |
| `011_placement_backfill` | Adds any in-use value an earlier rename left out of the list; invents nothing |
| `012_audit_retention` | Configurable audit retention: the purge function, a retention-only exception in the immutability trigger, and an enforced 30–36,500 day range |

Fresh installation: all thirteen apply in order.

### Fixes found and corrected during development

These were real defects caught by the test suite before release; they are
recorded because each one changed a published figure or a stored record.

- **Freshness rounding slack.** Assessment age was rounded to two decimals
  before being compared with the threshold, so an assessment up to 30 seconds
  over the limit still counted as Compliant. Now compared on the exact
  duration.
- **Phantom IP-change conflicts.** `inet::text` appends `/32`, so every
  unchanged re-sync appeared as an IP change and raised a spurious
  `identifier_changed` conflict. Now compared with `host(ip_address)`.
- **Month-end scheduler drift.** A schedule on the 26th advanced to the 28th
  after its run time passed, and a 31st schedule could not run in February.
  Now clamped to the last day of the target month.
- **Grafana `$__conditionalAll`.** The macro produced invalid SQL for these
  queries. Replaced with an explicit `__all__` sentinel and a plain
  `('$var' = '__all__' OR col = '$var')` predicate.
- **Snapshot dimension constraint.** The original check rejected the dimensions
  the evaluator actually emits, so any snapshot capture failed. Corrected in
  migration 007.
- **Gateway header rendering.** The freshness indicator rendered as
  `[object HTMLSpanElement]` because a DOM node was assigned to `textContent`.
- **A Settings rename did not reach the inventory.** Renaming a placement value
  changed the picker while every server kept the old spelling, and a value
  still in use could be deleted, so the inventory, panels, engine, reports and
  Grafana could disagree with Settings. Renames now propagate through
  `inventory.placement_aliases` resolved at read time (migration 010), deletion
  of an in-use value is refused (409), and migration 011 backfills any value an
  earlier rename left out of the list.
- **Forced password rotation was recorded but never enforced.**
  `must_change_password` was set when an administrator created an account or
  reset a password, but nothing read it, and there was no self-service way for
  a user to change their own password — so the flag could only ever be cleared
  by another administrator reset. The claim is now carried in the access token,
  the gateway refuses every proxied route (403) while it is set, the identity
  service exposes `POST /auth/change-password` (current password required,
  other refresh tokens revoked), and the SPA prompts for the new password at
  first sign-in.
- **A crafted `X-Forwarded-For` broke sign-in.** The application read the raw
  header itself, so any client could put arbitrary text there; the value went
  into an `inet` column and PostgreSQL rejected the whole request — a single
  header was enough to make `/auth/login` return 500. No service parses the
  header now: the address comes from `request.client`, which uvicorn rewrites
  only for peers in `PATCHTRACK_FORWARDED_IPS`, and only a parseable address
  is recorded (NULL otherwise). The backends trust the compose network in
  `PATCHTRACK_INTERNAL_FORWARDED_IPS`, so audit rows still show the operator.
- **Sign out did nothing.** The SPA posted to `/api/session/logout` with a bare
  `fetch`, which carries no `x-patchtrack-csrf` header, so the gateway's CSRF
  middleware answered 403 and the session cookie survived — while the browser
  navigated to the login page as if the sign-out had worked. Now routed through
  the API helper, which supplies the token.
- **The image would not build on its own base image.** Red Hat's UBI python
  image sets `USER 1001`, so every `RUN` before the Dockerfile's final
  `USER 1001` executed unprivileged; the `chmod`/`chown` step failed with
  "Operation not permitted". The build now elevates for that step only.
- **The compose default database image did not exist.**
  `registry.access.redhat.com/ubi9/postgresql-13:latest` returns `NAME_UNKNOWN`
  on an anonymous pull — Red Hat publishes the database images at
  `registry.redhat.io`, behind a subscription and a terms acceptance. The
  default is now `docker.io/library/postgres:13`, which pulls without an
  account; the Red Hat image remains usable through `POSTGRES_IMAGE` and
  `POSTGRES_DATA_DIR`, and the compose file sets both environment-variable
  spellings so either image starts.
- **The one-shot `migrate` service could never run.** Compose overrides `CMD`,
  not `ENTRYPOINT`, and `entrypoint.sh` ignored its arguments — so it demanded
  `PATCHTRACK_SERVICE`, exited 2, and every service that waits on `migrate`
  never started. The entrypoint now executes a supplied command.
- **`PATCHTRACK_LOG_LEVEL=INFO` crash-looped every container.** The documented
  value is capitalised, uvicorn accepts only lowercase level names, and the
  setting was passed straight to `--log-level`. The template now ships
  `info`, and the container entrypoint lowercases whatever it is given.
- **`email-validator` was missing from the image.** The identity service
  models email addresses with pydantic's `EmailStr`, which imports
  `email_validator` at runtime; the package was in the development virtualenv
  but not in `deploy/container/requirements.txt`, so the identity container
  exited on import. Added, and a test now resolves every import in `services/`
  to a declaration in that file.
- **The container applied no migrations at all.** The runner looked for
  `deploy/postgres/migrations` at a fixed depth above its own file — correct
  for `services/common/patchtrack_common` in the checkout, wrong in the image,
  where the package is one level shallower. It found zero files, `migrate`
  exited 0 and printed "nothing (up to date)", and every service then failed on
  its first query with `relation "identity.users" does not exist`. Discovery
  now walks up until it finds the directory, and an absent directory raises
  instead of masquerading as an up-to-date schema.
- **The job runner only knew Docker.** `patchtrack-job.sh` selected the
  container transport with `docker compose`, so on the RHEL/Rocky hosts this
  release targets — where Podman is the shipped runtime — it fell back to the
  native transport and could not reach a port the container deployment does
  not publish. It now detects `docker compose`, `podman-compose`, or `podman
  exec` on the labelled container, pinnable with
  `PATCHTRACK_CONTAINER_CLI=docker|podman`.
- **The gateway proxied to itself.** The four backend URLs default to
  `http://127.0.0.1:800x`, which inside the gateway container is its own
  loopback, so every proxied request failed to connect. Compose now sets them
  to the service names on the project network.
- **The server-list search box did nothing.** The console sent the term as
  `q`; `/compliance/servers` reads `search`. The request succeeded and ignored
  the filter, which is worse than an error: an operator searching for one host
  saw the full list and could believe the host was absent. The parameter was
  corrected and a browser check now asserts that searching narrows the rows and
  that clearing it restores them.
- **Searching a state name also returned the opposite state.** Compliance state
  was matched with `ILIKE '%term%'`, so `Compliant` matched `Non-compliant` as a
  substring and the inventory search for one status showed both. The five
  states are now matched as whole terms (`compliant`, `non_compliant`, …), and
  Server inventory gained an explicit **Status** filter that selects one state
  exactly through the existing `compliance_state` parameter.
- **The search box lost focus and caret on every pause.** Both paged registers
  re-render after a debounced search, which replaced the input mid-word: the
  text cursor disappeared and the operator had to click back in. The box now
  owns the latest text and caret, restores both on the render that replaces it,
  and a response from a superseded request is discarded rather than painted
  over newer typing. The debounce was also lengthened to 500 ms.
- **The business-service panel dropped every group after the seventh.** The
  row chart sliced the response to seven rows without any indication, so an
  eighth service — including a newly configured or locally corrected one —
  was absent from the dashboard. Every group is now drawn, and a long list
  scrolls inside the panel.
- **The operating-system panel grouped by version.** It showed `9.4`, `2022`
  and `11.4` instead of the platform, so RHEL, Windows and Solaris could not
  be compared. `/summary` now groups by `os_family`, and the panel labels the
  families RHEL, Microsoft Windows, Solaris and Other. The environment panel
  was checked at the same time and does move a server between groups when its
  environment override changes.

### Verification performed

- 226 unit tests and 43 database integration tests pass (269 with PostgreSQL).
- Browser smoke test: all 14 routes render without console errors; the
  dashboard renders its tiles and charts, the basis control switches between
  monthly, quarterly and yearly and swaps the trend panel, the auto-refresh
  control offers its four settings, and TV mode hides and restores the
  navigation via the button, `K`, `Esc` and the `?tv=1` deep link. All eleven
  registers were checked for a search box and a Sort by control; the audit
  search was exercised (49 → 35 rows), clearing it restored all rows, and the
  order control reversed the sort. Multi-column search was exercised with terms
  that occur only in a non-key column: "Core Banking" matched the business
  service on the server list, and "sccm" matched the source column in
  remediation (100 → 31 rows). On the server inventory the Status filter was
  asserted to select exactly one state, searching "Compliant" was asserted to
  return no Non-compliant row, and a search typed into the box was confirmed to
  keep focus, text and caret across the debounced re-render. A placement
  override was set through the dialog and observed to mark the row `LOCAL`,
  then cleared back to the AssetExplorer value; the integration suite also
  asserts that a subsequent `upsert_asset` updates the source columns while
  the override stands. In Settings an environment value was added, renamed and
  deleted through the browser, the placement dialog was confirmed to offer a
  select rather than free text, and **Delete** was confirmed disabled for a
  value still in use. The integration suite asserts that a rename propagates to
  every server holding the old spelling (source value preserved), survives the
  next sync, moves an override saved under the old name, and that deletion of
  an in-use value is refused; it also asserts that `/summary` returns the new
  names, which is what those servers are drawn under.
- The dashboard breakdowns were queried directly: `/api/compliance/summary`
  returns all nine business services on the sample estate (including the
  locally corrected `Others` group that previously fell off the panel), the
  OS panel returns the `rhel` / `windows` / `solaris` families rather than
  versions, and a temporary environment override was observed to move one
  server from `Staging` to the new group and back. Renaming `Payments` in
  Settings was observed through the gateway to relabel its six servers as
  `Payments Ops` in `/api/compliance/summary` while `business_group_source`
  still read `Payments`, then renamed back.
- Server-side sorting was queried directly: `sort=hostname&direction=asc`
  returns hostnames ascending, `sort=total_patches&direction=desc` returns the
  largest outstanding counts first, an unknown sort key is a 422, and a bad
  direction is rejected by the parameter schema.
- Auto-refresh exercised in a real browser at 30 seconds: two timed reloads
  were observed in 65 seconds, and none after navigating away from the
  dashboard — the timer is stopped on every route change. The trend endpoint
  was also queried directly for each basis, returning 7 monthly, 3 quarterly
  and 1 yearly points on the sample data with their snapshot counts.
- Gateway published on the host address (not loopback) and browsed over plain
  HTTP as a development instance: sign-in sets usable cookies under the
  explicit `PATCHTRACK_SESSION_COOKIE_SECURE=never` override, the smoke test
  passes on all 14 routes, and the default policy still marks cookies `Secure`
  for any non-loopback host — an unencrypted production deployment therefore
  fails closed rather than leaking the session. An IPv6 loopback literal was
  also recognised correctly.
- Dashboard: every panel query prepared against PostgreSQL in both the "All"
  and a filtered form (30 variants), executed through Grafana's own
  `/api/ds/query` (15 panels OK), and rendered for visual inspection.
- API, Grafana and PDF agreement checked on the same populated database.
- The five services verified healthy with Grafana stopped.
- `patchtrack_grafana` created with a generated password: `SELECT` succeeds on
  the dashboard tables, while `INSERT` and `DELETE` are refused and the
  `identity` schema is not readable.
- Both job runners exercised against a stub service: `patchtrack-tick.sh`
  records the `scheduler` principal on all six steps, stamps only on success
  and exits non-zero when one step fails; `patchtrack-job.sh` in native mode
  sends the same headers and propagates a failure as exit 1. The container
  transport was then exercised against the running Podman stack (the runtime
  is detected for each call: `docker compose` when available, otherwise
  `podman-compose` or `podman exec` on the labelled container), and
  `patchtrack-job.sh daily` returned a real daily snapshot from the
  compliance container.
- Forced rotation exercised through the real gateway against a real identity
  service and database: 403 on every proxied route, the dialog's validation
  and inline error path in Chromium, and both success redirects.
- The full compose stack brought up under Podman 5.8.2 with
  `podman-compose` 1.6.0 on SELinux-enforcing Rocky Linux 9: PostgreSQL 13
  healthy, `migrate` applied all eight migrations, all five services healthy,
  and through the public gateway port: `/healthz` 200, bad credentials 401,
  one-time bootstrap 200, a proxied route 403 while a password change is owed,
  the change 200, and the same route 200 afterwards with real backend data.
  `pg_stat_ssl` showed TLSv1.3 on every service connection. The browser smoke
  test then signed in through the same gateway and visited all 14 routes with
  no console error; on the empty estate the dashboard shows its documented
  empty states rather than a fabricated 0%. This run is what
  found the image, entrypoint, log-level, dependency, migration-discovery and
  gateway-URL defects listed above.

### Not verified in this environment, and why

| Item | Reason |
|------|--------|
| Live AssetExplorer, Satellite, SCCM endpoints | No access to the source systems; connectors are configuration-driven for this reason |
| Docker Engine / Docker Compose specifically | Docker is not installed on the build host. The same compose topology was run under Podman (see above); Docker is expected to behave the same, but that engine was not exercised |
| SELinux enforcing with **Docker's** label handling | Verified with Podman on an enforcing host; Docker's daemon-side `:Z` relabelling was not exercised |
| SMTP delivery | No relay available; the code path is reviewed, not exercised |
| PDF visual layout | Validity and digest are asserted; appearance needs a human eye |
| Performance at production scale | No production-sized data set |

### Known limitations

- No MFA and no OIDC/enterprise sign-in (the schema accommodates the latter;
  the login path refuses such accounts with an explanatory message).
- Role model is global: a Viewer sees the whole estate.
- Scheduled work runs in-app; cron and external timers are deliberately not
  supported. (An earlier release used a systemd timer; see the Unreleased
  section for the upgrade step.)
- Business-level Prometheus gauges (collection age, stuck reports) are not
  exported yet; only HTTP, uptime and scrape health are. See
  `deploy/monitoring/README.md`.
- The four systemd units in `deploy/systemd/` are written but have never been
  started: this host has no `patchtrack` account, no `/etc/patchtrack` and no
  system postgresql-13 service. They are validated with
  `systemd-analyze verify` only. See
  [operations-runbook.md](operations-runbook.md#5-running-natively-under-systemd).
- The Grafana read-only role was created and exercised on the build host —
  `SELECT` succeeds on the dashboard tables while `INSERT`, `DELETE` and any
  access to `identity` are refused — but the target still needs
  `deploy/postgres/roles/010_grafana_readonly.sql` run against its own
  database, because the password is generated per deployment and is not
  shipped.

### Upgrade notes

This is the first release; there is no upgrade path from a previous version.
For a fresh install see [install.md](install.md).
