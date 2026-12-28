#!/usr/bin/env python3
"""Guided PatchTrack uninstaller for the native deployment.

The uninstaller reads the manifest written by the guided installer
(``install.json``), checks what is actually present, removes only the things
that installation owns, and verifies the result:

1. preflight: root, manifest, paths, systemd units, service account, local
   database and data directory;
2. removal: stop and disable the native units, remove the unit files, the
   application tree, the virtualenv and installer-managed configuration;
3. optionally drop the local PostgreSQL database and role, and delete the data
   directory, only when ``--purge-data`` is given explicitly;
4. account removal only when nothing the account owns is left behind;
5. postcheck: the paths, units and account are gone, and preserved data is
   reported.

A configuration or data file the installer did not create is never deleted; it
is reported so an operator can keep or remove it deliberately. There is no
rollback: an uninstall deletes state, so every step is checked before it runs.
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

# The uninstaller reuses the installer's command, check and path helpers so
# both tools agree on protected paths and manifest semantics.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import patchtrack_install as base  # noqa: E402

MANAGED_SECRETS = ("database_url", "jwt_secret", "service_token", "secrets_key")
MANAGED_CONFIG_FILES = ("install.json", ".env")
PROTECTED_ACCOUNT_NAMES = {"root", "nobody", "postgres"}


class UninstallError(RuntimeError):
    """A condition that must stop the uninstall before or during removal."""


class UserCancelled(UninstallError):
    """The operator chose not to continue."""


@dataclass
class Manifest:
    path: Path
    config_dir: Path
    install_dir: Path
    secrets_dir: Path
    data_dir: Path
    venv_dir: Path
    runtime: str = "native"
    service_user: str = ""
    service_group: str = ""
    created_user: bool = False
    created_group: bool = False
    version: str = ""
    installation_mode: str = "online"
    offline_wheelhouse: Optional[Path] = None
    database_local: bool = False
    database_name: str = ""
    database_role: str = ""
    database_created: bool = False
    package_managed: bool = False
    units: Tuple[str, ...] = ()
    systemd_dir: Path = base.SYSTEMD_DIR

    @property
    def env_file(self) -> Path:
        return self.config_dir / ".env"

    @property
    def ports_dir(self) -> Path:
        return self.config_dir / "ports"


@dataclass
class Options:
    check: bool = False
    yes: bool = False
    purge_data: bool = False
    purge_sample_data: bool = False
    keep_account: bool = False
    config_dir: Path = base.DEFAULT_CONFIG_DIR


@dataclass
class RuntimeState:
    units_present: List[str] = field(default_factory=list)
    units_active: List[str] = field(default_factory=list)
    database_present: bool = False
    data_present: bool = False
    account_present: bool = False


# --------------------------------------------------------------------- helpers

def _ask_yes_no(label: str, default: bool = False) -> bool:
    marker = "Y/n" if default else "y/N"
    while True:
        try:
            raw = input(f"    {label} [{marker}]: ").strip().lower()
        except EOFError as exc:
            raise UserCancelled(
                "no input available; rerun interactively or use --yes"
            ) from exc
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        base.warn("please answer yes or no")


def _absolute(value: object, label: str) -> Path:
    if not isinstance(value, str) or not value.startswith("/"):
        raise UninstallError(f"{label} in install.json must be an absolute path")
    path = base.clean_path(value)
    problem = base._path_error(str(path))
    if problem:
        raise UninstallError(f"{label} {problem}")
    return path


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return values
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _read_secret(
    manifest: Manifest,
    env: dict[str, str],
    file_variable: str,
    default_name: str,
    plain_variable: str,
) -> str:
    """Read a file-backed secret, then the plain variable in the same `.env`."""
    location = env.get(file_variable, "")
    candidates = [Path(location)] if location else []
    candidates.append(manifest.secrets_dir / default_name)
    for path in candidates:
        try:
            value = path.read_text().strip()
        except OSError:
            continue
        if value:
            return value
    plain = env.get(plain_variable, "").strip()
    if plain:
        return plain
    raise OSError(
        f"{file_variable} and {plain_variable} are both absent or empty"
    )


def load_manifest(path: Path) -> Manifest:
    if path.is_symlink():
        raise UninstallError(f"{path} is a symbolic link; refusing to trust it")
    if not path.is_file():
        raise UninstallError(
            f"{path} was not found. Point --config-dir at the configuration "
            "directory chosen during installation."
        )
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise UninstallError(f"cannot read {path}: {exc}") from None
    if not isinstance(data, dict):
        raise UninstallError(f"{path} is not an installation manifest")

    config_dir = _absolute(data.get("config_dir"), "config_dir")
    install_dir = _absolute(data.get("install_dir"), "install_dir")
    secrets_dir = _absolute(data.get("secrets_dir"), "secrets_dir")
    if config_dir.resolve() != path.parent.resolve():
        raise UninstallError(
            f"{path} records config_dir {config_dir}, which is not its own directory"
        )
    if secrets_dir != config_dir / "secrets":
        raise UninstallError(
            f"secrets_dir in install.json must be {config_dir / 'secrets'}"
        )
    if config_dir == install_dir or base.paths_overlap(config_dir, install_dir):
        raise UninstallError("the application and configuration directories overlap")
    for label, value in (
        ("install directory", install_dir),
        ("configuration directory", config_dir),
    ):
        problem = base.validate_install_path(str(value), label)
        if problem:
            raise UninstallError(problem)

    runtime = str(data.get("runtime") or "")
    if runtime in ("docker", "podman"):
        raise UninstallError(
            "this installation was made by the container deployment. This "
            "release manages only the native deployment; run the previous "
            "release's uninstall.sh for it, or migrate the data first."
        )
    if runtime != "native":
        raise UninstallError("runtime in install.json must be native")

    data_dir = _absolute(
        data.get("data_dir") or str(base.DEFAULT_DATA_DIR), "data_dir"
    )
    venv_dir = _absolute(
        data.get("venv_dir") or str(base.DEFAULT_VENV_DIR), "venv_dir"
    )

    service_user = str(data.get("service_user") or "")
    if service_user:
        problem = base.validate_service_user(service_user)
        if problem:
            raise UninstallError(f"service_user in install.json {problem}")
        if service_user in PROTECTED_ACCOUNT_NAMES:
            raise UninstallError("refusing to manage a system account")

    units = data.get("systemd", {}).get("units") if isinstance(
        data.get("systemd"), dict
    ) else None
    if not isinstance(units, list) or not units:
        units = list(base.SYSTEMD_UNIT_NAMES)
    for name in units:
        if not isinstance(name, str) or not re.fullmatch(
            r"[A-Za-z0-9@._-]+\.(service|target)", name
        ):
            raise UninstallError("systemd.units in install.json is not valid")
    systemd_dir = base.SYSTEMD_DIR
    package_managed = data.get("package_managed") is True
    if isinstance(data.get("systemd"), dict):
        if data["systemd"].get("dir"):
            systemd_dir = _absolute(data["systemd"]["dir"], "systemd.dir")
        if data["systemd"].get("package_managed") is True:
            package_managed = True

    database = data.get("database") if isinstance(data.get("database"), dict) else {}
    database_local = database.get("local") is True
    database_name = str(database.get("name") or "")
    database_role = str(database.get("role") or "")
    database_created = database.get("created_by_installer") is True
    if database_local:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", database_name):
            raise UninstallError("database.name in install.json is not valid")
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", database_role):
            raise UninstallError("database.role in install.json is not valid")

    mode = str(data.get("installation_mode") or "online")
    if mode not in ("online", "offline"):
        raise UninstallError("installation_mode in install.json must be online or offline")
    wheelhouse_value = data.get("offline_wheelhouse")
    wheelhouse = None
    if wheelhouse_value:
        wheelhouse = _absolute(wheelhouse_value, "offline_wheelhouse")

    return Manifest(
        path=path,
        config_dir=config_dir,
        install_dir=install_dir,
        secrets_dir=secrets_dir,
        data_dir=data_dir,
        venv_dir=venv_dir,
        runtime="native",
        service_user=service_user,
        service_group=str(data.get("service_group") or service_user),
        # A manifest written before these flags existed cannot prove ownership,
        # so the safe default is "do not remove the account".
        created_user=data.get("created_user") is True,
        created_group=data.get("created_group") is True,
        version=str(data.get("version") or ""),
        installation_mode=mode,
        offline_wheelhouse=wheelhouse,
        database_local=database_local,
        database_name=database_name,
        database_role=database_role,
        database_created=database_created,
        package_managed=package_managed,
        units=tuple(units),
        systemd_dir=systemd_dir,
    )


def infer_service_user(manifest: Manifest) -> str:
    if manifest.service_user:
        return manifest.service_user
    try:
        owner = manifest.install_dir.stat().st_uid
        record = pwd.getpwnam("patchtrack")
    except (OSError, KeyError):
        return ""
    return "patchtrack" if record.pw_uid == owner else ""


def _unit_path(manifest: Manifest, name: str) -> Path:
    return manifest.systemd_dir / name


def _unit_owned(manifest: Manifest, path: Path) -> bool:
    try:
        text = path.read_text()
    except OSError:
        return False
    return base.systemd_unit_is_installer_owned(text, manifest.install_dir)


def inspect_runtime(manifest: Manifest) -> RuntimeState:
    state = RuntimeState()
    for name in manifest.units:
        path = _unit_path(manifest, name)
        if path.exists() or path.is_symlink():
            state.units_present.append(name)
        active = base.run_command(
            ["systemctl", "is-active", name], capture=True, check=False
        )
        if active.returncode == 0 and active.stdout.strip() == "active":
            state.units_active.append(name)
    state.data_present = manifest.data_dir.exists()
    try:
        pwd.getpwnam(manifest.service_user or "patchtrack")
        state.account_present = True
    except (KeyError, TypeError):
        state.account_present = False
    if manifest.database_local:
        result = base.run_command(
            ["runuser", "-u", "postgres", "--", "psql", "-X", "-q", "-tAc",
             f"SELECT 1 FROM pg_database WHERE datname = '{manifest.database_name}'"],
            capture=True, check=False,
        )
        state.database_present = result.returncode == 0 and bool(result.stdout.strip())
    return state


def unknown_config_entries(manifest: Manifest) -> Tuple[List[Path], List[Path]]:
    """Files in the configuration directory the installer did not create."""
    top: List[Path] = []
    secret: List[Path] = []
    if manifest.config_dir.is_dir():
        for entry in sorted(manifest.config_dir.iterdir()):
            if entry.name in MANAGED_CONFIG_FILES:
                continue
            if entry.name in ("secrets", "ports"):
                continue
            if entry.is_symlink() or not entry.is_dir():
                top.append(entry)
    if manifest.secrets_dir.is_dir():
        for entry in sorted(manifest.secrets_dir.iterdir()):
            if entry.name in MANAGED_SECRETS:
                continue
            secret.append(entry)
    if manifest.ports_dir.is_dir():
        for entry in sorted(manifest.ports_dir.iterdir()):
            if entry.name in base.SERVICES:
                continue
            top.append(entry)
    return top, secret


def collect_preflight(manifest: Manifest, options: Options) -> Tuple[List[base.Check], RuntimeState]:
    checks: List[base.Check] = []
    state = inspect_runtime(manifest)

    checks.append(base.Check(
        "root privileges", os.geteuid() == 0,
        "running as root" if os.geteuid() == 0 else "rerun with sudo",
        remediation="Run the uninstaller with sudo.",
    ))
    checks.append(base.Check("installation manifest", True, str(manifest.path)))
    for label, path in (
        ("application directory", manifest.install_dir),
        ("configuration directory", manifest.config_dir),
        ("virtualenv directory", manifest.venv_dir),
    ):
        if path.is_symlink():
            checks.append(base.Check(label, False, f"{path} is a symbolic link"))
        else:
            checks.append(base.Check(label, True, str(path)))
    checks.append(base.Check(
        "systemd units",
        bool(state.units_present),
        f"{len(state.units_present)} unit file(s) present"
        if state.units_present else "no PatchTrack unit files were found",
        required=False,
        warning=not state.units_present,
        remediation="The units may already have been removed; continue to clean the remaining files.",
    ))
    unowned = [
        name for name in state.units_present
        if not _unit_owned(manifest, _unit_path(manifest, name))
    ]
    checks.append(base.Check(
        "unit ownership", not unowned,
        "every unit belongs to this installation"
        if not unowned else "not created by this installer: " + ", ".join(unowned),
        required=False,
        warning=bool(unowned),
        remediation="Leave those units in place and remove them deliberately if they are not needed.",
    ))
    if manifest.database_local and options.purge_data and manifest.database_created:
        checks.append(base.Check(
            "PostgreSQL access",
            base.command_exists("psql") and base.command_exists("runuser"),
            "psql is available" if base.command_exists("psql") else "psql is missing",
            remediation="Install the PostgreSQL client before purging the database.",
        ))
    checks.append(base.Check(
        "data directory",
        True,
        f"{manifest.data_dir} will be "
        + ("DELETED" if options.purge_data else "preserved"),
        required=False,
        warning=options.purge_data,
    ))
    checks.append(base.Check(
        "database",
        True,
        (
            f"{manifest.database_name} will be DELETED"
            if options.purge_data and manifest.database_local and manifest.database_created
            else "preserved"
            if manifest.database_local
            else "external database is not managed by this installer"
        ),
        required=False,
        warning=options.purge_data and manifest.database_local and manifest.database_created,
    ))
    if manifest.database_local and manifest.database_created and not options.purge_data:
        checks.append(base.Check(
            "database retained",
            True,
            "the database and role remain; rerun with --purge-data to remove them",
            required=False,
        ))
    return checks, state


# --------------------------------------------------------------- uninstallation

class Uninstaller:
    def __init__(self, manifest: Manifest, options: Options, state: RuntimeState):
        self.manifest = manifest
        self.options = options
        self.state = state
        self.failures: List[str] = []
        self.user = "" if options.keep_account else infer_service_user(manifest)
        self.account_removed = False
        self.leftovers: List[Path] = []
        self.units_removed: List[str] = []
        self.units_preserved: List[str] = []
        self.database_removed = False

    def stop_services(self) -> None:
        base.step("Stopping the PatchTrack services")
        ordered = [
            "patchtrack.service",
            "patchtrack.target",
            "patchtrack@gateway.service",
            "patchtrack@reporting.service",
            "patchtrack@compliance.service",
            "patchtrack@inventory.service",
            "patchtrack@identity.service",
            "patchtrack-backup.service",
            "patchtrack-migrate.service",
        ]
        for unit in ordered:
            result = base.run_command(
                ["systemctl", "disable", "--now", unit],
                check=False, capture=True,
            )
            detail = (result.stderr or result.stdout or "").lower()
            if result.returncode != 0 and not any(
                phrase in detail
                for phrase in ("not loaded", "not found", "does not exist", "no such file")
            ):
                self.failures.append(
                    f"could not stop and disable {unit}: "
                    + (result.stderr or result.stdout or "").strip()
                )
        base.info("services stopped")

    def remove_units(self) -> None:
        base.step("Removing the installer-owned systemd units")
        for name in self.manifest.units:
            path = _unit_path(self.manifest, name)
            if not (path.exists() or path.is_symlink()):
                continue
            if not _unit_owned(self.manifest, path):
                self.units_preserved.append(name)
                base.warn(f"keeping {path}: it was not created for this installation")
                continue
            try:
                path.unlink()
            except OSError as exc:
                self.failures.append(f"could not remove {path}: {exc}")
                continue
            self.units_removed.append(name)
        if self.units_removed:
            reload_result = base.run_command(
                ["systemctl", "daemon-reload"], check=False, capture=True
            )
            if reload_result.returncode != 0:
                self.failures.append(
                    "could not reload systemd: "
                    + (reload_result.stderr or "").strip()
                )
        base.info(f"{len(self.units_removed)} systemd unit(s) removed")

    def remove_database(self) -> None:
        if not self.options.purge_data:
            return
        if not (self.manifest.database_local and self.manifest.database_created):
            return
        base.step("Dropping the local PostgreSQL database and role")
        for sql in (
            f'DROP DATABASE IF EXISTS "{self.manifest.database_name}"',
            f'DROP ROLE IF EXISTS "{self.manifest.database_role}"',
        ):
            result = base.run_command(
                ["runuser", "-u", "postgres", "--", "psql", "-X", "-q",
                 "-v", "ON_ERROR_STOP=1", "-c", sql],
                check=False, capture=True,
            )
            if result.returncode != 0:
                self.failures.append(
                    "could not remove database objects: "
                    + (result.stderr or result.stdout or "").strip()
                )
                return
        self.database_removed = True
        base.info("database and role removed")

    def remove_files(self) -> bool:
        base.step("Removing the application files and virtualenv")
        for path, label in (
            (self.manifest.install_dir, "application tree"),
            (self.manifest.venv_dir, "virtualenv"),
        ):
            if path.is_symlink():
                self.failures.append(
                    f"{path} is a symbolic link; refusing to remove the {label}"
                )
                continue
            try:
                base.remove_tree(path)
            except (OSError, base.InstallerError) as exc:
                self.failures.append(f"could not remove {path}: {exc}")
                continue
            base.info(f"removed {path}")
        if self.failures:
            return False

        base.step("Removing installer-managed configuration")
        removed = 0
        for path in (
            self.manifest.env_file,
            self.manifest.path,
            *(self.manifest.secrets_dir / name for name in MANAGED_SECRETS),
            *(self.manifest.ports_dir / name for name in base.SERVICES),
        ):
            try:
                if path.is_symlink() or path.is_file():
                    path.unlink()
                    removed += 1
            except OSError as exc:
                self.failures.append(f"could not remove {path}: {exc}")
        for directory in (
            self.manifest.ports_dir,
            self.manifest.secrets_dir,
            self.manifest.config_dir,
        ):
            try:
                directory.rmdir()
            except OSError:
                pass
        self.leftovers = (
            unknown_config_entries(self.manifest)[0]
            + unknown_config_entries(self.manifest)[1]
        )
        base.info(f"removed {removed} configuration item(s)")
        if self.leftovers:
            base.warn(
                f"{len(self.leftovers)} file(s) not created by the installer were "
                "preserved in the configuration directory"
            )
        return True

    def remove_data(self) -> None:
        if not self.options.purge_data:
            base.info(f"data directory preserved at {self.manifest.data_dir}")
            return
        base.step("Removing the data directory")
        try:
            base.remove_tree(self.manifest.data_dir)
        except (OSError, base.InstallerError) as exc:
            self.failures.append(f"could not remove {self.manifest.data_dir}: {exc}")
            return
        base.info(f"removed {self.manifest.data_dir}")

    def remove_account(self) -> None:
        if not self.user or not (self.manifest.created_user or self.manifest.created_group):
            return
        base.step(f"Removing the service account {self.user}")
        if self.manifest.config_dir.exists() or self.manifest.install_dir.exists():
            base.warn(
                f"keeping account {self.user}: files remain in the application or "
                "configuration directory"
            )
            return
        if self.manifest.created_user:
            try:
                pwd.getpwnam(self.user)
            except KeyError:
                base.info(f"user {self.user} does not exist")
            else:
                result = base.run_command(["userdel", self.user], check=False, capture=True)
                if result.returncode != 0:
                    self.failures.append(
                        f"could not remove user {self.user}: "
                        + (result.stderr or result.stdout or "").strip()
                    )
                    return
                base.info(f"user {self.user} removed")
        if self.manifest.created_group:
            try:
                grp.getgrnam(self.manifest.service_group)
            except KeyError:
                self.account_removed = True
                return
            result = base.run_command(
                ["groupdel", self.manifest.service_group], check=False, capture=True
            )
            if result.returncode != 0:
                self.failures.append(
                    f"could not remove group {self.manifest.service_group}: "
                    + (result.stderr or result.stdout or "").strip()
                )
                return
            base.info(f"group {self.manifest.service_group} removed")
        self.account_removed = True

    def run(self) -> bool:
        self.stop_services()
        self.remove_units()
        self.remove_database()
        files_removed = self.remove_files()
        if files_removed:
            self.remove_data()
            self.remove_account()
        else:
            base.warn("leaving the data directory and service account in place "
                      "because the application files could not be removed")
        return not self.failures


# ------------------------------------------------------------------- postcheck

def collect_postflight(
    manifest: Manifest, options: Options, uninstaller: Uninstaller
) -> List[base.Check]:
    checks: List[base.Check] = []
    for label, path in (
        ("application directory removed", manifest.install_dir),
        ("virtualenv removed", manifest.venv_dir),
    ):
        checks.append(base.Check(
            label,
            not path.exists() and not path.is_symlink(),
            f"{path} still exists" if path.exists() or path.is_symlink() else str(path),
        ))
    managed_present = [
        path for path in (
            manifest.env_file,
            manifest.path,
            *(manifest.secrets_dir / name for name in MANAGED_SECRETS),
            *(manifest.ports_dir / name for name in base.SERVICES),
        ) if path.exists() or path.is_symlink()
    ]
    checks.append(base.Check(
        "installer configuration removed",
        not managed_present,
        ", ".join(str(path) for path in managed_present)
        if managed_present else "installer-created files are gone",
    ))
    remaining_units = [
        name for name in uninstaller.units_removed
        if _unit_path(manifest, name).exists()
    ]
    checks.append(base.Check(
        "systemd units removed",
        not remaining_units,
        ", ".join(remaining_units) if remaining_units else "removed units are gone",
    ))
    if uninstaller.units_preserved:
        checks.append(base.Check(
            "systemd units preserved",
            True,
            "kept (not owned by this installation): "
            + ", ".join(uninstaller.units_preserved),
            required=False,
        ))
    checks.append(base.Check(
        "data directory " + ("removed" if options.purge_data else "preserved"),
        not manifest.data_dir.exists() if options.purge_data else True,
        (
            f"{manifest.data_dir} still exists"
            if options.purge_data and manifest.data_dir.exists()
            else str(manifest.data_dir)
        ) if options.purge_data else (
            str(manifest.data_dir) if manifest.data_dir.exists()
            else "no data directory remains"
        ),
    ))
    if manifest.database_local:
        present = _database_present(manifest)
        expected = not (options.purge_data and manifest.database_created)
        checks.append(base.Check(
            "database " + ("dropped" if not expected else "preserved"),
            present == expected,
            f"{manifest.database_name} "
            + ("still exists" if present else "is gone"),
        ))
    if uninstaller.account_removed:
        try:
            pwd.getpwnam(uninstaller.user)
            user_gone = False
        except KeyError:
            user_gone = True
        checks.append(base.Check(
            "service user removed",
            user_gone,
            uninstaller.user + (" still exists" if not user_gone else " is gone"),
        ))
    if manifest.config_dir.exists():
        checks.append(base.Check(
            "configuration directory",
            True,
            f"{manifest.config_dir} remains with operator-created files"
            if uninstaller.leftovers else f"{manifest.config_dir} remains",
            required=False,
        ))
    return checks


def _database_present(manifest: Manifest) -> bool:
    result = base.run_command(
        ["runuser", "-u", "postgres", "--", "psql", "-X", "-q", "-tAc",
         f"SELECT 1 FROM pg_database WHERE datname = '{manifest.database_name}'"],
        capture=True, check=False,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


# ------------------------------------------------------------------------ flow

def summary(manifest: Manifest, options: Options, state: RuntimeState,
            leftovers: List[Path]) -> None:
    print()
    print(base.colour("Uninstallation summary", "1;1"))
    print(f"    Application directory : {manifest.install_dir}")
    print(f"    Configuration         : {manifest.config_dir}")
    print(f"    Virtualenv            : {manifest.venv_dir}")
    print(f"    Data directory        : "
          f"{'DELETE ' if options.purge_data else 'preserve '}{manifest.data_dir}")
    print(f"    Runtime               : native (systemd)")
    print(f"    Installation mode     : {manifest.installation_mode}")
    if manifest.offline_wheelhouse:
        print(f"    Offline wheelhouse    : {manifest.offline_wheelhouse} (kept)")
    print(f"    Database              : "
          + ("DELETE local database and role"
             if options.purge_data and manifest.database_created and manifest.database_local
             else "preserve" if manifest.database_local
             else "external, not managed here"))
    user = infer_service_user(manifest)
    owned = manifest.created_user or manifest.created_group
    if options.keep_account or not user:
        account = "keep"
    elif not owned:
        account = f"keep {user} (pre-existing, not created by the installer)"
    else:
        account = f"remove {user}"
    print(f"    Service account       : {account}")
    print("    Operator files        : "
          + (f"{len(leftovers)} preserved" if leftovers else "none"))
    print("    There is no rollback: verify the summary before continuing.")


def purge_sample_data(manifest: Manifest, options: Options) -> int:
    """Remove only the synthetic sample rows; the installation stays intact."""
    print(base.colour("PatchTrack sample data purge", "1;1"))
    if options.purge_data or options.keep_account:
        base.error(
            "--purge-sample-data removes sample rows only; do not combine it "
            "with --purge-data or --keep-account"
        )
        return 1
    if os.geteuid() != 0:
        base.error("sample data can be purged only as root; rerun with sudo")
        return 1
    script = manifest.install_dir / "scripts" / "purge-sample-data.py"
    if not script.is_file():
        base.error(
            f"{script} is missing. This installation predates sample-data "
            "support; update the application tree first."
        )
        return 1
    env = _read_env(manifest.env_file)
    try:
        database_url = _read_secret(
            manifest, env, "PATCHTRACK_DATABASE_URL_FILE", "database_url",
            "PATCHTRACK_DATABASE_URL",
        )
        jwt_secret = _read_secret(
            manifest, env, "PATCHTRACK_JWT_SECRET_FILE", "jwt_secret",
            "PATCHTRACK_JWT_SECRET",
        )
    except OSError as exc:
        base.error(f"cannot read the bootstrap secrets: {exc}")
        return 1
    environment = dict(os.environ)
    environment.update({
        "PATCHTRACK_DATABASE_URL": database_url,
        "PATCHTRACK_JWT_SECRET": jwt_secret,
        "PATCHTRACK_ENVIRONMENT": "production",
        "PATCHTRACK_SCHEDULER_ENABLED": "false",
        "PATCHTRACK_REPORT_DIR": str(manifest.data_dir / "reports"),
        "PYTHONPATH": (
            f"{manifest.install_dir}/services/common:"
            f"{manifest.install_dir}/services"
        ),
    })
    result = base.run_command(
        [str(manifest.venv_dir / "bin" / "python"), str(script)],
        check=False, capture=False, env=environment,
    )
    return result.returncode


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="uninstall.sh",
        description=(
            "Guided PatchTrack uninstallation: prechecks the native deployment, "
            "removes only what the installer created, and verifies the result."
        ),
    )
    parser.add_argument(
        "--check", action="store_true",
        help="run the prechecks and print the plan without changing anything",
    )
    parser.add_argument(
        "--yes", action="store_true",
        help="non-interactive; combine with --purge-data to delete data and the database",
    )
    parser.add_argument(
        "--config-dir", default=str(base.DEFAULT_CONFIG_DIR),
        help="configuration directory containing install.json (default: /etc/patchtrack)",
    )
    parser.add_argument(
        "--purge-data", action="store_true",
        help=(
            "ALSO delete the local PostgreSQL database and role, and the data "
            "directory (reports, backups, restore uploads, Solaris inbox, TLS)"
        ),
    )
    parser.add_argument(
        "--purge-sample-data", action="store_true",
        help=(
            "remove only the synthetic sample data loaded by the installer, "
            "leaving the application, services, database and configuration in place"
        ),
    )
    parser.add_argument(
        "--keep-account", action="store_true",
        help="leave the service user and group in place",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    options = Options(
        check=args.check,
        yes=args.yes,
        purge_data=args.purge_data,
        purge_sample_data=args.purge_sample_data,
        keep_account=args.keep_account,
        config_dir=base.clean_path(args.config_dir),
    )
    manifest_path = options.config_dir / "install.json"

    try:
        manifest = load_manifest(manifest_path)
    except UninstallError as exc:
        base.error(str(exc))
        return 1

    if options.purge_sample_data:
        return purge_sample_data(manifest, options)

    if manifest.package_managed:
        base.error(
            "This installation is managed by the patchtrack RPM. Remove the "
            "package with 'dnf remove patchtrack'; the RPM stops the services "
            "and removes the application and virtualenv. It deliberately "
            "preserves /etc/patchtrack, /var/lib/patchtrack and the database; "
            "remove those manually only after taking a backup."
        )
        return 1

    if not manifest.service_user:
        manifest.service_user = infer_service_user(manifest)
        manifest.service_group = manifest.service_user

    checks, state = collect_preflight(manifest, options)
    print(base.colour("PatchTrack uninstall prechecks", "1;1"))
    failures, warnings = base.print_checks(checks)
    if failures:
        print()
        base.error(f"{failures} required precheck(s) failed; nothing has been changed.")
        return 1

    leftovers = unknown_config_entries(manifest)[0] + unknown_config_entries(manifest)[1]
    summary(manifest, options, state, leftovers)

    if options.check:
        print()
        if warnings:
            base.warn(f"{warnings} warning(s); review the notes above.")
        else:
            base.info("All required prechecks passed; nothing has been changed.")
        return 0

    if options.purge_data and not options.yes:
        base.warn(
            "This permanently deletes the local database, reports, backups, "
            "restore uploads, Solaris inbox and TLS certificate."
        )
        try:
            confirmed = _ask_yes_no(
                "Delete ALL PatchTrack data permanently?", False
            )
        except UserCancelled as exc:
            base.error(str(exc))
            return 2
        if not confirmed:
            base.info("Uninstallation cancelled; nothing has been changed.")
            return 0

    if not options.yes:
        try:
            if not _ask_yes_no("Proceed with the uninstallation?", False):
                base.info("Uninstallation cancelled; nothing has been changed.")
                return 0
        except UserCancelled as exc:
            base.error(str(exc))
            return 2

    uninstaller = Uninstaller(manifest, options, state)
    uninstaller.run()

    print()
    print(base.colour("Post-uninstallation checks", "1;1"))
    post = collect_postflight(manifest, options, uninstaller)
    post_failures, _ = base.print_checks(post)

    if uninstaller.leftovers:
        print()
        base.warn("These files were not created by the installer and were preserved:")
        for path in uninstaller.leftovers:
            print(f"    {path}")

    print()
    if uninstaller.failures:
        base.error("Uninstallation completed with errors:")
        for failure in uninstaller.failures:
            print(f"    - {failure}", file=sys.stderr)
        return 1
    if post_failures:
        base.error(f"{post_failures} post-uninstallation check(s) failed.")
        return 1
    base.info("PatchTrack was uninstalled.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
