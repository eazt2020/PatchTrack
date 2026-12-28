# RPM package installation

The `patchtrack` RPM is the package-based deployment path for Red Hat
Satellite and air-gapped RHEL/Rocky 9 hosts. It contains:

- the application tree under `/opt/patchtrack`;
- the five systemd units (`patchtrack@.service`, `patchtrack.target`,
  `patchtrack.service`, `patchtrack-migrate.service`,
  `patchtrack-backup.service`) under `/usr/lib/systemd/system`;
- every pinned Python wheel under `/usr/share/patchtrack/wheels`;
- `/usr/bin/patchtrack-setup`, which provisions the host.

It does **not** contain configuration, secrets, reports, backups, the database
or the virtualenv. Those are created by `patchtrack-setup` and preserved across
RPM upgrades and removal.

The RPM is architecture-specific because its wheels are. Build one RPM per
target architecture (`x86_64` or `aarch64`).

## Build the RPM

On a connected build host of the target architecture:

```bash
sudo dnf install -y rpm-build python3.12 python3.12-pip git
scripts/build-rpm.sh 3.1.0
```

The builder:

1. archives the **committed** release (`git archive HEAD`; commit first, or use
   `ALLOW_DIRTY=1` for a local test);
2. downloads every wheel from `deploy/requirements/requirements.lock.txt`
   with `--require-hashes --only-binary=:all:`;
3. runs `rpmbuild` against `packaging/rpm/patchtrack.spec`.

Output:

```
dist/rpm-3.1.0/patchtrack-3.1.0-1.el9.x86_64.rpm
```

Verify:

```bash
rpm -qpi dist/rpm-3.1.0/patchtrack-3.1.0-1.el9.x86_64.rpm
rpm -qlp dist/rpm-3.1.0/patchtrack-3.1.0-1.el9.x86_64.rpm | grep -c '\.whl$'
```

Sign it for the organisation's repository if required:

```bash
rpm --addsign dist/rpm-3.1.0/patchtrack-3.1.0-1.el9.x86_64.rpm
```

## Install from Satellite

Upload the signed RPM into the Satellite content view or a custom product,
then on the host:

```bash
sudo dnf install patchtrack
sudo patchtrack-setup
```

`dnf` resolves these dependencies from Satellite/RHEL content:

- `python3.12`, `python3.12-pip`
- `postgresql-server`, `postgresql`, `postgresql-contrib`
- `tzdata`, `ca-certificates`
- `systemd`, `bash`, `sed`, `coreutils`

`patchtrack-setup` is interactive. It creates the local database and role,
the service account and directories, the virtualenv from the bundled
wheelhouse, `/etc/patchtrack/.env` and the file-backed secrets, enables the
services and verifies `/readyz`. Open `https://<host>:8005` and use the
one-time "create administrator" form.

Non-interactive:

```bash
sudo PATCHTRACK_INSTALL_ADMIN_PASSWORD='a long password' \
  patchtrack-setup --yes
```

## Install on an air-gapped host

Copy the PatchTrack RPM and the dependency RPMs (the `rpms/` directory from
`scripts/build-offline-bundle.sh`, or a complete local repository) to the host.
Put the PatchTrack RPM in the same directory as the dependency RPMs:

```bash
cp dist/rpm-3.1.0/patchtrack-3.1.0-1.el9.x86_64.rpm /media/patchtrack/rpms/
```

With a directory of RPMs and no repositories:

```bash
sudo dnf --disablerepo='*' --noplugins \
  --setopt=install_weak_deps=False \
  install /media/patchtrack/rpms/*.rpm
sudo patchtrack-setup
```

The directory must contain the PatchTrack RPM and its dependency RPMs. If a
dependency is missing, `dnf` fails before running the setup. A local
`createrepo_c` repository with a `.repo` file also works and is preferable for
many hosts.

## Upgrade

```bash
sudo dnf upgrade patchtrack
```

The RPM `%post` script:

1. stops the services (the `%preun` script);
2. replaces the application, units and wheelhouse;
3. refreshes the virtualenv from the new wheelhouse, still with `--no-index`;
4. updates `PATCHTRACK_VERSION` in `/etc/patchtrack/.env` and the version in
   `/etc/patchtrack/install.json`;
5. runs `patchtrack-migrate.service`;
6. restarts `patchtrack.target`.

Configuration, reports, backups and the database are preserved. Do **not** run
`upgrade.sh` on an RPM installation; it refuses package-managed manifests.

## Uninstall

```bash
sudo dnf remove patchtrack
```

The RPM stops and disables the services, removes the application tree,
systemd units, wheelhouse and virtualenv. It deliberately preserves:

- `/etc/patchtrack` (configuration and secrets)
- `/var/lib/patchtrack` (reports, backups, restore uploads, Solaris inbox, TLS)
- the PostgreSQL database and role

To destroy the data as well, after taking a backup:

```bash
sudo rm -rf /etc/patchtrack /var/lib/patchtrack
sudo runuser -u postgres -- psql -c 'DROP DATABASE patchtrack'
sudo runuser -u postgres -- psql -c 'DROP ROLE patchtrack'
```

`uninstall.sh` refuses an RPM-managed installation and explains this
procedure; it never removes RPM-owned files or units.

## Differences from the tarball installer

| | RPM | tarball `install.sh` |
|---|---|---|
| Application/units/wheels | `dnf` | installer copies from the release |
| Python wheels | inside the RPM | `--wheelhouse` |
| Database/secrets/virtualenv | `patchtrack-setup` | `install.sh` |
| Upgrade | `dnf upgrade patchtrack` | `upgrade.sh` |
| Uninstall | `dnf remove patchtrack` | `uninstall.sh` |
| Air-gap RPM source | local directory/repo | `--rpm-dir` |

Both paths produce the same native systemd topology, configuration, database
schema and console.
