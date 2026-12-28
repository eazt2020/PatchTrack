# PatchTrack native deployment RPM.
#
# Build with scripts/build-rpm.sh, which supplies the release tarball and the
# pinned wheelhouse. The package is architecture-specific because the Python
# wheels are; build one RPM per target architecture.
#
# The RPM installs the application tree, systemd units and wheelhouse. Run
# `sudo patchtrack-setup` once to create the database, secrets, virtualenv and
# start the services. `dnf upgrade patchtrack` refreshes the virtualenv and
# restarts an existing installation; configuration, data and the database are
# preserved.

%{!?_version:%global _version 3.1.0}
%{!?_unitdir:%global _unitdir /usr/lib/systemd/system}

Name:           patchtrack
Version:        %{_version}
Release:        1%{?dist}
Summary:        Patch compliance tracking, evaluation and reporting
License:        AGPL-3.0-only
URL:            https://github.com/eazt2020/PatchTrack
Source0:        patchtrack-%{version}.tar.gz

# The application is pure Python but the bundled wheelhouse is
# architecture-specific; the RPM therefore inherits the build host's arch.
AutoReqProv:    no
Requires:       python3.12
Requires:       python3.12-pip
Requires:       postgresql-server
Requires:       postgresql
Requires:       postgresql-contrib
Requires:       tzdata
Requires:       ca-certificates
Requires:       systemd
Requires:       bash
Requires:       sed
Requires:       coreutils
Requires(pre):  /bin/sh
Requires(post): /bin/sh systemd
Requires(preun): /bin/sh systemd
Requires(postun): /bin/sh systemd

%description
PatchTrack records and reports server patch-compliance status. It runs as
five systemd services around a local PostgreSQL cluster. This RPM carries the
application, its systemd units and the pinned Python wheelhouse so it can be
installed from Red Hat Satellite or a local air-gapped repository.

%prep
%setup -q

%install
rm -rf %{buildroot}
install -d %{buildroot}/opt/patchtrack
cp -a services deploy scripts docs LICENSE README.md \
    install.sh uninstall.sh upgrade.sh .env.example \
    %{buildroot}/opt/patchtrack/
chmod -R u+rwX,go+rX %{buildroot}/opt/patchtrack

install -d %{buildroot}%{_unitdir}
install -m 0644 deploy/systemd/patchtrack.service \
    deploy/systemd/patchtrack.target \
    deploy/systemd/patchtrack@.service \
    deploy/systemd/patchtrack-migrate.service \
    deploy/systemd/patchtrack-backup.service \
    %{buildroot}%{_unitdir}/

install -d %{buildroot}%{_datadir}/patchtrack/wheels
if [ -z "$(find %{_wheelsdir} -maxdepth 1 -name '*.whl' -print -quit)" ]; then
    echo "no wheels in %{_wheelsdir}" >&2
    exit 1
fi
cp -a %{_wheelsdir}/*.whl %{buildroot}%{_datadir}/patchtrack/wheels/
chmod 0644 %{buildroot}%{_datadir}/patchtrack/wheels/*.whl

install -d %{buildroot}%{_bindir}
install -m 0755 packaging/rpm/patchtrack-setup %{buildroot}%{_bindir}/patchtrack-setup

%post
systemctl daemon-reload >/dev/null 2>&1 || :
# An upgrade replaces the application and wheelhouse. Refresh the virtualenv
# created by patchtrack-setup, update the recorded release, run migrations and
# start every service again. An initial install leaves setup to the operator.
if [ "$1" -eq 2 ] && [ -x /opt/patchtrack-venv/bin/pip ] \
        && [ -f /etc/patchtrack/install.json ]; then
    /opt/patchtrack-venv/bin/pip install --no-index \
        --find-links /usr/share/patchtrack/wheels \
        --require-hashes \
        -r /opt/patchtrack/deploy/requirements/requirements.lock.txt || exit 1
    if [ -f /etc/patchtrack/.env ]; then
        sed -i "s/^PATCHTRACK_VERSION=.*/PATCHTRACK_VERSION=%{version}/" \
            /etc/patchtrack/.env
        chown root:patchtrack /etc/patchtrack/.env 2>/dev/null || :
        chmod 0640 /etc/patchtrack/.env 2>/dev/null || :
    fi
    sed -i "s/\"version\": \"[^\"]*\"/\"version\": \"%{version}\"/" \
        /etc/patchtrack/install.json
    chown root:patchtrack /etc/patchtrack/install.json 2>/dev/null || :
    chmod 0640 /etc/patchtrack/install.json 2>/dev/null || :
    systemctl restart patchtrack-migrate.service || exit 1
    systemctl restart patchtrack.target || exit 1
fi

%preun
# Stop before replacing files (upgrade) or removing them (erase).
systemctl stop patchtrack.service patchtrack.target \
    patchtrack@gateway.service patchtrack@reporting.service \
    patchtrack@compliance.service patchtrack@inventory.service \
    patchtrack@identity.service patchtrack-backup.service \
    >/dev/null 2>&1 || :
if [ "$1" -eq 0 ]; then
    systemctl disable patchtrack.service patchtrack.target \
        patchtrack@gateway.service patchtrack@reporting.service \
        patchtrack@compliance.service patchtrack@inventory.service \
        patchtrack@identity.service patchtrack-backup.service \
        patchtrack-migrate.service >/dev/null 2>&1 || :
fi

%postun
systemctl daemon-reload >/dev/null 2>&1 || :
if [ "$1" -eq 0 ]; then
    # The virtualenv and environment symlink are created by patchtrack-setup,
    # not owned by the RPM. Configuration, reports, backups and the database
    # are deliberately preserved.
    rm -rf /opt/patchtrack-venv
    rm -f /opt/patchtrack/.env
    rmdir /opt/patchtrack 2>/dev/null || :
fi

%files
%defattr(-,root,root,-)
/opt/patchtrack
%{_unitdir}/patchtrack.service
%{_unitdir}/patchtrack.target
%{_unitdir}/patchtrack@.service
%{_unitdir}/patchtrack-migrate.service
%{_unitdir}/patchtrack-backup.service
%dir %{_datadir}/patchtrack
%{_datadir}/patchtrack/wheels
%{_bindir}/patchtrack-setup

%changelog
* Mon Dec 28 2026 PatchTrack maintainers <maintainers@patchtrack.invalid> - 3.1.0-1
- Native systemd deployment with bundled wheelhouse and patchtrack-setup.
