#!/usr/bin/env python3
"""Guided PatchTrack upgrade for the native deployment.

Run this from the unpacked directory of the new release. The script:

1. preflights the existing native installation from its ``install.json``
   manifest: root, source and target paths, versions, service account,
   PostgreSQL access, systemd units, current readiness and free space;
2. takes a mandatory backup of the previous application tree, configuration
   (``.env``, secrets, manifest) and a PostgreSQL custom-format dump under
   ``/var/lib/patchtrack/upgrades``;
3. stages the new tree beside the current one, swaps it in, verifies every
   managed file matches, refreshes the installer-owned systemd units, rebuilds
   the virtualenv, updates the version and applies migrations;
4. starts every service again through the ``patchtrack.target`` unit;
5. verifies readiness, the sign-in page and the recorded version.

Only a published release may be the source of an upgrade. A host carrying a
withdrawn build, such as the retracted 3.0.5, is refused and must be
reinstalled on the published release and restored from its backup.

If any step after the swap fails, it restores the previous tree, ``.env``,
manifest, systemd units and virtualenv, restores the database dump when
migrations had started, and starts the previous version again. The backup is
never deleted automatically.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import patchtrack_install as base  # noqa: E402
import patchtrack_uninstall as manifest_reader  # noqa: E402

DEFAULT_BACKUP_ROOT = Path("/var/lib/patchtrack/upgrades")
VERSION_RE = re.compile(r"[0-9][A-Za-z0-9._-]{0,31}")
DISK_HEADROOM = 512 * 1024 ** 2
READY_TIMEOUT = 300

PUBLISHED_RELEASES = ("3.0.3", "3.0.7", "3.1.0")
WITHDRAWN_RELEASES = ("3.0.5",)
APPLICATION_SERVICES = (
    "gateway", "identity", "inventory", "compliance", "reporting",
)
TREE_IGNORED_NAMES = {
    ".git", ".runtime", "dist", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "venv", ".venv", ".env",
}
TREE_IGNORED_SUFFIXES = (
    ".pyc", ".pyo", ".log", ".pem", ".key", ".crt", ".p12",
)


class UpgradeError(RuntimeError):
    """A condition that stops the upgrade and triggers rollback."""


class UserCancelled(UpgradeError):
    """The operator chose not to continue."""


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


def read_env(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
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


def config_for_commands(manifest: manifest_reader.Manifest) -> base.Config:
    env = read_env(manifest.env_file)
    return base.Config(
        install_dir=manifest.install_dir,
        config_dir=manifest.config_dir,
        data_dir=manifest.data_dir,
        venv_dir=manifest.venv_dir,
        service_user=manifest.service_user or "patchtrack",
        proxy_url=env.get("HTTPS_PROXY") or env.get("HTTP_PROXY") or "",
        no_proxy=env.get("NO_PROXY") or base.DEFAULT_NO_PROXY,
        offline=manifest.installation_mode == "offline",
        wheelhouse=manifest.offline_wheelhouse,
    )


def probe_url(manifest: manifest_reader.Manifest) -> str:
    env = read_env(manifest.env_file)
    bind = env.get("PATCHTRACK_BIND_ADDRESS", "127.0.0.1")
    port = env.get("PATCHTRACK_GATEWAY_PORT", "8005")
    host = "127.0.0.1" if bind in ("0.0.0.0", "::") else bind
    tls = env.get("PATCHTRACK_TLS_ENABLED", "true").lower() not in (
        "0", "false", "no", "off"
    )
    return f"{'https' if tls else 'http'}://{host}:{port}"


def opener():
    context = base.ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = base.ssl.CERT_NONE
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=context),
    )


def get_json(open_url, url: str, timeout: float = 10.0):
    request = urllib.request.Request(
        url, method="GET", headers={"Accept": "application/json"}
    )
    with open_url.open(request, timeout=timeout) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


def installation_ready(url: str) -> Tuple[bool, str]:
    open_url = opener()
    try:
        status, body = get_json(open_url, url + "/readyz", timeout=8)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return False, str(exc)
    services = body.get("services", {})
    required = ("identity", "inventory", "compliance", "reporting")
    if status == 200 and body.get("status") == "ready" \
            and all(services.get(name) == "ok" for name in required):
        return True, "all four services are ready"
    return False, f"readyz returned {status} with {len(services)} service(s)"


def wait_for_ready(url: str, label: str) -> None:
    def ready() -> bool:
        return installation_ready(url)[0]

    base.wait_for(ready, timeout=READY_TIMEOUT, interval=5, label=label)


def version_key(version: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def validate_published_source_version(current: str) -> Optional[str]:
    if current in PUBLISHED_RELEASES:
        return None
    if current in WITHDRAWN_RELEASES:
        return (
            f"{current} was withdrawn and is not a published release; reinstall "
            f"a published release ({', '.join(PUBLISHED_RELEASES)}) and restore "
            "its database before upgrading"
        )
    return (
        f"{current} is not a published release; only "
        f"{', '.join(PUBLISHED_RELEASES)} may be upgraded from"
    )


def validate_upgrade_version(current: str, new: str) -> Optional[str]:
    if not new:
        return "a target version is required (--version or PATCHTRACK_UPGRADE_VERSION)"
    if not VERSION_RE.fullmatch(new):
        return "must start with a digit and contain only letters, digits, '.', '_' or '-'"
    if new in WITHDRAWN_RELEASES:
        return f"{new} was withdrawn and cannot be an upgrade target"
    if new == current:
        return f"the installation is already at {current}"
    current_key = version_key(current)
    new_key = version_key(new)
    if current_key and new_key:
        width = max(len(current_key), len(new_key))
        left = current_key + (0,) * (width - len(current_key))
        right = new_key + (0,) * (width - len(new_key))
        if right < left:
            return (
                f"{new} is older than {current}; downgrades require a database "
                "restore, not an upgrade"
            )
    return None


def installed_units(manifest: manifest_reader.Manifest) -> Dict[str, Path]:
    return {name: manifest.systemd_dir / name for name in manifest.units}


def owned_units(manifest: manifest_reader.Manifest) -> Dict[str, bool]:
    ownership: Dict[str, bool] = {}
    for name, path in installed_units(manifest).items():
        try:
            text = path.read_text()
        except OSError:
            ownership[name] = False
            continue
        ownership[name] = base.systemd_unit_is_installer_owned(
            text, manifest.install_dir
        )
    return ownership


def database_url(manifest: manifest_reader.Manifest) -> str:
    """The URL from the file-backed secret, or a plain `.env` fallback."""
    env = read_env(manifest.env_file)
    location = env.get("PATCHTRACK_DATABASE_URL_FILE")
    candidates = []
    if location:
        candidates.append(Path(location))
    candidates.append(manifest.secrets_dir / "database_url")
    for path in candidates:
        try:
            value = path.read_text().strip()
        except OSError:
            continue
        if value:
            return value
    plain = env.get("PATCHTRACK_DATABASE_URL", "").strip()
    if plain:
        return plain
    raise UpgradeError(
        "cannot read the database URL: no readable "
        f"{manifest.secrets_dir / 'database_url'} and no "
        "PATCHTRACK_DATABASE_URL in the environment file"
    )


def libpq_url(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def admin_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(libpq_url(url))
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, "/postgres", parsed.query, parsed.fragment)
    )


def run_stream(
    argv: Sequence[str],
    cwd: Path,
    *,
    stdout=None,
    stdin=None,
    env: Optional[dict] = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(arg) for arg in argv],
        cwd=str(cwd),
        stdin=stdin,
        stdout=stdout,
        stderr=subprocess.PIPE,
        env=env,
    )


def directory_size(path: Path) -> int:
    total = 0
    for root, directories, files in os.walk(path):
        directories[:] = [
            name for name in directories
            if name not in (".git", ".runtime", "__pycache__", ".pytest_cache")
        ]
        for name in files:
            try:
                total += (Path(root) / name).lstat().st_size
            except OSError:
                pass
    return total


def staging_paths(install_dir: Path, venv_dir: Path) -> Tuple[Path, Path, Path]:
    return (
        Path(str(install_dir) + ".upgrade-new"),
        Path(str(install_dir) + ".upgrade-old"),
        Path(str(venv_dir) + ".upgrade-old"),
    )


def replace_env_version(path: Path, version: str) -> None:
    """Atomically change PATCHTRACK_VERSION, preserving ownership and mode."""
    current = path.stat()
    text = path.read_text()
    pattern = re.compile(r"^PATCHTRACK_VERSION=.*$", re.MULTILINE)
    if pattern.search(text):
        updated = pattern.sub(f"PATCHTRACK_VERSION={version}", text)
    else:
        updated = text.rstrip("\n") + f"\nPATCHTRACK_VERSION={version}\n"
    fd, temporary = tempfile.mkstemp(prefix=".env.upgrade-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(updated)
        os.chmod(temporary, stat.S_IMODE(current.st_mode))
        os.chown(temporary, current.st_uid, current.st_gid)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def write_manifest(path: Path, data: dict) -> None:
    current = path.stat()
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=".install-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.chmod(temporary, stat.S_IMODE(current.st_mode))
        os.chown(temporary, current.st_uid, current.st_gid)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def managed_tree_entries(root: Path) -> Dict[str, Tuple[str, str]]:
    """Hash every file and record every symlink that an installation owns."""
    entries: Dict[str, Tuple[str, str]] = {}
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        directory = Path(dirpath)
        traversable = []
        for name in dirnames:
            path = directory / name
            if name in TREE_IGNORED_NAMES or (
                name.startswith(".env.") and name != ".env.example"
            ):
                continue
            if path.is_symlink():
                entries[str(path.relative_to(root))] = ("link", os.readlink(path))
            else:
                traversable.append(name)
        dirnames[:] = traversable
        for name in filenames:
            if name in TREE_IGNORED_NAMES or (
                name.startswith(".env.") and name != ".env.example"
            ):
                continue
            if name.endswith(TREE_IGNORED_SUFFIXES):
                continue
            path = directory / name
            relative = str(path.relative_to(root))
            if path.is_symlink():
                entries[relative] = ("link", os.readlink(path))
            else:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                entries[relative] = ("file", digest)
    return entries


def tree_differences(source: Path, installed: Path) -> List[str]:
    expected = managed_tree_entries(source)
    actual = managed_tree_entries(installed)
    problems = []
    for path in sorted(expected.keys() - actual.keys()):
        problems.append(f"missing from the installation: {path}")
    for path in sorted(actual.keys() - expected.keys()):
        problems.append(f"left over from an earlier release: {path}")
    for path in sorted(expected.keys() & actual.keys()):
        if expected[path] != actual[path]:
            problems.append(f"content differs: {path}")
    return problems


# ------------------------------------------------------------------ preflight

@dataclass
class Context:
    manifest: manifest_reader.Manifest
    data: dict
    current_version: str
    new_version: str
    source: Path
    backup_root: Path
    staging: Path
    previous: Path
    previous_venv: Path
    probe: str
    cfg: base.Config
    db_url: str


@dataclass
class RuntimeState:
    units_present: int
    services_ready: bool
    postgres_ready: bool
    install_size: int
    disk_free: int


def build_context(args: argparse.Namespace) -> Context:
    manifest = manifest_reader.load_manifest(
        base.clean_path(str(args.config_dir)) / "install.json"
    )
    try:
        data = json.loads(manifest.path.read_text())
    except (OSError, ValueError) as exc:
        raise UpgradeError(f"cannot read {manifest.path}: {exc}") from None
    source = base.clean_path(str(args.source_dir)).resolve()
    current = str(data.get("version") or manifest.version)
    new = args.version or os.environ.get("PATCHTRACK_UPGRADE_VERSION") or ""
    staging, previous, previous_venv = staging_paths(
        manifest.install_dir, manifest.venv_dir
    )
    backup_root = base.clean_path(str(args.backup_dir))
    if base.paths_overlap(backup_root, manifest.install_dir) or \
            base.paths_overlap(backup_root, manifest.config_dir) or \
            base.paths_overlap(backup_root, manifest.data_dir):
        raise UpgradeError(
            "the backup directory must not be inside the application, "
            "configuration or data directory"
        )
    return Context(
        manifest=manifest,
        data=data,
        current_version=current,
        new_version=new,
        source=source,
        backup_root=backup_root,
        staging=staging,
        previous=previous,
        previous_venv=previous_venv,
        probe=probe_url(manifest),
        cfg=config_for_commands(manifest),
        db_url=database_url(manifest),
    )


def inspect_installation(ctx: Context) -> RuntimeState:
    present = 0
    for path in installed_units(ctx.manifest).values():
        if path.exists() or path.is_symlink():
            present += 1
    postgres = base.run_command(
        ["systemctl", "is-active", "postgresql"], capture=True, check=False
    )
    version = base.run_command(
        ["psql", libpq_url(ctx.db_url), "-X", "-q", "-tAc", "SELECT 1"],
        capture=True, check=False,
    )
    return RuntimeState(
        units_present=present,
        services_ready=installation_ready(ctx.probe)[0],
        postgres_ready=(
            postgres.returncode == 0
            and postgres.stdout.strip() == "active"
            and version.returncode == 0
        ),
        install_size=directory_size(ctx.manifest.install_dir),
        disk_free=base.free_bytes(ctx.backup_root),
    )


def collect_preflight(ctx: Context) -> Tuple[List[base.Check], RuntimeState]:
    checks: List[base.Check] = []
    manifest = ctx.manifest

    checks.append(base.Check(
        "root privileges",
        os.geteuid() == 0,
        "running as root" if os.geteuid() == 0 else "rerun with sudo",
        remediation="Run the upgrade with sudo.",
    ))
    checks.append(base.Check("installation manifest", True, str(manifest.path)))
    checks.append(base.Check(
        "installation type", not manifest.package_managed,
        "RPM-managed installation; upgrade it with 'dnf upgrade patchtrack'"
        if manifest.package_managed else "installer-managed tree",
        remediation=(
            "The RPM package owns the application files, units and wheelhouse. "
            "Use dnf to upgrade them; then patchtrack-setup is not needed."
        ),
    ))

    for label, path in (
        ("application directory", manifest.install_dir),
        ("configuration directory", manifest.config_dir),
        ("data directory", manifest.data_dir),
        ("virtualenv directory", manifest.venv_dir),
    ):
        if path.is_symlink():
            checks.append(base.Check(label, False, f"{path} is a symbolic link"))
        elif not path.is_dir():
            checks.append(base.Check(label, False, f"{path} is not a directory"))
        else:
            checks.append(base.Check(label, True, str(path)))

    source_ok = (
        ctx.source != manifest.install_dir
        and (ctx.source / "services").is_dir()
        and (ctx.source / "deploy" / "requirements" / "requirements.lock.txt").is_file()
        and (ctx.source / "deploy" / "systemd" / "patchtrack@.service").is_file()
    )
    checks.append(base.Check(
        "new release directory", source_ok,
        str(ctx.source) if source_ok
        else "the directory this script runs from is not an unpacked PatchTrack release",
        remediation="Run upgrade.sh from the unpacked new release directory.",
    ))
    try:
        ctx.source.relative_to(manifest.install_dir)
        inside = True
    except ValueError:
        inside = False
    checks.append(base.Check(
        "source and target are separate", not inside,
        "the new release must not be inside the installed tree"
        if inside else "separate directories",
    ))

    source_problem = validate_published_source_version(ctx.current_version)
    checks.append(base.Check(
        "published source release", source_problem is None,
        f"{ctx.current_version} is published"
        if source_problem is None else source_problem,
        remediation="Reinstall a published release and restore its database before upgrading.",
    ))
    target_problem = validate_upgrade_version(ctx.current_version, ctx.new_version)
    checks.append(base.Check(
        "target version", target_problem is None,
        f"{ctx.current_version} → {ctx.new_version}"
        if target_problem is None else target_problem,
        remediation="Pass --version with a newer, published release number.",
    ))

    user = manifest.service_user or manifest_reader.infer_service_user(manifest)
    try:
        base.pwd.getpwnam(user)
        user_ok, user_detail = True, f"{user} exists"
    except (KeyError, TypeError):
        user_ok, user_detail = False, f"service account {user or '(none)'} does not exist"
    checks.append(base.Check("service account", user_ok, user_detail))

    python = base.find_python()
    checks.append(base.Check(
        "Python 3.10+", python is not None,
        python or "no suitable interpreter is installed",
        remediation=(
            "Install python3.12 and python3.12-pip, for example from the new "
            "release's offline bundle, before upgrading."
        ),
    ))
    if manifest.installation_mode == "offline":
        wheelhouse = manifest.offline_wheelhouse
        wheelhouse_ok = bool(
            wheelhouse and wheelhouse.is_dir()
            and any(wheelhouse.glob("*.whl"))
        )
        checks.append(base.Check(
            "offline wheelhouse", wheelhouse_ok,
            str(wheelhouse) if wheelhouse else "no wheelhouse recorded in install.json",
            remediation=(
                "Put the new release's wheels in the recorded wheelhouse "
                "before upgrading; the upgrade rebuilds the virtualenv offline."
            ),
        ))

    ownership = owned_units(manifest)
    unowned = [name for name, owned in ownership.items() if not owned]
    checks.append(base.Check(
        "installer-owned systemd units", not unowned,
        "every unit belongs to this installation"
        if not unowned else "not created by this installer: " + ", ".join(unowned),
        remediation="Restore the installer-owned units before upgrading.",
    ))
    for name in ("psql", "pg_dump", "pg_restore"):
        checks.append(base.Check(
            name, base.command_exists(name),
            "available" if base.command_exists(name) else "missing",
            remediation="Install the PostgreSQL client tools from the distribution.",
        ))
    try:
        maintenance = base.run_command(
            ["psql", admin_url(ctx.db_url), "-X", "-q", "-c", "SELECT 1"],
            capture=True, check=False,
        )
        maintenance_ok = maintenance.returncode == 0
        maintenance_detail = (
            "the maintenance connection answered" if maintenance_ok
            else (maintenance.stderr or maintenance.stdout or "").strip().splitlines()[-1]
        )
    except (IndexError, OSError):
        maintenance_ok, maintenance_detail = False, "the maintenance connection failed"
    checks.append(base.Check(
        "database maintenance access", maintenance_ok, maintenance_detail,
        remediation=(
            "The upgrade role needs CONNECT on the postgres database and "
            "CREATEDB so a failed migration can be rolled back."
        ),
    ))

    state = inspect_installation(ctx)
    checks.append(base.Check(
        "PostgreSQL reachable", state.postgres_ready,
        "running and accepting the application connection"
        if state.postgres_ready else "the database is not reachable",
        remediation="Start PostgreSQL and verify the bootstrap database URL.",
    ))
    checks.append(base.Check(
        "current installation is healthy", state.services_ready,
        "all four services are ready" if state.services_ready
        else "the running installation is not ready",
        remediation="Resolve the current installation's health before upgrading.",
    ))
    for label, path in (
        ("staging directory", ctx.staging),
        ("previous-tree directory", ctx.previous),
        ("previous-virtualenv directory", ctx.previous_venv),
    ):
        checks.append(base.Check(
            label,
            not path.exists() and not path.is_symlink(),
            str(path) if not path.exists() else f"{path} already exists; remove it after checking it",
        ))

    if manifest.env_file.is_symlink():
        checks.append(base.Check("environment file", False, "must be a regular file"))
    elif not manifest.env_file.is_file():
        checks.append(base.Check("environment file", False, f"{manifest.env_file} is missing"))
    else:
        checks.append(base.Check("environment file", True, str(manifest.env_file)))

    required = state.install_size * 2 + directory_size(manifest.venv_dir) + DISK_HEADROOM
    checks.append(base.Check(
        "free space for backup and staging", state.disk_free >= required,
        f"{state.disk_free / 1024 ** 3:.1f} GiB free, "
        f"{required / 1024 ** 3:.1f} GiB needed at {ctx.backup_root}",
        remediation="Free space under the backup directory.",
    ))
    return checks, state


# --------------------------------------------------------------------- backup

@dataclass
class Backup:
    root: Path
    app: Path
    config: Path
    database: Path
    metadata: Path


def create_backup(ctx: Context) -> Backup:
    stamp = _dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    root = ctx.backup_root / f"upgrade-{stamp}"
    if root.exists():
        raise UpgradeError(f"backup directory {root} already exists")
    root.mkdir(parents=True, mode=0o700)
    try:
        return _write_backup(ctx, root)
    except Exception:
        shutil.rmtree(str(root), ignore_errors=True)
        raise


def _write_backup(ctx: Context, root: Path) -> Backup:
    app = root / "app"
    config = root / "config"
    database = root / "database.dump"
    metadata = root / "upgrade.json"

    base.info(f"backing up the application tree to {app}")
    shutil.copytree(
        str(ctx.manifest.install_dir), str(app),
        symlinks=True, copy_function=shutil.copy2,
    )
    base.info(f"backing up the configuration to {config}")
    shutil.copytree(
        str(ctx.manifest.config_dir), str(config),
        symlinks=True, copy_function=shutil.copy2,
    )

    base.info("dumping the database")
    result = base.run_command(
        [
            "pg_dump", libpq_url(ctx.db_url),
            "--format=custom", "--no-owner", "--no-privileges",
            "--file", str(database),
        ],
        check=False, capture=True, env=base.command_environment(ctx.cfg),
    )
    if result.returncode != 0 or not database.is_file() or database.stat().st_size == 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise UpgradeError("database backup failed" + (f": {detail}" if detail else ""))

    metadata.write_text(json.dumps({
        "created_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "from_version": ctx.current_version,
        "to_version": ctx.new_version,
        "install_dir": str(ctx.manifest.install_dir),
        "config_dir": str(ctx.manifest.config_dir),
        "venv_dir": str(ctx.manifest.venv_dir),
    }, indent=2, sort_keys=True) + "\n")
    os.chmod(metadata, 0o600)
    base.info(f"backup complete: {root}")
    return Backup(root=root, app=app, config=config, database=database, metadata=metadata)


# -------------------------------------------------------------------- upgrade

class Upgrade:
    def __init__(self, ctx: Context, backup: Backup):
        self.ctx = ctx
        self.backup = backup
        self.swapped = False
        self.venv_swapped = False
        self.version_changed = False
        self.services_stopped = False
        self.db_touched = False
        self.previous_units: Dict[str, str] = {}
        self.failures: List[str] = []

    def stage(self) -> None:
        base.step("Staging the new application tree")
        if self.ctx.staging.exists() or self.ctx.staging.is_symlink():
            raise UpgradeError(f"{self.ctx.staging} already exists")
        staging_cfg = base.Config(
            install_dir=self.ctx.staging,
            config_dir=self.ctx.manifest.config_dir,
            service_user=self.ctx.manifest.service_user or "patchtrack",
            proxy_url=self.ctx.cfg.proxy_url,
            no_proxy=self.ctx.cfg.no_proxy,
        )
        base.copy_application(staging_cfg, self.ctx.source)
        user = self.ctx.manifest.service_user or "patchtrack"
        group = self.ctx.manifest.service_group or user
        base.run_command(
            ["chown", "-R", f"{user}:{group}", str(self.ctx.staging)]
        )
        os.symlink(
            str(self.ctx.manifest.env_file),
            str(self.ctx.staging / ".env"),
        )
        base.info(f"staged {self.ctx.source} in {self.ctx.staging}")

    def swap(self) -> None:
        base.step("Installing the new application tree")
        self.ctx.manifest.install_dir.rename(self.ctx.previous)
        self.swapped = True
        try:
            self.ctx.staging.rename(self.ctx.manifest.install_dir)
        except OSError:
            self.ctx.previous.rename(self.ctx.manifest.install_dir)
            self.swapped = False
            raise
        base.info(
            f"replaced {self.ctx.manifest.install_dir} "
            "(previous tree kept for rollback)"
        )

    def verify_tree_replaced(self) -> None:
        base.step("Verifying every installed file matches the new release")
        problems = tree_differences(self.ctx.source, self.ctx.manifest.install_dir)
        if problems:
            shown = "; ".join(problems[:5])
            if len(problems) > 5:
                shown += f"; and {len(problems) - 5} more"
            raise UpgradeError(
                "the installed tree does not match the new release: " + shown
            )
        count = len(managed_tree_entries(self.ctx.manifest.install_dir))
        base.info(f"all {count} release files match; no stale files remain")

    def refresh_units(self) -> None:
        base.step("Refreshing the installer-owned systemd units")
        cfg = self.ctx.cfg
        cfg.install_dir = self.ctx.manifest.install_dir
        cfg.config_dir = self.ctx.manifest.config_dir
        cfg.data_dir = self.ctx.manifest.data_dir
        cfg.venv_dir = self.ctx.manifest.venv_dir
        cfg.service_user = self.ctx.manifest.service_user or "patchtrack"
        desired_units = base.render_units(cfg)
        changed = 0
        for name, desired in desired_units.items():
            path = self.ctx.manifest.systemd_dir / name
            if name not in self.ctx.manifest.units:
                continue
            try:
                current = path.read_text()
            except OSError as exc:
                raise UpgradeError(f"cannot read {path}: {exc}") from None
            if not base.systemd_unit_is_installer_owned(
                current, self.ctx.manifest.install_dir
            ):
                raise UpgradeError(
                    f"{path} is not owned by this installation; refusing to replace it"
                )
            if current == desired:
                continue
            self.previous_units[name] = current
            temporary = path.with_name(path.name + ".upgrade-new")
            temporary.write_text(desired)
            os.chmod(temporary, 0o644)
            os.replace(temporary, path)
            changed += 1
        if changed:
            result = base.run_command(
                ["systemctl", "daemon-reload"], check=False, capture=True
            )
            if result.returncode != 0:
                raise UpgradeError(
                    "the units were replaced but daemon-reload failed: "
                    + (result.stderr or result.stdout or "").strip()
                )
        base.info(f"{changed} unit(s) updated; {len(desired_units) - changed} already current")

    def set_version(self) -> None:
        base.step(f"Updating the version to {self.ctx.new_version}")
        replace_env_version(self.ctx.manifest.env_file, self.ctx.new_version)
        self.version_changed = True
        base.info(f"PATCHTRACK_VERSION={self.ctx.new_version}")

    def rebuild_venv(self) -> None:
        base.step("Rebuilding the virtualenv")
        if self.ctx.previous_venv.exists() or self.ctx.previous_venv.is_symlink():
            raise UpgradeError(f"{self.ctx.previous_venv} already exists")
        self.ctx.manifest.venv_dir.rename(self.ctx.previous_venv)
        self.venv_swapped = True
        try:
            base.create_venv(self.ctx.cfg)
            base.install_requirements(
                self.ctx.cfg,
                offline=self.ctx.manifest.installation_mode == "offline",
                wheelhouse=self.ctx.manifest.offline_wheelhouse,
            )
        except Exception:
            if self.ctx.manifest.venv_dir.exists():
                base.remove_tree(self.ctx.manifest.venv_dir)
            self.ctx.previous_venv.rename(self.ctx.manifest.venv_dir)
            self.venv_swapped = False
            raise
        base.info("new runtime dependencies installed")

    def stop_services(self) -> None:
        base.step("Stopping the PatchTrack services")
        self.services_stopped = True
        units = [
            "patchtrack.service",
            "patchtrack.target",
            *[f"patchtrack@{name}.service" for name in APPLICATION_SERVICES],
            "patchtrack-backup.service",
        ]
        for unit in units:
            result = base.run_command(
                ["systemctl", "stop", unit], check=False, capture=True
            )
            detail = (result.stderr or result.stdout or "").lower()
            if result.returncode != 0 and not any(
                phrase in detail
                for phrase in ("not loaded", "not found", "does not exist", "no such file")
            ):
                raise UpgradeError(
                    f"could not stop {unit}: "
                    + (result.stderr or result.stdout or "").strip()
                )
        base.info("services stopped; PostgreSQL remains running")

    def migrate(self) -> None:
        base.step("Applying database migrations")
        self.db_touched = True
        result = base.run_command(
            ["systemctl", "restart", "patchtrack-migrate.service"],
            check=False, capture=True,
        )
        if result.returncode != 0:
            raise UpgradeError(
                "migrations failed: "
                + ((result.stderr or result.stdout or "").strip().splitlines()[-1:]
                   or ["unknown error"])[0]
            )
        active = base.run_command(
            ["systemctl", "is-active", "patchtrack-migrate.service"],
            check=False, capture=True,
        )
        if active.returncode != 0 or active.stdout.strip() != "active":
            raise UpgradeError("the migration unit did not report success")
        base.info("migrations applied")

    def start(self) -> None:
        base.step("Starting all services from the new release")
        result = base.run_command(
            ["systemctl", "start", "patchtrack.target"],
            check=False, capture=True,
        )
        if result.returncode != 0:
            raise UpgradeError(
                "could not start the upgraded services: "
                + (result.stderr or result.stdout or "").strip()
            )
        wait_for_ready(self.ctx.probe, "the upgraded services")
        base.info("all four services are ready from the new release")

    def record_manifest(self) -> None:
        base.step("Recording the upgraded version")
        data = dict(self.ctx.data)
        data["previous_version"] = self.ctx.current_version
        data["version"] = self.ctx.new_version
        data["upgraded_at"] = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
        data["verified"] = True
        write_manifest(self.ctx.manifest.path, data)
        base.info(f"install.json now records {self.ctx.new_version}")

    def verify(self) -> None:
        base.step("Verifying the upgrade")
        open_url = opener()
        status, health = get_json(open_url, self.ctx.probe + "/healthz")
        if status != 200 or health.get("status") != "ok":
            raise UpgradeError("the gateway health endpoint did not report ok")
        request = urllib.request.Request(self.ctx.probe + "/login", method="GET")
        with open_url.open(request, timeout=10) as response:
            if response.status != 200:
                raise UpgradeError("the sign-in page is not available")
        status, version = get_json(open_url, self.ctx.probe + "/api/version")
        if status != 200 or str(version.get("version")) != self.ctx.new_version:
            raise UpgradeError(
                "the running release is "
                f"{version.get('version')!r}, expected {self.ctx.new_version!r}"
            )
        base.info(
            "HTTPS, the four services, the sign-in page and the running "
            "version are verified"
        )

    def run(self) -> None:
        self.stage()
        self.swap()
        self.verify_tree_replaced()
        self.refresh_units()
        self.set_version()
        # Stop before the running processes lose the virtualenv they are
        # executing from; the package swap is not safe with live services.
        self.stop_services()
        self.rebuild_venv()
        self.migrate()
        self.start()
        self.verify()
        self.record_manifest()
        self.complete()

    def complete(self) -> None:
        for path, label in (
            (self.ctx.previous, "previous application tree"),
            (self.ctx.previous_venv, "previous virtualenv"),
        ):
            try:
                base.remove_tree(path)
            except (OSError, base.InstallerError) as exc:
                base.warn(f"could not remove the {label} {path}: {exc}")
            else:
                base.info(f"{label} removed (backup retained)")

    # -- rollback

    def _admin_psql(self, sql: str) -> subprocess.CompletedProcess:
        if self.ctx.manifest.database_local:
            return base.run_command(
                ["runuser", "-u", "postgres", "--", "psql", "-X", "-q",
                 "-v", "ON_ERROR_STOP=1", "-c", sql],
                check=False, capture=True,
            )
        return base.run_command(
            ["psql", admin_url(self.ctx.db_url), "-X", "-q",
             "-v", "ON_ERROR_STOP=1", "-c", sql],
            check=False, capture=True,
        )

    def rollback(self) -> bool:
        base.step("Restoring the previous installation")
        failures: List[str] = []

        if not (self.swapped or self.version_changed or self.services_stopped
                or self.db_touched or self.venv_swapped):
            try:
                base.remove_tree(self.ctx.staging)
            except (OSError, base.InstallerError) as exc:
                failures.append(f"could not remove the staging tree: {exc}")
            if failures:
                for failure in failures:
                    base.error(failure)
                return False
            base.info("No change had been made; the running version was left untouched.")
            return True

        for unit in (
            "patchtrack.service", "patchtrack.target",
            *[f"patchtrack@{name}.service" for name in APPLICATION_SERVICES],
            "patchtrack-backup.service",
        ):
            base.run_command(["systemctl", "stop", unit], check=False, capture=True)

        if self.version_changed:
            for name in (".env", "install.json"):
                source = self.backup.config / name
                target = self.ctx.manifest.config_dir / name
                try:
                    shutil.copy2(source, target)
                except OSError as exc:
                    failures.append(f"could not restore {name}: {exc}")
            base.info("restored .env and install.json")

        if self.previous_units:
            for name, text in self.previous_units.items():
                path = self.ctx.manifest.systemd_dir / name
                try:
                    temporary = path.with_name(path.name + ".upgrade-new")
                    temporary.write_text(text)
                    os.chmod(temporary, 0o644)
                    os.replace(temporary, path)
                except OSError as exc:
                    failures.append(f"could not restore {path}: {exc}")
            base.run_command(["systemctl", "daemon-reload"], check=False, capture=True)
            base.info("restored the previous systemd units")

        if self.swapped:
            try:
                base.remove_tree(self.ctx.manifest.install_dir)
                if self.ctx.previous.exists():
                    self.ctx.previous.rename(self.ctx.manifest.install_dir)
                else:
                    shutil.copytree(
                        str(self.backup.app), str(self.ctx.manifest.install_dir),
                        symlinks=True, copy_function=shutil.copy2,
                    )
                base.info("restored the previous application tree")
            except (OSError, base.InstallerError) as exc:
                failures.append(f"could not restore the application tree: {exc}")

        if self.venv_swapped:
            try:
                if self.ctx.manifest.venv_dir.exists():
                    base.remove_tree(self.ctx.manifest.venv_dir)
                if self.ctx.previous_venv.exists():
                    self.ctx.previous_venv.rename(self.ctx.manifest.venv_dir)
                base.info("restored the previous virtualenv")
            except (OSError, base.InstallerError) as exc:
                failures.append(f"could not restore the virtualenv: {exc}")

        try:
            base.remove_tree(self.ctx.staging)
        except (OSError, base.InstallerError):
            pass

        if self.db_touched:
            self._restore_database(failures)

        if self.services_stopped or self.db_touched or self.swapped:
            result = base.run_command(
                ["systemctl", "start", "patchtrack.target"],
                check=False, capture=True,
            )
            if result.returncode != 0:
                failures.append(
                    "could not start the restored services: "
                    + (result.stderr or result.stdout or "").strip()
                )
            else:
                try:
                    wait_for_ready(self.ctx.probe, "the restored services")
                    base.info("the previous version is running and ready")
                except base.InstallerError as exc:
                    failures.append(str(exc))

        self.failures.extend(failures)
        if failures:
            base.error("Rollback could not restore everything:")
            for failure in failures:
                print(f"    - {failure}", file=sys.stderr)
            return False
        base.info("Rollback completed; the previous version is running.")
        return True

    def _restore_database(self, failures: List[str]) -> None:
        base.info("recreating the database from the pre-upgrade dump")
        db_name = self.ctx.manifest.database_name
        role = self.ctx.manifest.database_role
        if not db_name or not role:
            failures.append(
                "the manifest does not record the local database name and role"
            )
            return
        self._admin_psql(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE datname = '{db_name}' AND pid <> pg_backend_pid()"
        )
        failed_name = (
            f"{db_name}_failed_upgrade_"
            + _dt.datetime.now().strftime("%Y%m%d%H%M%S")
        )
        rename = self._admin_psql(f'ALTER DATABASE "{db_name}" RENAME TO "{failed_name}"')
        if rename.returncode != 0:
            failures.append(
                "could not rename the failed database aside: "
                + (rename.stderr or rename.stdout or "").strip()
            )
            return
        created = self._admin_psql(f'CREATE DATABASE "{db_name}" OWNER "{role}"')
        if created.returncode != 0:
            self._admin_psql(f'ALTER DATABASE "{failed_name}" RENAME TO "{db_name}"')
            failures.append(
                "could not recreate the database: "
                + (created.stderr or created.stdout or "").strip()
            )
            return
        result = base.run_command(
            [
                "pg_restore", "--dbname", libpq_url(self.ctx.db_url),
                "--no-owner", "--no-privileges", "--single-transaction",
                str(self.backup.database),
            ],
            check=False, capture=True, env=base.command_environment(self.ctx.cfg),
        )
        if result.returncode != 0:
            failures.append(
                "database restore failed; restore "
                f"{self.backup.database} manually (the failed database is "
                f"kept as {failed_name}): "
                + (result.stderr or result.stdout or "").strip()
            )
            return
        base.info(
            "database restored from the pre-upgrade dump; the failed database "
            f"is kept as {failed_name}"
        )


# ------------------------------------------------------------------------ flow

def summary(ctx: Context, state: RuntimeState) -> None:
    print()
    print(base.colour("Upgrade summary", "1;1"))
    print(f"    From version          : {ctx.current_version}")
    print(f"    To version            : {ctx.new_version}")
    print(f"    New release           : {ctx.source}")
    print(f"    Application directory : {ctx.manifest.install_dir}")
    print(f"    Configuration         : {ctx.manifest.config_dir}")
    print(f"    Virtualenv            : {ctx.manifest.venv_dir}")
    print(f"    Runtime               : native (systemd)")
    print(f"    Backup                : {ctx.backup_root}")
    print("    Services will restart; a short interruption is expected.")
    print("    On failure the previous tree, virtualenv, .env, manifest, units "
          "and database are restored.")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="upgrade.sh",
        description=(
            "Guided native PatchTrack upgrade: preflight, backup, staged "
            "replacement, migrations, verification and automatic rollback."
        ),
    )
    parser.add_argument(
        "--version", default=None,
        help=(
            "target version, e.g. 3.1.0 (default: PATCHTRACK_UPGRADE_VERSION, "
            "then PATCHTRACK_VERSION)"
        ),
    )
    parser.add_argument(
        "--check", action="store_true",
        help="run the prechecks and print the plan without changing anything",
    )
    parser.add_argument(
        "--yes", action="store_true",
        help="non-interactive; do not ask for confirmation",
    )
    parser.add_argument(
        "--config-dir", default=str(base.DEFAULT_CONFIG_DIR),
        help="configuration directory containing install.json (default: /etc/patchtrack)",
    )
    parser.add_argument(
        "--source-dir", default=str(base.REPO_ROOT),
        help="unpacked new release directory (default: this script's directory)",
    )
    parser.add_argument(
        "--backup-dir", default=str(DEFAULT_BACKUP_ROOT),
        help=f"where to keep the pre-upgrade backup (default: {DEFAULT_BACKUP_ROOT})",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if not args.version:
        args.version = (
            os.environ.get("PATCHTRACK_UPGRADE_VERSION")
            or os.environ.get("PATCHTRACK_VERSION", "")
        )

    try:
        ctx = build_context(args)
    except (UpgradeError, manifest_reader.UninstallError) as exc:
        base.error(str(exc))
        return 1

    checks, state = collect_preflight(ctx)
    print(base.colour("PatchTrack upgrade prechecks", "1;1"))
    failures, warnings = base.print_checks(checks)
    if failures:
        print()
        base.error(f"{failures} required precheck(s) failed; nothing has been changed.")
        return 1

    summary(ctx, state)
    if args.check:
        print()
        if warnings:
            base.warn(f"{warnings} warning(s); review the notes above.")
        else:
            base.info("All required prechecks passed; nothing has been changed.")
        return 0

    if not args.yes:
        try:
            if not _ask_yes_no("Proceed with the upgrade?", False):
                base.info("Upgrade cancelled; nothing has been changed.")
                return 0
        except UserCancelled as exc:
            base.error(str(exc))
            return 2

    try:
        backup = create_backup(ctx)
    except (UpgradeError, OSError) as exc:
        base.error(str(exc))
        base.info("Nothing has been changed.")
        return 1

    upgrade = Upgrade(ctx, backup)

    def _terminate(signum, frame):  # noqa: ANN001
        raise KeyboardInterrupt

    old_term = base.signal.signal(base.signal.SIGTERM, _terminate)
    try:
        upgrade.run()
    except KeyboardInterrupt:
        print()
        base.error("Upgrade interrupted.")
        upgrade.rollback()
        return 130
    except (UpgradeError, base.InstallerError, OSError) as exc:
        print()
        base.error(str(exc))
        upgrade.rollback()
        return 1
    except Exception as exc:  # noqa: BLE001 - any failure must trigger rollback
        print()
        base.error(f"unexpected upgrade failure: {exc}")
        upgrade.rollback()
        return 1
    finally:
        base.signal.signal(base.signal.SIGTERM, old_term)

    print()
    print(base.colour("Upgrade complete.", "1;32"))
    print(f"    Version: {ctx.current_version} → {ctx.new_version}")
    print(f"    Backup:  {backup.root}")
    print("    The previous tree and virtualenv were removed; the backup is retained.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
