# Offline deployment

PatchTrack has two offline installation targets:

| Target | Can reach | RPM source | Python wheels |
|---|---|---|---|
| **Satellite-only** | Red Hat Satellite (and nothing else) | Satellite repositories via `dnf` | A local wheelhouse; Satellite does **not** carry the application's Python dependencies |
| **Air-gapped** | Nothing | A local RPM directory from the bundle | The same local wheelhouse |

There is no container runtime, image, registry or PyPI dependency at
installation time. The application itself still needs no inbound network access
after installation; outbound access to AssetExplorer, Satellite, SCCM, Solaris
or an SMTP relay is optional and configured separately.

For a Satellite content view or an air-gapped local RPM repository, the
[PatchTrack RPM](rpm-package.md) is the simplest path: it carries the
application, systemd units and wheels itself. The tarball/wheelhouse procedure
below remains available for hosts that cannot use an RPM repository.

## Why a wheelhouse is required

Satellite supplies RPMs from RHEL content. The application's Python
dependencies — FastAPI, Uvicorn, SQLAlchemy, psycopg, ReportLab, Paramiko,
cryptography, Argon2 and their transitive dependencies — are installed from
wheels, not from Satellite. Build the wheelhouse once on a host that can reach
PyPI (or an internal PyPI mirror), for the target architecture and CPython
3.12. Copy it to every Satellite-only or air-gapped host.

If no host in the organisation can reach PyPI, use an internal PyPI mirror or
produce the wheelhouse on an internet-connected build machine and transfer it
through the approved media. The bundle builder records exact hashes, so the
target verifies every wheel before installing it. For an internal mirror,
export `PIP_INDEX_URL` and, if its certificate is private,
`PIP_TRUSTED_HOST` before running the builder.

## Build the bundle once

On a connected build host (RHEL/Rocky 9 or compatible, same architecture as
the targets):

```bash
sudo dnf install -y dnf-plugins-core python3.12 python3.12-pip
scripts/build-offline-bundle.sh 3.1.0 /srv/patchtrack-offline-3.1.0
```

The builder requires a **clean git tree** and runs
`scripts/build-release.sh`, so the archive is the committed release, not a
working copy with stray files. (For a local dry run, `ALLOW_DIRTY=1` exists,
but it still archives `HEAD`.)

The output is:

```
/srv/patchtrack-offline-3.1.0/
├── patchtrack-3.1.0.tar.gz
├── patchtrack-3.1.0.tar.gz.sha256
├── wheels/              every pinned wheel, downloaded with --require-hashes
├── rpms/                python3.12, python3.12-pip, postgresql-server,
│                        postgresql, postgresql-contrib, tzdata,
│                        ca-certificates and their dependencies
├── SHA256SUMS
└── INSTALL.txt
```

Verify before transferring:

```bash
cd /srv/patchtrack-offline-3.1.0
sha256sum -c SHA256SUMS
```

The bundle is architecture-specific (`x86_64` or `aarch64`) and built for
CPython 3.12. Build one bundle **on a host of the target architecture**, with
that architecture's Satellite content; both the wheels and the downloaded RPMs
are architecture-specific, so downloading wheels for another platform would
produce an unusable mixed bundle.

**Place the bundle on persistent storage on the target** (for example
`/srv/patchtrack-offline-3.1.0`), not only on removable media. `install.sh`
records the wheelhouse path in `install.json`, and `upgrade.sh` reuses it to
rebuild the virtualenv; removing the media would make a later offline upgrade
fail its preflight.

## A. Satellite-only host

The host is registered to Satellite and `dnf` can install RHEL packages. Copy
the bundle to the host, then:

```bash
tar -xzf patchtrack-3.1.0.tar.gz
cd patchtrack-3.1.0

sudo ./install.sh --check \
  --offline --wheelhouse /srv/patchtrack-offline-3.1.0/wheels

sudo ./install.sh \
  --offline --wheelhouse /srv/patchtrack-offline-3.1.0/wheels
```

`--offline` skips the PyPI and general internet probes. RPM installation still
uses Satellite through `dnf`, so the host must have the AppStream/BaseOS
repositories (or the Satellite content view) enabled. Preflight checks that
`dnf` can list `python3.12`, `postgresql-server`, `postgresql`,
`postgresql-contrib`, `tzdata` and `ca-certificates`; if it cannot, the install
warns before changing anything.

No `--rpm-dir` is needed on this host.

## B. Fully air-gapped host

Copy the entire bundle through approved media, verify it, then place it on the
target's persistent storage (the paths below use `/srv`):

```bash
sha256sum -c SHA256SUMS
sudo mkdir -p /srv/patchtrack-offline-3.1.0
sudo cp -a . /srv/patchtrack-offline-3.1.0/
cd /srv/patchtrack-offline-3.1.0
tar -xzf patchtrack-3.1.0.tar.gz
cd patchtrack-3.1.0

sudo ./install.sh --check \
  --offline \
  --wheelhouse /srv/patchtrack-offline-3.1.0/wheels \
  --rpm-dir /srv/patchtrack-offline-3.1.0/rpms

sudo ./install.sh \
  --offline \
  --wheelhouse /srv/patchtrack-offline-3.1.0/wheels \
  --rpm-dir /srv/patchtrack-offline-3.1.0/rpms
```

`--rpm-dir` installs the bundle's RPMs with **every dnf repository disabled**.
It does not contact Satellite, the Red Hat CDN or any mirror. If a dependency
is missing from `rpms/`, `dnf` fails and the installer rolls back; rebuild the
bundle on a host with the same architecture and RHEL 9 content.

The target must already be a RHEL/Rocky 9 installation. The bundle supplies the
PatchTrack packages and their dependencies, not a complete operating system.
The bundle contains signed Red Hat packages; the host's Red Hat release key is
normally present from the base installation.

## Non-interactive use

```bash
sudo PATCHTRACK_INSTALL_OFFLINE=1 \
  PATCHTRACK_INSTALL_WHEELHOUSE=/srv/patchtrack-offline-3.1.0/wheels \
  PATCHTRACK_INSTALL_RPM_DIR=/srv/patchtrack-offline-3.1.0/rpms \
  PATCHTRACK_INSTALL_ADMIN_PASSWORD='a long password' \
  ./install.sh --yes
```

Omit `PATCHTRACK_INSTALL_RPM_DIR` on the Satellite-only host.

## What is not needed

- a container runtime, image archive or registry;
- PyPI at installation time (the wheelhouse is local);
- a second host for PostgreSQL;
- access to `download.docker.com` or any container registry;
- cron, systemd timers or a separate job runner.

## Upgrade

The upgrader rebuilds the virtualenv from the new release's lock file. It reads
`installation_mode` and `offline_wheelhouse` from `install.json`, so an offline
installation keeps using the wheelhouse. Put the new release's wheels in that
directory before upgrading; a missing wheel fails the upgrade and rolls back.
RPMs are not changed by an upgrade, so no `--rpm-dir` is needed unless the new
release's documented prerequisites change.

## Validation performed for this release

- All wheels in `requirements.lock.txt` were downloaded with
  `--require-hashes --only-binary=:all:` and installed into a fresh CPython
  3.12 virtualenv with `--no-index --find-links`, with no PyPI access.
- The RPM download produced 175 packages, including `python3.12`,
  `python3.12-pip`, `postgresql-server`, `postgresql`, `postgresql-contrib`,
  `tzdata` and `ca-certificates`.
- Migrations `000`–`025` and all five services ran against PostgreSQL 13.23
  using the exact pinned wheel set.
- `scripts/build-offline-bundle.sh` produced a verified bundle (release,
  46 wheels, 175 RPMs, `SHA256SUMS`, `INSTALL.txt`).

## Verification checklist

- [ ] `sha256sum -c SHA256SUMS` succeeds on the transfer media.
- [ ] The bundle architecture matches the target (`uname -m`).
- [ ] `python3.12 --version` is 3.12 on the target after RPM installation.
- [ ] `sudo ./install.sh --check ...` passes every required check.
- [ ] `/readyz` reports `ready`, including `database` and `backup worker`.
- [ ] Sign in works over HTTPS; generate one report and download it.
- [ ] Create one data archive at **Administration → Data backups** and download it.
