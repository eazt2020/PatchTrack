#!/usr/bin/env python3
"""Guided PatchTrack installer for RHEL 9 / Rocky 9 (native deployment).

PatchTrack runs as five small FastAPI services on one host around a local
PostgreSQL cluster. There is no container runtime and no Compose project:

1. preflight checks the host, the target paths, the ports, PostgreSQL, Python
   and every dependency before anything is changed;
2. the installer installs missing distribution packages, initialises and
   starts PostgreSQL, creates the database role and database, creates the
   service account, installs the application into a virtualenv and writes the
   systemd units;
3. it starts the services, applies migrations and verifies the result end to
   end (HTTPS, every service, the database and the first administrator);
4. if any step fails it reverses exactly the actions it recorded, newest
   first. A target directory that already holds a deployment is refused rather
   than overwritten, and a rollback never removes a directory that existed
   before the installer ran.

Nothing in this file prints a generated secret. The administrator password is
read without echo, used once for the bootstrap request and never written to
disk or to the command line.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import getpass
import grp
import json
import os
import pwd
import re
import secrets
import shlex
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_VERSION = "3.1.0"
DEFAULT_INSTALL_DIR = Path("/opt/patchtrack")
DEFAULT_CONFIG_DIR = Path("/etc/patchtrack")
DEFAULT_DATA_DIR = Path("/var/lib/patchtrack")
DEFAULT_VENV_DIR = Path("/opt/patchtrack-venv")
DEFAULT_SERVICE_USER = "patchtrack"
DEFAULT_BIND = "0.0.0.0"
DEFAULT_GATEWAY_PORT = 8005
BACKEND_PORTS = {
    "identity": 8001,
    "inventory": 8002,
    "compliance": 8003,
    "reporting": 8004,
}
SERVICES = ("identity", "inventory", "compliance", "reporting", "gateway")
SAMPLE_DATA_ASSETS = 100
SAMPLE_DATA_YEARS = 5
MAX_SAMPLE_ASSETS = 10_000
MAX_SAMPLE_YEARS = 10
MIN_PASSWORD = 12
MAX_PASSWORD = 512
DEFAULT_DB_NAME = "patchtrack"
DEFAULT_DB_ROLE = "patchtrack"
DEFAULT_NO_PROXY = "localhost,127.0.0.1,::1"
SYSTEMD_DIR = Path("/etc/systemd/system")
SYSTEMD_UNIT_NAMES = (
    "patchtrack.service",
    "patchtrack.target",
    "patchtrack@.service",
    "patchtrack-migrate.service",
    "patchtrack-backup.service",
)
SYSTEMD_UNIT_MARKER = "Managed by the PatchTrack guided installer"
PGDATA = Path("/var/lib/pgsql/data")
PG_HBA = PGDATA / "pg_hba.conf"
PG_HBA_MARKER = "# BEGIN PATCHTRACK MANAGED"

# Directories the installer must never remove as a whole, even if a malformed
# rollback record somehow names one of them.
PROTECTED_PATHS = {
    Path("/"), Path("/bin"), Path("/boot"), Path("/dev"), Path("/etc"),
    Path("/home"), Path("/lib"), Path("/lib64"), Path("/media"), Path("/mnt"),
    Path("/opt"), Path("/proc"), Path("/root"), Path("/run"), Path("/sbin"),
    Path("/srv"), Path("/sys"), Path("/tmp"), Path("/usr"), Path("/var"),
    Path("/var/lib"), Path("/var/log"), Path("/var/tmp"),
}


class InstallerError(RuntimeError):
    """A failure that should stop the installation and roll it back."""


class UserCancelled(InstallerError):
    """The operator chose not to continue."""


# --------------------------------------------------------------------------- UI

_STEP = 0


def _tty() -> bool:
    return sys.stdout.isatty()


def colour(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _tty() else text


def step(title: str) -> None:
    global _STEP
    _STEP += 1
    print()
    print(colour(f"[{_STEP}] {title}", "1;36"))


def info(message: str) -> None:
    print(f"    {message}")


def warn(message: str) -> None:
    print(colour(f"  ! {message}", "1;33"))


def error(message: str) -> None:
    print(colour(f"  x {message}", "1;31"), file=sys.stderr)


def run_command(
    args: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    capture: bool = False,
    check: bool = True,
    env: Optional[dict] = None,
) -> subprocess.CompletedProcess:
    """Run a command without a shell and with a predictable failure mode."""
    printable = shlex.join([str(a) for a in args])
    if not capture:
        info(printable)
    result = subprocess.run(
        [str(a) for a in args],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=capture,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise InstallerError(
            f"command failed ({result.returncode}): {printable}"
            + (f": {detail[-1]}" if detail else "")
        )
    return result


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def command_version(args: Sequence[str], pattern: str) -> Optional[str]:
    try:
        result = subprocess.run(
            [str(a) for a in args], capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    match = re.search(pattern, result.stdout + result.stderr)
    return match.group(1) if match else None


# --------------------------------------------------------------- validation

def _path_error(value: str) -> Optional[str]:
    if not value:
        return "a path is required"
    path = Path(value)
    if not path.is_absolute():
        return "use an absolute path"
    if ".." in path.parts:
        return "the path must not contain '..'"
    return None


def clean_path(value: str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(value)))


def validate_install_path(value: str, label: str = "path") -> Optional[str]:
    problem = _path_error(value)
    if problem:
        return problem
    path = clean_path(value)
    for protected in PROTECTED_PATHS:
        if path == protected:
            return f"{label} must not be {protected}"
    source = REPO_ROOT.resolve()
    try:
        path.resolve().relative_to(source)
        return f"{label} must not be inside the source directory"
    except ValueError:
        pass
    try:
        source.relative_to(path.resolve())
        return f"{label} must not contain the source directory"
    except ValueError:
        pass
    return None


def paths_overlap(first: Path, second: Path) -> bool:
    try:
        first.resolve().relative_to(second.resolve())
        return True
    except ValueError:
        pass
    try:
        second.resolve().relative_to(first.resolve())
        return True
    except ValueError:
        return False


def validate_bind(value: str) -> Optional[str]:
    if not value:
        return "a bind address is required"
    try:
        socket.inet_aton(value)
    except OSError:
        return "use an IPv4 address such as 0.0.0.0 or 127.0.0.1"
    return None


def validate_port(value: str) -> Optional[str]:
    try:
        port = int(value, 10)
    except (TypeError, ValueError):
        return "use a number between 1 and 65535"
    if not 1 <= port <= 65535:
        return "use a number between 1 and 65535"
    return None


def validate_hostname(value: str) -> Optional[str]:
    if not value:
        return None
    if len(value) > 253:
        return "the hostname is too long"
    if re.fullmatch(r"[0-9.]+", value):
        try:
            socket.inet_aton(value)
        except OSError:
            return "use a valid IPv4 address or DNS name"
        return None
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", value):
        return "use a DNS name without spaces, underscores or a trailing dot"
    return None


def validate_service_user(value: str) -> Optional[str]:
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", value or ""):
        return "use a lowercase account name (letters, digits, _ and -)"
    if value in ("root", "postgres", "nobody"):
        return "choose an account other than a system account"
    return None


def validate_admin_username(value: str) -> Optional[str]:
    if not re.fullmatch(r"[A-Za-z0-9._-]{3,150}", value or ""):
        return "use 3-150 characters: letters, digits, dot, underscore or hyphen"
    return None


def validate_email(value: str) -> Optional[str]:
    if not value:
        return None
    if len(value) > 320 or value.count("@") != 1:
        return "use a valid email address, or leave it blank"
    local, domain = value.split("@", 1)
    if not local or not domain or " " in value:
        return "use a valid email address, or leave it blank"
    # pydantic's EmailStr refuses these reserved TLDs. Match the last label,
    # not the whole suffix: `corp.example` is a normal internal domain.
    if domain.lower().rstrip(".").rsplit(".", 1)[-1] in (
        "arpa", "invalid", "local", "localhost", "onion", "test",
    ):
        return "use a domain the identity service will accept"
    if not re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", domain):
        return "use a domain with a public-looking suffix"
    return None


def validate_proxy(value: str) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return "use an http:// or https:// URL"
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "use an http:// or https:// URL"
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return "the proxy URL must not have a path, query or fragment"
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        return "the proxy port must be between 1 and 65535"
    if any(character.isspace() for character in value) or any(
        character in value for character in ('"', "'", "\\")
    ):
        return "the proxy URL contains characters the environment file cannot hold"
    return None


def validate_no_proxy(value: str) -> Optional[str]:
    if not value:
        return None
    for entry in value.split(","):
        if not entry or any(character.isspace() for character in entry):
            return "use a comma-separated list without spaces or empty entries"
    return None


def libpq_url(value: str) -> str:
    """The same URL with psql's driver-free scheme."""
    return value.replace("postgresql+psycopg://", "postgresql://", 1)


def validate_database_url(value: str) -> Optional[str]:
    if not value:
        return None
    if not value.startswith("postgresql+psycopg://"):
        return "use a postgresql+psycopg:// URL"
    if any(character.isspace() for character in value):
        return "the database URL must not contain whitespace"
    try:
        parsed = urllib.parse.urlsplit(value.replace("postgresql+psycopg://", "postgresql://", 1))
    except ValueError:
        return "the database URL is not valid"
    if not parsed.path or parsed.path == "/":
        return "the database URL must name a database"
    return None


def validate_identifier(value: str, label: str) -> Optional[str]:
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", value or ""):
        return f"{label} must start with a letter or underscore and use lowercase letters, digits and _"
    return None


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def validate_sample_assets(value: str) -> Optional[str]:
    try:
        number = int(value, 10)
    except (TypeError, ValueError):
        return "use a whole number"
    if not 1 <= number <= MAX_SAMPLE_ASSETS:
        return f"use a number between 1 and {MAX_SAMPLE_ASSETS}"
    return None


def validate_sample_years(value: str) -> Optional[str]:
    try:
        number = int(value, 10)
    except (TypeError, ValueError):
        return "use a whole number"
    if not 1 <= number <= MAX_SAMPLE_YEARS:
        return f"use a number between 1 and {MAX_SAMPLE_YEARS}"
    return None


# --------------------------------------------------------------- system facts

def os_release() -> Dict[str, str]:
    values: Dict[str, str] = {}
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key] = value.strip().strip('"')
    except OSError:
        pass
    return values


def selinux_enforcing() -> Optional[bool]:
    if not command_exists("getenforce"):
        return None
    result = subprocess.run(["getenforce"], capture_output=True, text=True, check=False)
    return result.stdout.strip().lower() == "enforcing"


def memory_bytes() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def free_bytes(path: Path) -> int:
    try:
        return shutil.disk_usage(str(nearest_existing(path))).free
    except OSError:
        return 0


def port_available(bind: str, port: int) -> Tuple[bool, str]:
    family = socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind, port))
    except OSError as exc:
        return False, f"{bind}:{port} is not available ({exc.strerror})"
    finally:
        sock.close()
    return True, f"{bind}:{port} is available"


def directory_state(path: Path) -> Tuple[bool, bool]:
    """(exists, empty) for a path that must be new or empty."""
    if path.is_symlink():
        return True, False
    if not path.exists():
        return False, True
    if not path.is_dir():
        return True, False
    try:
        return True, not any(path.iterdir())
    except OSError:
        return True, False


# ------------------------------------------------------------------- checks

@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True
    warning: bool = False
    remediation: str = ""


def target_path_checks(cfg: "Config") -> List[Check]:
    checks: List[Check] = []
    for label, path in (
        ("application directory", cfg.install_dir),
        ("configuration directory", cfg.config_dir),
        ("data directory", cfg.data_dir),
        ("virtualenv directory", cfg.venv_dir),
    ):
        exists, empty = directory_state(path)
        if cfg.rpm_mode and label == "application directory":
            checks.append(Check(
                label, exists and path.is_dir(),
                str(path) if exists and path.is_dir()
                else f"{path} is missing; install the PatchTrack RPM first",
                remediation="Install the patchtrack RPM and rerun patchtrack-setup.",
            ))
            continue
        if cfg.rpm_mode and label == "virtualenv directory":
            # RPM %post creates it; setup reuses it and refreshes packages.
            checks.append(Check(label, True, str(path)))
            continue
        if exists and not empty:
            detail = f"{path} exists and is not empty"
            remediation = (
                f"Choose another path, or remove {path} after confirming it "
                "does not hold data you need."
            )
            checks.append(Check(label, False, detail, remediation=remediation))
        elif path.is_symlink():
            checks.append(Check(
                label, False, f"{path} is a symbolic link",
                remediation="Use a real directory; the installer refuses symlinked targets.",
            ))
        else:
            checks.append(Check(label, True, str(path)))
    if paths_overlap(cfg.install_dir, cfg.config_dir):
        checks.append(Check(
            "separate directories", False,
            "the application and configuration directories overlap",
            remediation="Use two separate directories.",
        ))
    if paths_overlap(cfg.data_dir, cfg.install_dir):
        checks.append(Check(
            "data directory", False,
            "the data directory must not overlap the application directory",
            remediation="Keep reports and backups outside the release tree.",
        ))
    for label, path in (
        ("wheelhouse", cfg.wheelhouse),
        ("offline RPM directory", cfg.rpm_dir),
    ):
        if path and paths_overlap(path, cfg.install_dir):
            checks.append(Check(
                label, False,
                f"the {label} must not overlap the install directory",
            ))
    return checks


LOCAL_RPM_REQUIREMENTS = (
    ("Python 3.12", r"^python3\.12-"),
    ("pip for Python 3.12", r"^python3\.12-pip-"),
    ("PostgreSQL server", r"^postgresql-server-"),
    ("PostgreSQL client", r"^postgresql-\d"),
    ("PostgreSQL contrib", r"^postgresql-contrib-"),
    ("timezone data", r"^tzdata-"),
    ("CA certificates", r"^ca-certificates-"),
)

BASE_PACKAGES = (
    "tzdata",
    "ca-certificates",
)


def local_rpm_checks(cfg: "Config") -> List[Check]:
    """Verify a self-contained RPM directory without touching any repository."""
    if cfg.rpm_dir is None:
        return []
    if not cfg.rpm_dir.is_dir():
        return [Check(
            "offline RPM directory", False, f"{cfg.rpm_dir} is not a directory",
            remediation="Copy the rpms/ directory from the offline bundle here.",
        )]
    names = sorted(path.name for path in cfg.rpm_dir.glob("*.rpm"))
    checks = [Check(
        "offline RPM directory", bool(names),
        f"{len(names)} RPM(s) in {cfg.rpm_dir}" if names
        else f"no .rpm files in {cfg.rpm_dir}",
        remediation="Copy the rpms/ directory from the offline bundle here.",
    )]
    for label, pattern in LOCAL_RPM_REQUIREMENTS:
        present = any(re.search(pattern, name) for name in names)
        checks.append(Check(
            f"offline RPM: {label}", present,
            "present" if present else f"no RPM matching {pattern}",
            remediation=(
                "Rebuild the bundle with scripts/build-offline-bundle.sh; it "
                "downloads this package and its dependencies."
            ),
        ))
    return checks


def dnf_repository_check(cfg: "Config") -> Check:
    """Best-effort check that the configured dnf source can supply the RPMs."""
    try:
        result = subprocess.run(
            [
                "dnf", "-q", "list", "--available",
                "python3.12", "postgresql-server", "postgresql",
                "postgresql-contrib",
            ],
            capture_output=True, text=True, check=False, timeout=90,
            env=command_environment(cfg),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check(
            "offline RPM source", False, f"dnf could not be queried: {exc}",
            required=False, warning=True,
            remediation=(
                "Configure the Satellite or local dnf repositories, or pass "
                "--rpm-dir with the bundle's rpms/ directory."
            ),
        )
    ok = result.returncode == 0 and bool(result.stdout.strip())
    return Check(
        "offline RPM source", ok,
        "the configured dnf source lists the required packages" if ok
        else "the configured dnf source did not list the required packages",
        required=False, warning=not ok,
        remediation=(
            "Configure the Satellite or local dnf repositories, or pass "
            "--rpm-dir with the bundle's rpms/ directory."
        ),
    )


def unit_paths() -> Dict[str, Path]:
    return {name: SYSTEMD_DIR / name for name in SYSTEMD_UNIT_NAMES}


def collect_preflight(cfg: "Config") -> List[Check]:
    checks: List[Check] = [Check(
        "root privileges", os.geteuid() == 0,
        "running as root" if os.geteuid() == 0 else "rerun with sudo",
        remediation="Run the installer with sudo.",
    )]

    release = os_release()
    distro = release.get("ID", "")
    version = release.get("VERSION_ID", "")
    supported = (
        distro in ("rhel", "rocky", "almalinux", "centos")
        and version.startswith("9")
    )
    checks.append(Check(
        "operating system", supported or cfg.allow_unsupported_os,
        f"{release.get('PRETTY_NAME', 'unknown')} "
        + ("is supported" if supported else "is not RHEL/Rocky 9"),
        remediation=(
            "Install on RHEL 9 or Rocky 9, or pass --allow-unsupported-os "
            "after reviewing the differences."
        ),
    ))
    machine = os.uname().machine
    checks.append(Check(
        "architecture", machine in ("x86_64", "aarch64"),
        machine,
        remediation="Use an x86_64 or aarch64 host.",
    ))
    checks.append(Check(
        "systemd", command_exists("systemctl") and Path("/run/systemd/system").is_dir(),
        "systemctl is available" if command_exists("systemctl") else "systemctl is missing",
        remediation="Boot the host with systemd; PatchTrack is managed by systemd units.",
    ))
    checks.append(Check(
        "dnf", command_exists("dnf"),
        "dnf is available" if command_exists("dnf") else "dnf is missing",
        remediation="Use a RHEL/Rocky host with dnf, or install the dependencies manually.",
    ))

    python = find_python()
    postgres_missing = not (
        command_exists("psql") and command_exists("pg_dump") and command_exists("pg_restore")
    )
    checks.append(Check(
        "Python 3.10+", python is not None or command_exists("dnf"),
        python or "will be installed with dnf" if python is None else python,
        remediation="Install python3.12, or allow dnf to install it.",
    ))
    checks.append(Check(
        "PostgreSQL client and server",
        not postgres_missing or command_exists("dnf"),
        "psql, pg_dump and pg_restore are installed"
        if not postgres_missing else "will be installed with dnf",
        remediation="Install postgresql-server and postgresql from the distribution.",
    ))
    checks.append(Check(
        "PostgreSQL data directory", True,
        str(PGDATA) if PGDATA.exists() else "will be initialised by the installer",
        required=False,
    ))

    for label, port in (("gateway", cfg.gateway_port), *BACKEND_PORTS.items()):
        bind = cfg.bind_address if label == "gateway" else "127.0.0.1"
        ok, detail = port_available(bind, port)
        checks.append(Check(
            f"{label} port", ok, detail,
            remediation="Stop the process using the port, or choose another gateway port.",
        ))

    checks.extend(target_path_checks(cfg))

    existing_units: List[str] = []
    for name, path in unit_paths().items():
        if path.exists() or path.is_symlink():
            try:
                text = path.read_text()
            except OSError:
                text = ""
            if SYSTEMD_UNIT_MARKER not in text:
                existing_units.append(str(path))
            else:
                existing_units.append(str(path))
    checks.append(Check(
        "systemd unit files", not existing_units,
        "no PatchTrack unit files are installed"
        if not existing_units else "already present: " + ", ".join(existing_units),
        remediation=(
            "Uninstall the existing PatchTrack deployment first, or inspect "
            "the units and remove them deliberately."
        ),
    ))

    memory = memory_bytes()
    required_memory = cfg.min_memory_gb * 1024 ** 3
    checks.append(Check(
        "memory", memory >= required_memory,
        f"{memory / 1024 ** 3:.1f} GiB" if memory else "unknown",
        remediation=f"Allocate at least {cfg.min_memory_gb} GiB.",
    ))
    disk = free_bytes(cfg.install_dir)
    required_disk = cfg.min_disk_gb * 1024 ** 3
    checks.append(Check(
        "free disk space", disk >= required_disk,
        f"{disk / 1024 ** 3:.1f} GiB free at {nearest_existing(cfg.install_dir)}",
        remediation=f"Free at least {cfg.min_disk_gb} GiB.",
    ))

    enforcing = selinux_enforcing()
    if enforcing is None:
        checks.append(Check(
            "SELinux", True, "SELinux tools are not installed", required=False,
        ))
    else:
        checks.append(Check(
            "SELinux", enforcing or cfg.allow_permissive,
            "enforcing" if enforcing else "not enforcing",
            remediation=(
                "Set SELinux to enforcing, or pass --allow-permissive for a "
                "documented exception."
            ),
        ))

    if command_exists("psql") and cfg.database_url:
        result = subprocess.run(
            ["psql", cfg.database_url.replace("postgresql+psycopg://", "postgresql://", 1),
             "-X", "-q", "-c", "SELECT 1"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        checks.append(Check(
            "database connection", result.returncode == 0,
            "the supplied database URL answered"
            if result.returncode == 0
            else (result.stderr or result.stdout or "connection failed").strip().splitlines()[-1],
            remediation="Check the database URL, network access and server certificate.",
        ))
    elif cfg.database_url:
        checks.append(Check(
            "database connection", True,
            "psql is not installed yet; the connection is checked after package installation",
            required=False,
        ))

    if cfg.offline:
        checks.append(Check("offline mode", True, "network checks skipped"))
        if not cfg.wheelhouse:
            checks.append(Check(
                "wheelhouse", False,
                "--offline needs --wheelhouse with the Python wheels",
                remediation=(
                    "Build the bundle with scripts/build-offline-bundle.sh, or "
                    "copy its wheels/ directory here."
                ),
            ))
        else:
            checks.append(Check(
                "wheelhouse", cfg.wheelhouse.is_dir() and any(cfg.wheelhouse.glob("*.whl")),
                str(cfg.wheelhouse),
                remediation=(
                    "Copy the wheels/ directory from the offline bundle here. "
                    "Satellite supplies RPMs, not Python wheels."
                ),
            ))
        checks.extend(local_rpm_checks(cfg))
        if cfg.rpm_dir is None and not cfg.rpm_mode:
            # An RPM install satisfied its dependencies through dnf already;
            # patchtrack-setup must not query repositories again.
            checks.append(dnf_repository_check(cfg))
    else:
        for label, url in (
            ("Python package index", "https://pypi.org/simple/"),
            ("distribution package repositories", "https://cdn.redhat.com/"),
        ):
            reachable = network_reachable(url, cfg.proxy_url)
            checks.append(Check(
                label, reachable, "reachable" if reachable else "not reachable",
                required=False, warning=not reachable,
                remediation=(
                    "Use --offline with --wheelhouse and a configured local dnf "
                    "repository, or arrange HTTPS access (and a proxy if needed)."
                ),
            ))

    if command_exists("firewall-cmd"):
        active = subprocess.run(
            ["firewall-cmd", "--state"], capture_output=True, text=True, check=False
        ).stdout.strip() == "running"
        if active:
            opened = subprocess.run(
                ["firewall-cmd", "--query-port", f"{cfg.gateway_port}/tcp"],
                capture_output=True, text=True, check=False,
            ).returncode == 0
            checks.append(Check(
                "firewall", opened or cfg.bind_address == "127.0.0.1",
                f"port {cfg.gateway_port}/tcp "
                + ("is open" if opened else "is not open"),
                required=False, warning=not opened and cfg.bind_address != "127.0.0.1",
                remediation=(
                    f"Open it with: firewall-cmd --permanent --add-port="
                    f"{cfg.gateway_port}/tcp && firewall-cmd --reload"
                ),
            ))
    return checks


def network_reachable(url: str, proxy_url: str = "") -> bool:
    if not url:
        return False
    handlers = [urllib.request.ProxyHandler({})]
    if proxy_url:
        handlers = [urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})]
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, method="HEAD")
    try:
        with opener.open(request, timeout=5):
            return True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def print_checks(checks: Iterable[Check]) -> Tuple[int, int]:
    failures = 0
    warnings = 0
    for check in checks:
        if check.ok and not check.warning:
            marker = colour("OK", "1;32")
        elif check.warning:
            marker = colour("WARN", "1;33")
            warnings += 1
        else:
            marker = colour("FAIL", "1;31")
            if check.required:
                failures += 1
            else:
                warnings += 1
        print(f"  [{marker}] {check.name}: {check.detail}")
        if not check.ok and check.remediation:
            print(f"          how to fix: {check.remediation}")
        elif check.warning and check.remediation:
            print(f"          note: {check.remediation}")
    return failures, warnings


def display_proxy(value: str) -> str:
    if not value:
        return "direct access"
    parsed = urllib.parse.urlsplit(value)
    if parsed.username:
        netloc = parsed.hostname or ""
        if parsed.port:
            netloc += f":{parsed.port}"
        return f"{parsed.scheme}://***@{netloc}"
    return value


def proxy_environment(cfg: "Config") -> Optional[dict]:
    if not cfg.proxy_url:
        return None
    environment = dict(os.environ)
    environment.update({
        "HTTP_PROXY": cfg.proxy_url,
        "HTTPS_PROXY": cfg.proxy_url,
        "http_proxy": cfg.proxy_url,
        "https_proxy": cfg.proxy_url,
        "NO_PROXY": cfg.no_proxy,
        "no_proxy": cfg.no_proxy,
    })
    return environment


def command_environment(cfg: "Config") -> Optional[dict]:
    return proxy_environment(cfg)


# --------------------------------------------------------------------- input

def _ask(label: str, default: str, validator: Callable[[str], Optional[str]]) -> str:
    while True:
        try:
            raw = input(f"    {label} [{default}]: ").strip()
        except EOFError as exc:
            raise UserCancelled("no input available; rerun with --yes") from exc
        value = raw or default
        problem = validator(value)
        if problem is None:
            return value
        error(problem)


def _ask_yes_no(label: str, default: bool = True) -> bool:
    marker = "Y/n" if default else "y/N"
    while True:
        try:
            raw = input(f"    {label} [{marker}]: ").strip().lower()
        except EOFError as exc:
            raise UserCancelled("no input available; rerun with --yes") from exc
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        error("please answer yes or no")


def _ask_password() -> str:
    while True:
        try:
            first = getpass.getpass("    Administrator password: ")
            second = getpass.getpass("    Repeat the password: ")
        except EOFError as exc:
            raise UserCancelled("no input available; set PATCHTRACK_INSTALL_ADMIN_PASSWORD") from exc
        if first != second:
            error("the passwords do not match")
            continue
        if len(first) < MIN_PASSWORD:
            error(f"use at least {MIN_PASSWORD} characters")
            continue
        return first


def detected_ip() -> Optional[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def default_hostname() -> str:
    return socket.getfqdn() or socket.gethostname()


# -------------------------------------------------------------------- config

@dataclass
class Config:
    install_dir: Path = DEFAULT_INSTALL_DIR
    config_dir: Path = DEFAULT_CONFIG_DIR
    data_dir: Path = DEFAULT_DATA_DIR
    venv_dir: Path = DEFAULT_VENV_DIR
    service_user: str = DEFAULT_SERVICE_USER
    bind_address: str = DEFAULT_BIND
    gateway_port: int = DEFAULT_GATEWAY_PORT
    tls_hostname: str = ""
    proxy_url: str = ""
    no_proxy: str = DEFAULT_NO_PROXY
    version: str = DEFAULT_VERSION
    admin_username: str = "admin"
    admin_display_name: str = "PatchTrack Administrator"
    admin_email: str = ""
    admin_password: str = ""
    create_admin: bool = False
    sample_data: bool = False
    sample_assets: int = SAMPLE_DATA_ASSETS
    sample_years: int = SAMPLE_DATA_YEARS
    database_url: str = ""
    db_name: str = DEFAULT_DB_NAME
    db_role: str = DEFAULT_DB_ROLE
    db_password: str = ""
    offline: bool = False
    wheelhouse: Optional[Path] = None
    rpm_dir: Optional[Path] = None
    rpm_mode: bool = False
    allow_permissive: bool = False
    allow_unsupported_os: bool = False
    min_disk_gb: int = 10
    min_memory_gb: int = 4

    @property
    def secrets_dir(self) -> Path:
        return self.config_dir / "secrets"

    @property
    def ports_dir(self) -> Path:
        return self.config_dir / "ports"

    @property
    def env_file(self) -> Path:
        return self.config_dir / ".env"

    @property
    def probe_host(self) -> str:
        return "127.0.0.1" if self.bind_address in ("0.0.0.0", "::") else self.bind_address

    @property
    def base_url(self) -> str:
        return f"https://{self.probe_host}:{self.gateway_port}"

    @property
    def public_url(self) -> str:
        return f"https://{self.tls_hostname or default_hostname()}:{self.gateway_port}"

    def database_url_value(self) -> str:
        if self.database_url:
            return self.database_url
        return (
            "postgresql+psycopg://"
            f"{self.db_role}:{self.db_password}@127.0.0.1:5432/{self.db_name}"
            "?sslmode=prefer"
        )


def config_from_env(args: argparse.Namespace) -> Config:
    def env(name: str, default: str) -> str:
        return os.environ.get(name, default)

    cfg = Config()
    cfg.install_dir = clean_path(env("PATCHTRACK_INSTALL_DIR", str(cfg.install_dir)))
    cfg.config_dir = clean_path(env("PATCHTRACK_INSTALL_CONFIG_DIR", str(cfg.config_dir)))
    cfg.data_dir = clean_path(env("PATCHTRACK_INSTALL_DATA_DIR", str(cfg.data_dir)))
    cfg.venv_dir = clean_path(env("PATCHTRACK_INSTALL_VENV_DIR", str(cfg.venv_dir)))
    cfg.service_user = env("PATCHTRACK_INSTALL_SERVICE_USER", cfg.service_user)
    cfg.bind_address = env("PATCHTRACK_INSTALL_BIND_ADDRESS", cfg.bind_address)
    try:
        cfg.gateway_port = int(env("PATCHTRACK_INSTALL_GATEWAY_PORT", str(cfg.gateway_port)), 10)
    except ValueError:
        cfg.gateway_port = -1
    cfg.tls_hostname = env("PATCHTRACK_INSTALL_TLS_HOSTNAME", cfg.tls_hostname)
    cfg.proxy_url = env("PATCHTRACK_INSTALL_PROXY", cfg.proxy_url)
    cfg.no_proxy = env("PATCHTRACK_INSTALL_NO_PROXY", cfg.no_proxy)
    cfg.database_url = env("PATCHTRACK_INSTALL_DATABASE_URL", cfg.database_url)
    cfg.db_name = env("PATCHTRACK_INSTALL_DB_NAME", cfg.db_name)
    cfg.db_role = env("PATCHTRACK_INSTALL_DB_ROLE", cfg.db_role)
    cfg.offline = bool(args.offline) or env_bool("PATCHTRACK_INSTALL_OFFLINE")
    wheelhouse = args.wheelhouse or os.environ.get("PATCHTRACK_INSTALL_WHEELHOUSE", "")
    if wheelhouse:
        cfg.wheelhouse = clean_path(wheelhouse)
        cfg.offline = True
    rpm_dir = args.rpm_dir or os.environ.get("PATCHTRACK_INSTALL_RPM_DIR", "")
    if rpm_dir:
        cfg.rpm_dir = clean_path(rpm_dir)
        cfg.offline = True
    cfg.rpm_mode = bool(getattr(args, "rpm", False))
    if cfg.rpm_mode:
        cfg.offline = True
        if cfg.wheelhouse is None:
            cfg.wheelhouse = Path("/usr/share/patchtrack/wheels")
    cfg.admin_username = env("PATCHTRACK_INSTALL_ADMIN_USERNAME", cfg.admin_username)
    cfg.admin_display_name = env(
        "PATCHTRACK_INSTALL_ADMIN_DISPLAY_NAME", cfg.admin_display_name
    )
    cfg.admin_email = env("PATCHTRACK_INSTALL_ADMIN_EMAIL", cfg.admin_email)
    cfg.admin_password = os.environ.get("PATCHTRACK_INSTALL_ADMIN_PASSWORD", "")
    cfg.sample_data = bool(
        args.sample_data
        or args.sample_assets is not None
        or args.sample_years is not None
    ) or env_bool("PATCHTRACK_INSTALL_SAMPLE_DATA")
    if args.sample_assets is not None:
        cfg.sample_assets = args.sample_assets
    if args.sample_years is not None:
        cfg.sample_years = args.sample_years
    for name, attribute in (
        ("PATCHTRACK_INSTALL_SAMPLE_ASSETS", "sample_assets"),
        ("PATCHTRACK_INSTALL_SAMPLE_YEARS", "sample_years"),
    ):
        value = os.environ.get(name)
        if value is not None:
            try:
                setattr(cfg, attribute, int(value, 10))
            except ValueError:
                setattr(cfg, attribute, -1)
    try:
        cfg.min_disk_gb = int(env("PATCHTRACK_INSTALL_MIN_DISK_GB", str(cfg.min_disk_gb)))
        cfg.min_memory_gb = int(env("PATCHTRACK_INSTALL_MIN_MEMORY_GB", str(cfg.min_memory_gb)))
    except ValueError:
        cfg.min_disk_gb = -1
        cfg.min_memory_gb = -1
    cfg.allow_permissive = args.allow_permissive
    cfg.allow_unsupported_os = args.allow_unsupported_os
    cfg.create_admin = bool(cfg.admin_password)
    return cfg


def prompt_config(cfg: Config) -> None:
    print()
    print(colour(
        "PatchTrack RPM provisioning" if cfg.rpm_mode
        else "PatchTrack guided installation (native)", "1;1",
    ))
    print("    Press Enter to accept a value shown in brackets.")
    if cfg.rpm_mode:
        info(f"Application directory : {cfg.install_dir} (RPM-managed)")
        info(f"Configuration         : {cfg.config_dir}")
        info(f"Data                  : {cfg.data_dir}")
        info(f"Virtualenv            : {cfg.venv_dir}")
        info(f"Service account       : {cfg.service_user} (RPM unit)")
    else:
        cfg.install_dir = clean_path(_ask(
            "Application directory", str(cfg.install_dir), validate_install_path
        ))
        cfg.config_dir = clean_path(_ask(
            "Configuration directory", str(cfg.config_dir),
            lambda value: validate_install_path(value, "configuration directory"),
        ))
        cfg.data_dir = clean_path(_ask(
            "Data directory (reports, backups, TLS)", str(cfg.data_dir),
            lambda value: validate_install_path(value, "data directory"),
        ))
        cfg.venv_dir = clean_path(_ask(
            "Virtualenv directory", str(cfg.venv_dir),
            lambda value: validate_install_path(value, "virtualenv directory"),
        ))
        cfg.service_user = _ask(
            "Service account", cfg.service_user, validate_service_user
        )
    cfg.bind_address = _ask(
        "Address to publish the gateway on (0.0.0.0 = all interfaces)",
        cfg.bind_address, validate_bind,
    )
    cfg.gateway_port = int(_ask(
        "HTTPS gateway port", str(cfg.gateway_port), validate_port
    ))
    cfg.tls_hostname = _ask(
        "Hostname or IP for the generated certificate",
        cfg.tls_hostname or default_hostname(), validate_hostname,
    )
    cfg.database_url = _ask(
        "External database URL (blank to create a local PostgreSQL database)",
        cfg.database_url, validate_database_url,
    )
    if not cfg.database_url:
        cfg.db_name = _ask(
            "Database name", cfg.db_name,
            lambda value: validate_identifier(value, "database name"),
        )
        cfg.db_role = _ask(
            "Database role", cfg.db_role,
            lambda value: validate_identifier(value, "database role"),
        )
    cfg.proxy_url = _ask(
        "HTTP(S) proxy for package downloads (optional, blank for direct access)",
        cfg.proxy_url, validate_proxy,
    )
    if cfg.proxy_url:
        cfg.no_proxy = _ask(
            "Hosts that must bypass the proxy", cfg.no_proxy, validate_no_proxy
        )
    cfg.admin_username = _ask(
        "First administrator username", cfg.admin_username, validate_admin_username
    )
    cfg.admin_display_name = _ask(
        "Administrator display name", cfg.admin_display_name, lambda value: None
    )
    cfg.admin_email = _ask(
        "Administrator email (optional)", cfg.admin_email, validate_email
    )
    if _ask_yes_no("Create the first administrator now?", True):
        cfg.admin_password = _ask_password()
        cfg.create_admin = True
    if _ask_yes_no("Load synthetic sample data?", False):
        cfg.sample_data = True
        cfg.sample_assets = int(_ask(
            "Sample servers", str(cfg.sample_assets), validate_sample_assets
        ))
        cfg.sample_years = int(_ask(
            "Years of synthetic history", str(cfg.sample_years), validate_sample_years
        ))


def validate_config(cfg: Config) -> List[str]:
    problems: List[str] = []
    if cfg.rpm_mode:
        expected = {
            "application directory": (cfg.install_dir, DEFAULT_INSTALL_DIR),
            "configuration directory": (cfg.config_dir, DEFAULT_CONFIG_DIR),
            "data directory": (cfg.data_dir, DEFAULT_DATA_DIR),
            "virtualenv directory": (cfg.venv_dir, DEFAULT_VENV_DIR),
        }
        for label, (actual, expected_path) in expected.items():
            if actual != expected_path:
                problems.append(
                    f"RPM mode uses fixed paths; {label} must be {expected_path}"
                )
        if cfg.service_user != DEFAULT_SERVICE_USER:
            problems.append(
                f"RPM mode uses the fixed service account {DEFAULT_SERVICE_USER}"
            )
    for value, label in (
        (str(cfg.install_dir), "application directory"),
        (str(cfg.config_dir), "configuration directory"),
        (str(cfg.data_dir), "data directory"),
        (str(cfg.venv_dir), "virtualenv directory"),
    ):
        problem = validate_install_path(value, label)
        if problem:
            problems.append(problem)
    problem = validate_bind(cfg.bind_address)
    if problem:
        problems.append(problem)
    problem = validate_port(str(cfg.gateway_port))
    if problem:
        problems.append(problem)
    problem = validate_hostname(cfg.tls_hostname)
    if problem:
        problems.append(problem)
    problem = validate_service_user(cfg.service_user)
    if problem:
        problems.append("service account: " + problem)
    problem = validate_database_url(cfg.database_url)
    if problem:
        problems.append(problem)
    if not cfg.database_url:
        for value, label in ((cfg.db_name, "database name"), (cfg.db_role, "database role")):
            problem = validate_identifier(value, label)
            if problem:
                problems.append(problem)
    problem = validate_proxy(cfg.proxy_url)
    if problem:
        problems.append(problem)
    problem = validate_no_proxy(cfg.no_proxy)
    if problem:
        problems.append(problem)
    problem = validate_admin_username(cfg.admin_username)
    if problem:
        problems.append(problem)
    problem = validate_email(cfg.admin_email)
    if problem:
        problems.append(problem)
    if cfg.create_admin and len(cfg.admin_password) < MIN_PASSWORD:
        problems.append(f"the administrator password must be at least {MIN_PASSWORD} characters")
    if cfg.sample_data:
        if not 1 <= cfg.sample_assets <= MAX_SAMPLE_ASSETS:
            problems.append(f"the sample server count must be between 1 and {MAX_SAMPLE_ASSETS}")
        if not 1 <= cfg.sample_years <= MAX_SAMPLE_YEARS:
            problems.append(f"the sample history years must be between 1 and {MAX_SAMPLE_YEARS}")
    for label, path in (
        ("wheelhouse", cfg.wheelhouse),
        ("offline RPM directory", cfg.rpm_dir),
    ):
        if path and paths_overlap(path, cfg.install_dir):
            problems.append(f"the {label} must not overlap the application directory")
    return problems


# --------------------------------------------------------------- rollback

class RollbackAction:
    description = "change"

    def rollback(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class CreatedDirectory(RollbackAction):
    def __init__(self, path: Path, description: str = "created directory"):
        self.path = path
        self.description = description

    def rollback(self) -> None:
        try:
            self.path.rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            # Not empty: the files it contains have their own rollback action.
            pass


class CreatedPath(RollbackAction):
    def __init__(self, path: Path, description: str = "created file"):
        self.path = path
        self.description = description

    def rollback(self) -> None:
        try:
            if self.path.is_symlink() or self.path.is_file():
                self.path.unlink()
        except FileNotFoundError:
            pass


class RemoveTree(RollbackAction):
    def __init__(self, path: Path, description: str):
        self.path = path
        self.description = description

    def rollback(self) -> None:
        remove_tree(self.path)


class CreatedAccount(RollbackAction):
    def __init__(self, kind: str, name: str):
        self.kind = kind
        self.name = name
        self.description = f"created {kind}: {name}"

    def rollback(self) -> None:
        try:
            if self.kind == "group":
                grp.getgrnam(self.name)
                run_command(["groupdel", self.name], check=False, capture=True)
            else:
                pwd.getpwnam(self.name)
                run_command(["userdel", self.name], check=False, capture=True)
        except KeyError:
            pass


class ServiceState(RollbackAction):
    """Restore a systemd unit's active/enabled state."""

    def __init__(self, unit: str, was_active: bool, was_enabled: bool):
        self.unit = unit
        self.was_active = was_active
        self.was_enabled = was_enabled
        self.description = f"systemd unit {unit} state"

    def rollback(self) -> None:
        if self.was_active:
            run_command(["systemctl", "start", self.unit], check=False, capture=True)
        else:
            run_command(["systemctl", "stop", self.unit], check=False, capture=True)
        if self.was_enabled:
            run_command(["systemctl", "enable", self.unit], check=False, capture=True)
        else:
            run_command(["systemctl", "disable", self.unit], check=False, capture=True)


class SystemdUnit(RollbackAction):
    def __init__(self, path: Path):
        self.path = path
        self.description = f"systemd unit: {path}"

    def rollback(self) -> None:
        if self.path.name == "patchtrack@.service":
            # The instance units are separate systemd objects; stop them
            # before the template that defines them is removed.
            for service in SERVICES:
                unit = f"patchtrack@{service}.service"
                run_command(["systemctl", "disable", "--now", unit],
                            check=False, capture=True)
        elif self.path.name in ("patchtrack.target", "patchtrack.service"):
            run_command(["systemctl", "disable", "--now", self.path.name],
                        check=False, capture=True)
        else:
            run_command(["systemctl", "disable", "--now", self.path.name],
                        check=False, capture=True)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        run_command(["systemctl", "daemon-reload"], check=False, capture=True)


class StopPackageServices(RollbackAction):
    """Stop and disable RPM-provided units without removing their files."""

    description = "stopped and disabled the RPM-provided services"

    def rollback(self) -> None:
        units = [
            "patchtrack.service",
            "patchtrack.target",
            *[f"patchtrack@{name}.service" for name in SERVICES],
            "patchtrack-backup.service",
            "patchtrack-migrate.service",
        ]
        for unit in units:
            run_command(["systemctl", "disable", "--now", unit],
                        check=False, capture=True)


class DnfTransaction(RollbackAction):
    def __init__(self, transaction_id: str, packages: Iterable[str]):
        self.transaction_id = transaction_id
        self.packages = list(packages)
        self.description = "installed packages: " + ", ".join(self.packages)

    def rollback(self) -> None:
        if not self.transaction_id:
            return
        run_command(
            ["dnf", "-y", "history", "undo", self.transaction_id],
            check=False, capture=True,
        )


class DatabaseObjects(RollbackAction):
    def __init__(self, cfg: Config, created_role: bool, created_database: bool):
        self.cfg = cfg
        self.created_role = created_role
        self.created_database = created_database
        self.description = "created local PostgreSQL role and database"

    def _psql(self, sql: str) -> subprocess.CompletedProcess:
        return run_command(
            ["runuser", "-u", "postgres", "--", "psql", "-X", "-q", "-v",
             "ON_ERROR_STOP=1", "-c", sql],
            check=False, capture=True,
        )

    def rollback(self) -> None:
        if self.created_database:
            self._psql(f'DROP DATABASE IF EXISTS "{self.cfg.db_name}"')
        if self.created_role:
            self._psql(f'DROP ROLE IF EXISTS "{self.cfg.db_role}"')


class PgHbaBlock(RollbackAction):
    def __init__(self):
        self.description = "managed pg_hba.conf authentication block"

    def rollback(self) -> None:
        try:
            text = PG_HBA.read_text()
        except OSError:
            return
        start = text.find(PG_HBA_MARKER)
        if start == -1:
            return
        end_marker = "# END PATCHTRACK MANAGED"
        end = text.find(end_marker, start)
        if end == -1:
            return
        end = text.find("\n", end) + 1
        try:
            PG_HBA.write_text(text[:start] + text[end:])
        except OSError:
            return
        run_command(
            ["runuser", "-u", "postgres", "--", "psql", "-X", "-q",
             "-c", "SELECT pg_reload_conf()"],
            check=False, capture=True,
        )


def remove_tree(path: Path) -> None:
    resolved = path.resolve()
    if resolved in {p.resolve() for p in PROTECTED_PATHS}:
        raise InstallerError(f"refusing to remove protected path {path}")
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if path.is_dir():
        shutil.rmtree(path)


def ensure_group(name: str, actions: List[RollbackAction]) -> int:
    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        actions.append(CreatedAccount("group", name))
        run_command(["groupadd", "-r", name])
        return grp.getgrnam(name).gr_gid


def ensure_user(name: str, group: str, home: Path,
                actions: List[RollbackAction]) -> Tuple[int, int]:
    try:
        entry = pwd.getpwnam(name)
        return entry.pw_uid, entry.pw_gid
    except KeyError:
        actions.append(CreatedAccount("user", name))
        run_command([
            "useradd", "-r", "-g", group, "-d", str(home),
            "-s", "/sbin/nologin", "-c", "PatchTrack service account", name,
        ])
        entry = pwd.getpwnam(name)
        return entry.pw_uid, entry.pw_gid


def prepare_directory(path: Path, actions: List[RollbackAction], *,
                      mode: int, gid: int, label: str) -> None:
    if path.exists():
        return
    actions.append(CreatedDirectory(path, f"created {label}"))
    path.mkdir(parents=True)
    os.chmod(path, mode)
    os.chown(path, 0, gid)


def write_file(path: Path, content: str, actions: List[RollbackAction], *,
               mode: int, gid: int = 0, uid: int = 0,
               description: str = "created file") -> None:
    if not path.exists():
        actions.append(CreatedPath(path, description))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    os.chmod(path, mode)
    os.chown(path, uid, gid)


def write_secret(path: Path, value: str, actions: List[RollbackAction],
                 uid: int, gid: int) -> None:
    write_file(
        path, value + "\n", actions, mode=0o600, uid=uid, gid=gid,
        description=f"created secret {path.name}",
    )


def latest_dnf_transaction() -> Optional[str]:
    result = run_command(
        ["dnf", "history", "list", "--reverse"], check=False, capture=True
    )
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        match = re.match(r"\s*(\d+)\s", line)
        if match:
            return match.group(1)
    return None


def rpm_packages() -> set:
    result = run_command(
        ["rpm", "-qa", "--qf", "%{NAME}\n"], check=False, capture=True
    )
    return set(result.stdout.split())


def dnf_install(cfg: Config, packages: Sequence[str],
                actions: List[RollbackAction]) -> None:
    missing = [package for package in packages if package not in rpm_packages()]
    if not missing:
        info("already installed: " + ", ".join(packages))
        return
    result = run_command(
        ["dnf", "-y", "install", *missing],
        check=False, capture=True, env=command_environment(cfg),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise InstallerError(
            "package installation failed: " + (detail[-1] if detail else "unknown error")
        )
    transaction = latest_dnf_transaction()
    if transaction:
        actions.append(DnfTransaction(transaction, missing))


def postgresql_unit() -> str:
    """The host's PostgreSQL unit name (``postgresql`` or ``postgresql-NN``)."""
    result = run_command(
        ["systemctl", "list-unit-files", "postgresql*.service", "--no-legend"],
        check=False, capture=True,
    )
    names = [
        line.split()[0] for line in result.stdout.splitlines() if line.split()
    ]
    if "postgresql.service" in names:
        return "postgresql"
    for name in names:
        if name.startswith("postgresql-") and name.endswith(".service"):
            return name[: -len(".service")]
    return "postgresql"


def find_python() -> Optional[str]:
    for name in ("python3.12", "python3.11", "python3.10", "python3"):
        path = shutil.which(name)
        if not path:
            continue
        result = subprocess.run(
            [path, "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0:
            try:
                major, minor = (int(part) for part in result.stdout.split())
            except (TypeError, ValueError):
                continue
            if (major, minor) >= (3, 10):
                return path
    return None


def venv_python(cfg: Config) -> Path:
    return cfg.venv_dir / "bin" / "python"


def create_venv(cfg: Config, venv_dir: Optional[Path] = None) -> Path:
    """Create a virtualenv and return its interpreter."""
    target = venv_dir or cfg.venv_dir
    python = find_python()
    if python is None:
        raise InstallerError("Python 3.10+ is required")
    if target.exists():
        raise InstallerError(f"{target} already exists")
    run_command([python, "-m", "venv", str(target)])
    interpreter = target / "bin" / "python"
    # RHEL's python3.12 package normally provides ensurepip through the pip
    # wheel RPM. If venv was built without it, bootstrap pip from the bundled
    # ensurepip data; this is still an offline operation.
    probe = run_command(
        [str(interpreter), "-m", "pip", "--version"], check=False, capture=True
    )
    if probe.returncode != 0:
        bootstrap = run_command(
            [str(interpreter), "-m", "ensurepip", "--upgrade"],
            check=False, capture=True,
        )
        if bootstrap.returncode != 0:
            raise InstallerError(
                "pip is unavailable in the new virtualenv and ensurepip could "
                "not bootstrap it. Install the python3.12-pip RPM (it provides "
                "the bundled pip wheel) and retry."
            )
    return interpreter


def install_requirements(
    cfg: Config,
    venv_dir: Optional[Path] = None,
    *,
    offline: Optional[bool] = None,
    wheelhouse: Optional[Path] = None,
) -> None:
    """Install the pinned runtime requirements into a virtualenv.

    The lock file is used when it is present; the readable direct-pin file is
    only a fallback for a source tree that has not generated a lock yet.
    """
    target = venv_dir or cfg.venv_dir
    requirements = cfg.install_dir / "deploy" / "requirements"
    lock = requirements / "requirements.lock.txt"
    plain = requirements / "requirements.txt"
    use_offline = cfg.offline if offline is None else offline
    use_wheelhouse = wheelhouse if wheelhouse is not None else cfg.wheelhouse
    pip = [str(target / "bin" / "python"), "-m", "pip", "install"]
    if use_offline:
        if not use_wheelhouse:
            raise InstallerError("offline installation needs a wheelhouse")
        pip += ["--no-index", "--find-links", str(use_wheelhouse)]
    if lock.is_file():
        pip += ["--require-hashes", "-r", str(lock)]
    else:
        pip += ["-r", str(plain)]
    result = run_command(
        pip, check=False, capture=True, env=command_environment(cfg)
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise InstallerError(
            "Python dependency installation failed: "
            + (detail[-1] if detail else "pip failed")
        )


# --------------------------------------------------------------- unit text

def _unit_header(description: str, documentation: str) -> str:
    return (
        f"# {SYSTEMD_UNIT_MARKER}.\n"
        f"# Generated for {description}.\n"
        f"[Unit]\n"
        f"Description={description}\n"
        f"Documentation=file:{documentation}\n"
    )


def render_instance_unit(cfg: Config) -> str:
    return (
        _unit_header("PatchTrack %i service", str(cfg.install_dir / "docs" / "operations-runbook.md"))
        + "After=network-online.target postgresql.service patchtrack-migrate.service\n"
        "Wants=network-online.target\n"
        "Requires=patchtrack-migrate.service\n"
        f"ConditionPathIsDirectory={cfg.install_dir}/services/%i\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={cfg.service_user}\n"
        f"Group={cfg.service_user}\n"
        "Environment=PATCHTRACK_LOG_LEVEL=info\n"
        "Environment=PYTHONDONTWRITEBYTECODE=1\n"
        f"EnvironmentFile={cfg.env_file}\n"
        f"EnvironmentFile={cfg.ports_dir}/%i\n"
        "Environment=PATCHTRACK_SERVICE=%i\n"
        f"Environment=PYTHONPATH={cfg.install_dir}/services/common:{cfg.install_dir}/services\n"
        f"WorkingDirectory={cfg.install_dir}\n"
        f"ExecStart={venv_python(cfg)} -m patchtrack_common.serve app.main:app "
        f"--app-dir {cfg.install_dir}/services/%i "
        "--host ${HOST} --port ${PORT} "
        "--proxy-headers --forwarded-allow-ips ${PATCHTRACK_FORWARDED_IPS} "
        "--log-level ${PATCHTRACK_LOG_LEVEL}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "TimeoutStopSec=30\n"
        "KillSignal=SIGTERM\n"
        "\n"
        "NoNewPrivileges=true\n"
        "PrivateTmp=true\n"
        "PrivateDevices=true\n"
        "ProtectSystem=strict\n"
        "ProtectHome=true\n"
        "ProtectKernelTunables=true\n"
        "ProtectKernelModules=true\n"
        "ProtectControlGroups=true\n"
        "RestrictSUIDSGID=true\n"
        "RestrictRealtime=true\n"
        "LockPersonality=true\n"
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX\n"
        f"ReadWritePaths={cfg.data_dir}\n"
        "CapabilityBoundingSet=\n"
        "AmbientCapabilities=\n"
        "SystemCallArchitectures=native\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_migrate_unit(cfg: Config) -> str:
    return (
        _unit_header("PatchTrack database migrations", str(cfg.install_dir / "docs" / "upgrade-rollback.md"))
        + "After=network-online.target postgresql.service\n"
        "Wants=network-online.target\n"
        "Before=patchtrack@identity.service patchtrack@inventory.service "
        "patchtrack@compliance.service patchtrack@reporting.service "
        "patchtrack@gateway.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"User={cfg.service_user}\n"
        f"Group={cfg.service_user}\n"
        "Environment=PYTHONDONTWRITEBYTECODE=1\n"
        f"EnvironmentFile={cfg.env_file}\n"
        f"Environment=PYTHONPATH={cfg.install_dir}/services/common:{cfg.install_dir}/services\n"
        f"WorkingDirectory={cfg.install_dir}\n"
        f"ExecStart={venv_python(cfg)} -m patchtrack_common.migrate\n"
        "\n"
        "NoNewPrivileges=true\n"
        "PrivateTmp=true\n"
        "ProtectSystem=strict\n"
        "ProtectHome=true\n"
        f"ReadWritePaths={cfg.data_dir}\n"
        "CapabilityBoundingSet=\n"
        "AmbientCapabilities=\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_backup_unit(cfg: Config) -> str:
    return (
        _unit_header("PatchTrack data-archive worker", str(cfg.install_dir / "docs" / "backup-restore.md"))
        + "After=network-online.target postgresql.service patchtrack-migrate.service\n"
        "Wants=network-online.target\n"
        "Requires=patchtrack-migrate.service\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={cfg.service_user}\n"
        f"Group={cfg.service_user}\n"
        f"EnvironmentFile={cfg.env_file}\n"
        f"WorkingDirectory={cfg.install_dir}\n"
        f"ExecStart={cfg.install_dir}/deploy/backup/backup-worker.sh\n"
        "Restart=on-failure\n"
        "RestartSec=10\n"
        "TimeoutStopSec=30\n"
        "KillSignal=SIGTERM\n"
        "\n"
        "NoNewPrivileges=true\n"
        "PrivateTmp=true\n"
        "PrivateDevices=true\n"
        "ProtectSystem=strict\n"
        "ProtectHome=true\n"
        "ProtectKernelTunables=true\n"
        "ProtectKernelModules=true\n"
        "ProtectControlGroups=true\n"
        "RestrictSUIDSGID=true\n"
        "RestrictRealtime=true\n"
        "LockPersonality=true\n"
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX\n"
        f"ReadWritePaths={cfg.data_dir}\n"
        "CapabilityBoundingSet=\n"
        "AmbientCapabilities=\n"
        "SystemCallArchitectures=native\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_target_unit(cfg: Config) -> str:
    return (
        _unit_header("PatchTrack application services", str(cfg.install_dir / "docs" / "start-stop.md"))
        + "Wants=network-online.target\n"
        "After=network-online.target postgresql.service patchtrack-migrate.service\n"
        "Wants=patchtrack@identity.service "
        "patchtrack@inventory.service "
        "patchtrack@compliance.service "
        "patchtrack@reporting.service "
        "patchtrack@gateway.service "
        "patchtrack-backup.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_app_unit(cfg: Config) -> str:
    return (
        _unit_header("PatchTrack application", str(cfg.install_dir / "docs" / "start-stop.md"))
        + "Wants=network-online.target patchtrack.target\n"
        "After=network-online.target\n"
        f"ConditionPathIsDirectory={cfg.install_dir}/services\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        "ExecStart=/usr/bin/systemctl start patchtrack.target\n"
        "ExecStop=/usr/bin/systemctl stop patchtrack.target\n"
        "TimeoutStartSec=300\n"
        "TimeoutStopSec=180\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_units(cfg: Config) -> Dict[str, str]:
    return {
        "patchtrack@.service": render_instance_unit(cfg),
        "patchtrack-migrate.service": render_migrate_unit(cfg),
        "patchtrack-backup.service": render_backup_unit(cfg),
        "patchtrack.target": render_target_unit(cfg),
        "patchtrack.service": render_app_unit(cfg),
    }


def systemd_unit_is_installer_owned(text: str, install_dir: Path) -> bool:
    return SYSTEMD_UNIT_MARKER in text and str(install_dir) in text


# --------------------------------------------------------------- environment

ENV_TEMPLATE = """\
# Generated by the PatchTrack guided installer on {date}.
#
# This is a native deployment: five systemd services around a PostgreSQL
# database. Bootstrap credentials are file-backed in {secrets_dir}; the
# *_FILE variables below name those files. Keep this file mode 0640 and owned
# by root:{group}.

PATCHTRACK_VERSION={version}
PATCHTRACK_ENVIRONMENT=production
PATCHTRACK_SESSION_COOKIE_SECURE=auto
PATCHTRACK_LOG_LEVEL=info

PATCHTRACK_DATABASE_URL_FILE={secrets_dir}/database_url
PATCHTRACK_JWT_SECRET_FILE={secrets_dir}/jwt_secret
PATCHTRACK_SERVICE_TOKEN_FILE={secrets_dir}/service_token
PATCHTRACK_SECRETS_KEY_FILE={secrets_dir}/secrets_key

PATCHTRACK_BIND_ADDRESS={bind}
PATCHTRACK_GATEWAY_PORT={port}
PATCHTRACK_TLS_ENABLED=true
PATCHTRACK_TLS_HOSTNAME={hostname}
PATCHTRACK_TLS_DIR={data_dir}/tls
PATCHTRACK_REPORT_DIR={data_dir}/reports
PATCHTRACK_BACKUP_DIR={data_dir}/backups
PATCHTRACK_RESTORE_UPLOAD_DIR={data_dir}/restore-uploads
PATCHTRACK_SOLARIS_INBOX={data_dir}/solaris-inbox

PATCHTRACK_FORWARDED_IPS=127.0.0.1

PATCHTRACK_IDENTITY_URL=http://127.0.0.1:8001
PATCHTRACK_INVENTORY_URL=http://127.0.0.1:8002
PATCHTRACK_COMPLIANCE_URL=http://127.0.0.1:8003
PATCHTRACK_REPORTING_URL=http://127.0.0.1:8004
{proxy_block}"""


def env_proxy_block(cfg: Config) -> str:
    if not cfg.proxy_url:
        return ""
    value = cfg.proxy_url
    no_proxy = cfg.no_proxy
    return (
        "# Outbound proxy for integrations and SMTP. Loopback bypasses it.\n"
        f"HTTP_PROXY='{value}'\n"
        f"HTTPS_PROXY='{value}'\n"
        f"NO_PROXY='{no_proxy}'\n"
        f"http_proxy='{value}'\n"
        f"https_proxy='{value}'\n"
        f"no_proxy='{no_proxy}'\n"
    )


def build_env(cfg: Config, group: str) -> str:
    return ENV_TEMPLATE.format(
        date=_dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        secrets_dir=cfg.secrets_dir,
        group=group,
        version=cfg.version,
        bind=cfg.bind_address,
        port=cfg.gateway_port,
        hostname=cfg.tls_hostname,
        data_dir=cfg.data_dir,
        proxy_block=env_proxy_block(cfg),
    )


def build_ports(cfg: Config) -> Dict[str, str]:
    values = {
        name: f"PORT={BACKEND_PORTS[name]}\nHOST=127.0.0.1\n"
        for name in SERVICES if name != "gateway"
    }
    values["gateway"] = f"PORT={cfg.gateway_port}\nHOST={cfg.bind_address}\n"
    return values


def copy_application(cfg: Config, source: Optional[Path] = None) -> None:
    source_tree = source or REPO_ROOT

    def ignore(directory: str, names: List[str]) -> set:
        ignored = set()
        for name in names:
            if name in {
                ".git", ".runtime", "dist", "__pycache__", ".pytest_cache",
                ".mypy_cache", ".ruff_cache", "venv", ".venv",
            }:
                ignored.add(name)
            elif name == ".env":
                ignored.add(name)
            elif name.startswith(".env.") and name != ".env.example":
                ignored.add(name)
            elif name.endswith((".pyc", ".pyo", ".log", ".pem", ".key", ".crt", ".p12")):
                ignored.add(name)
        return ignored

    shutil.copytree(
        str(source_tree), str(cfg.install_dir),
        symlinks=True, dirs_exist_ok=True, ignore=ignore,
    )
    for forbidden in (cfg.install_dir / ".env", cfg.install_dir / ".runtime"):
        if forbidden.is_symlink() or forbidden.is_file():
            forbidden.unlink()
        elif forbidden.is_dir():
            shutil.rmtree(forbidden)


def wait_for(
    predicate: Callable[[], bool],
    timeout: float,
    interval: float,
    label: str,
) -> None:
    deadline = time.monotonic() + timeout
    last_note = 0.0
    while time.monotonic() < deadline:
        if predicate():
            return
        now = time.monotonic()
        if now - last_note >= 15:
            info(f"waiting for {label}…")
            last_note = now
        time.sleep(interval)
    raise InstallerError(f"timed out waiting for {label}")


class Installer:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.actions: List[RollbackAction] = []
        self.gid = 0
        self.uid = 0
        self.admin_created = False
        self.completed = False
        self.created_user = False
        self.created_group = False
        self.created_database = False
        self.created_role = False
        self.database_local = not bool(cfg.database_url)
        self.jwt_secret = ""
        self.service_token = ""
        self.secrets_key = ""
        self.sample_loaded = False
        self.sample_error = ""
        self._database_checked = False

    # -- packages and database

    def install_packages(self) -> None:
        if self.cfg.rpm_mode:
            step("Checking the RPM-installed dependencies")
            self._verify_installed_tools()
            info("distribution dependencies are provided by the patchtrack RPM")
            return
        if self.cfg.rpm_dir is not None:
            self.install_local_packages()
            return
        packages: List[str] = []
        if find_python() is None:
            packages.extend(["python3.12", "python3.12-pip"])
        if not command_exists("psql") or not command_exists("pg_dump") or not command_exists("pg_restore"):
            # pgcrypto and citext (migration 000) ship in contrib on RHEL.
            packages.extend(["postgresql-server", "postgresql", "postgresql-contrib"])
        packages.extend(BASE_PACKAGES)
        step("Installing distribution packages")
        dnf_install(self.cfg, packages, self.actions)
        self._verify_installed_tools()

    def install_local_packages(self) -> None:
        """Install the bundle's RPMs without consulting any repository.

        Satellite-only installations can omit --rpm-dir and use the host's
        configured repositories. A fully air-gapped host passes the bundle's
        rpms/ directory, and no repository is contacted at all.
        """
        rpms = sorted((self.cfg.rpm_dir or Path()).glob("*.rpm"))
        if not rpms:
            raise InstallerError(
                f"no .rpm files in {self.cfg.rpm_dir}; pass the bundle's rpms/ directory"
            )
        step("Installing distribution packages from the offline bundle")
        result = run_command(
            ["dnf", "-y", "--disablerepo=*", "--noplugins",
             "--setopt=install_weak_deps=False", "install",
             *[str(path) for path in rpms]],
            check=False, capture=True, env=command_environment(self.cfg),
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            raise InstallerError(
                "offline RPM installation failed: "
                + (detail[-1] if detail else "dnf failed")
                + ". The bundle must be built for this host's architecture and "
                "release, with every dependency included."
            )
        transaction = latest_dnf_transaction()
        if transaction:
            self.actions.append(DnfTransaction(
                transaction, [path.name for path in rpms]
            ))
        self._verify_installed_tools()

    def _verify_installed_tools(self) -> None:
        if find_python() is None:
            raise InstallerError(
                "Python 3.10+ is still unavailable after package installation"
            )
        if not (command_exists("psql") and command_exists("pg_dump")
                and command_exists("pg_restore")):
            raise InstallerError(
                "PostgreSQL client tools are still unavailable after package installation"
            )
        info("packages installed")

    def prepare_database(self) -> None:
        self.cfg.db_password = secrets.token_hex(32)
        if self.cfg.database_url:
            step("Checking the external database")
            parsed = urllib.parse.urlsplit(libpq_url(self.cfg.database_url))
            if parsed.username:
                self.cfg.db_role = parsed.username
            if parsed.path and parsed.path.strip("/"):
                self.cfg.db_name = parsed.path.strip("/")
            self._check_external_database()
            return
        step("Preparing the local PostgreSQL database")
        if not PGDATA.exists() or not (PGDATA / "PG_VERSION").exists():
            info("initialising the PostgreSQL cluster")
            result = run_command(
                ["postgresql-setup", "--initdb"], check=False, capture=True
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip().splitlines()
                raise InstallerError(
                    "could not initialise PostgreSQL: "
                    + (detail[-1] if detail else "postgresql-setup failed")
                )
        unit = postgresql_unit()
        active = run_command(
            ["systemctl", "is-active", unit], capture=True, check=False
        )
        enabled = run_command(
            ["systemctl", "is-enabled", unit], capture=True, check=False
        )
        was_active = active.returncode == 0 and active.stdout.strip() == "active"
        was_enabled = enabled.returncode == 0 and enabled.stdout.strip() == "enabled"
        self.actions.append(ServiceState(unit, was_active, was_enabled))
        run_command(["systemctl", "enable", "--now", unit])
        wait_for(
            lambda: command_exists("pg_isready") and run_command(
                ["pg_isready", "-h", "127.0.0.1"], check=False, capture=True
            ).returncode == 0,
            timeout=90, interval=2, label="PostgreSQL",
        )

        role_exists = self._psql_admin(
            f"SELECT 1 FROM pg_roles WHERE rolname = '{self.cfg.db_role}'"
        )
        database_exists = self._psql_admin(
            f"SELECT 1 FROM pg_database WHERE datname = '{self.cfg.db_name}'"
        )
        if role_exists or database_exists:
            raise InstallerError(
                f"the local database or role already exists ({self.cfg.db_name}/"
                f"{self.cfg.db_role}). Pass --database-url to use an existing "
                "database, or remove the local objects deliberately."
            )
        # PostgreSQL 13 still defaults password_encryption to md5; ask for a
        # SCRAM verifier explicitly so the scram-sha-256 pg_hba rule works.
        self._psql_admin(
            "SET password_encryption = 'scram-sha-256'; "
            f'CREATE ROLE "{self.cfg.db_role}" LOGIN CREATEDB PASSWORD '
            f"'{self.cfg.db_password}'"
        )
        self.created_role = True
        self.actions.append(DatabaseObjects(self.cfg, created_role=True, created_database=False))
        self._psql_admin(
            f'CREATE DATABASE "{self.cfg.db_name}" OWNER "{self.cfg.db_role}"'
        )
        self.created_database = True
        # Replace the role-only action with the complete pair.
        self.actions.pop()
        self.actions.append(DatabaseObjects(self.cfg, created_role=True, created_database=True))
        self.configure_pg_hba()
        self._check_database_url()
        info(f"local database {self.cfg.db_name} created for role {self.cfg.db_role}")

    def _psql_admin(self, sql: str) -> bool:
        result = run_command(
            ["runuser", "-u", "postgres", "--", "psql", "-X", "-q", "-tAc", sql],
            check=False, capture=True,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            raise InstallerError(
                "PostgreSQL administration failed: "
                + (detail[-1] if detail else "psql failed")
            )
        return bool(result.stdout.strip())

    def configure_pg_hba(self) -> None:
        try:
            original = PG_HBA.read_text()
        except OSError as exc:
            raise InstallerError(f"cannot read {PG_HBA}: {exc}") from exc
        if PG_HBA_MARKER in original:
            raise InstallerError(
                f"{PG_HBA} already contains a managed PatchTrack block; "
                "inspect it before installing"
            )
        self.actions.append(PgHbaBlock())
        # "all" databases, not only the application database: the backup
        # worker and the upgrader connect to the maintenance database to
        # create or rename the scratch database during a restore or rollback.
        block = (
            f"{PG_HBA_MARKER}\n"
            f'host all "{self.cfg.db_role}" 127.0.0.1/32 scram-sha-256\n'
            f'host all "{self.cfg.db_role}" ::1/128 scram-sha-256\n'
            "# END PATCHTRACK MANAGED\n"
        )
        PG_HBA.write_text(block + original)
        os.chmod(PG_HBA, 0o600)
        run_command(
            ["runuser", "-u", "postgres", "--", "psql", "-X", "-q",
             "-c", "SELECT pg_reload_conf()"],
            check=False, capture=True,
        )
        info(f"allowed the application role to connect in {PG_HBA}")

    def _check_external_database(self) -> None:
        if not command_exists("psql"):
            return
        self._verify_database_url(self.cfg.database_url)

    def _check_database_url(self) -> None:
        self._verify_database_url(self.cfg.database_url_value())

    def _verify_database_url(self, url: str) -> None:
        if not url:
            return
        # psql does not understand SQLAlchemy's driver suffix.
        plain = url.replace("postgresql+psycopg://", "postgresql://", 1)
        result = run_command(
            ["psql", plain, "-X", "-q", "-c", "SELECT 1"],
            check=False, capture=True,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            raise InstallerError(
                "the database is not reachable: "
                + (detail[-1] if detail else "connection failed")
            )
        self._database_checked = True

    # -- account and files

    def create_account(self) -> None:
        step("Creating the service account and directories")
        try:
            grp.getgrnam(self.cfg.service_user)
            self.created_group = False
        except KeyError:
            self.created_group = True
        try:
            pwd.getpwnam(self.cfg.service_user)
            self.created_user = False
        except KeyError:
            self.created_user = True
        self.gid = ensure_group(self.cfg.service_user, self.actions)
        self.uid, self.gid = ensure_user(
            self.cfg.service_user, self.cfg.service_user, self.cfg.install_dir,
            self.actions,
        )
        prepare_directory(
            self.cfg.install_dir, self.actions, mode=0o750, gid=self.gid,
            label="install directory",
        )
        prepare_directory(
            self.cfg.config_dir, self.actions, mode=0o750, gid=self.gid,
            label="configuration directory",
        )
        prepare_directory(
            self.cfg.secrets_dir, self.actions, mode=0o750, gid=self.gid,
            label="secrets directory",
        )
        prepare_directory(
            self.cfg.ports_dir, self.actions, mode=0o755, gid=self.gid,
            label="ports directory",
        )
        prepare_directory(
            self.cfg.data_dir, self.actions, mode=0o750, gid=self.gid,
            label="data directory",
        )
        self.actions.append(RemoveTree(
            self.cfg.data_dir, f"removed the data directory at {self.cfg.data_dir}"
        ))
        for name in ("reports", "backups", "restore-uploads", "solaris-inbox", "tls"):
            path = self.cfg.data_dir / name
            prepare_directory(path, self.actions, mode=0o750, gid=self.gid,
                              label=f"{name} directory")
            os.chown(path, self.uid, self.gid)

    def install_files(self) -> None:
        if self.cfg.rpm_mode:
            if not self.cfg.install_dir.is_dir():
                raise InstallerError(
                    f"{self.cfg.install_dir} is missing; install the patchtrack RPM first"
                )
            step("Using the RPM-installed application files")
            info(f"application files are owned by the RPM in {self.cfg.install_dir}")
        else:
            step("Installing the application files")
            self.actions.append(RemoveTree(
                self.cfg.install_dir, f"removed the application tree at {self.cfg.install_dir}"
            ))
            copy_application(self.cfg)
            run_command(["chown", "-R", f"{self.cfg.service_user}:{self.cfg.service_user}",
                         str(self.cfg.install_dir)])
            info(f"application files installed in {self.cfg.install_dir}")

        step("Preparing the Python virtualenv")
        if not self.cfg.venv_dir.exists():
            self.actions.append(RemoveTree(self.cfg.venv_dir, "removed the virtualenv"))
            create_venv(self.cfg)
        install_requirements(self.cfg)
        info("runtime dependencies installed")

    def write_configuration(self) -> None:
        step("Generating configuration and bootstrap secrets")
        self.jwt_secret = secrets.token_hex(32)
        self.service_token = secrets.token_hex(32)
        self.secrets_key = secrets.token_hex(32)
        write_file(
            self.cfg.env_file, build_env(self.cfg, self.cfg.service_user),
            self.actions, mode=0o640, gid=self.gid,
            description="created environment file",
        )
        write_secret(self.cfg.secrets_dir / "database_url",
                     self.cfg.database_url_value(), self.actions, self.uid, self.gid)
        write_secret(self.cfg.secrets_dir / "jwt_secret",
                     self.jwt_secret, self.actions, self.uid, self.gid)
        write_secret(self.cfg.secrets_dir / "service_token",
                     self.service_token, self.actions, self.uid, self.gid)
        write_secret(self.cfg.secrets_dir / "secrets_key",
                     self.secrets_key, self.actions, self.uid, self.gid)
        for name, content in build_ports(self.cfg).items():
            write_file(
                self.cfg.ports_dir / name, content, self.actions,
                mode=0o644, gid=self.gid,
                description=f"created {name} port file",
            )
        link = self.cfg.install_dir / ".env"
        if link.exists() or link.is_symlink():
            link.unlink()
        os.symlink(str(self.cfg.env_file), str(link))
        self.actions.append(CreatedPath(link, "created environment symlink"))

        metadata = {
            "version": self.cfg.version,
            "installed_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "install_dir": str(self.cfg.install_dir),
            "config_dir": str(self.cfg.config_dir),
            "secrets_dir": str(self.cfg.secrets_dir),
            "data_dir": str(self.cfg.data_dir),
            "venv_dir": str(self.cfg.venv_dir),
            "runtime": "native",
            "service_user": self.cfg.service_user,
            "service_group": self.cfg.service_user,
            "created_user": self.created_user,
            "created_group": self.created_group,
            "services": {**{name: port for name, port in BACKEND_PORTS.items()},
                         "gateway": self.cfg.gateway_port},
            "gateway_url": self.cfg.public_url,
            "installation_mode": "offline" if self.cfg.offline else "online",
            "package_managed": self.cfg.rpm_mode,
            "package": "rpm" if self.cfg.rpm_mode else None,
            "offline_wheelhouse": str(self.cfg.wheelhouse) if self.cfg.wheelhouse else None,
            "offline_rpm_dir": str(self.cfg.rpm_dir) if self.cfg.rpm_dir else None,
            "database": {
                "name": self.cfg.db_name,
                "role": self.cfg.db_role,
                "local": self.database_local,
                "created_database": self.created_database,
                "created_role": self.created_role,
                "created_by_installer": self.created_database or self.created_role,
            },
            "systemd": {
                "dir": str(Path("/usr/lib/systemd/system") if self.cfg.rpm_mode
                           else SYSTEMD_DIR),
                "units": list(SYSTEMD_UNIT_NAMES),
                "target": "patchtrack.target",
                "package_managed": self.cfg.rpm_mode,
            },
            "admin_username": self.cfg.admin_username if self.cfg.create_admin else None,
            "sample_data": {
                "enabled": self.cfg.sample_data,
                "assets": self.cfg.sample_assets if self.cfg.sample_data else 0,
                "years": self.cfg.sample_years if self.cfg.sample_data else 0,
                "loaded": False,
                "loaded_at": None,
            },
            "verified": False,
        }
        write_file(
            self.cfg.config_dir / "install.json",
            json.dumps(metadata, indent=2, sort_keys=True) + "\n",
            self.actions, mode=0o640, gid=self.gid,
            description="created install metadata",
        )
        os.chown(self.cfg.env_file, 0, self.gid)
        info("bootstrap secrets created under " + str(self.cfg.secrets_dir))

    def _update_metadata(self, **updates) -> None:
        path = self.cfg.config_dir / "install.json"
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        data.update(updates)
        try:
            path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
            os.chmod(path, 0o640)
        except OSError:
            pass

    def mark_verified(self) -> None:
        self._update_metadata(
            verified=True,
            verified_at=_dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        )

    def install_systemd_units(self) -> None:
        if self.cfg.rpm_mode:
            step("Using the RPM-installed systemd units")
            run_command(["systemctl", "daemon-reload"])
            info("systemd units are provided by the RPM")
            return
        step("Installing the systemd units")
        for name, content in render_units(self.cfg).items():
            path = SYSTEMD_DIR / name
            if path.exists() or path.is_symlink():
                raise InstallerError(
                    f"{path} already exists; refusing to overwrite it"
                )
            self.actions.append(SystemdUnit(path))
            write_file(path, content, [], mode=0o644,
                       description=f"created systemd unit: {path}")
        run_command(["systemctl", "daemon-reload"])
        info("systemd units installed")

    def enable_services(self) -> None:
        step("Enabling the PatchTrack services")
        if self.cfg.rpm_mode:
            self.actions.append(StopPackageServices())
        units = [
            "patchtrack-migrate.service",
            "patchtrack.target",
            "patchtrack.service",
            *[f"patchtrack@{name}.service" for name in SERVICES],
            "patchtrack-backup.service",
        ]
        run_command(["systemctl", "enable", *units])
        info("services enabled at boot")

    def start_services(self) -> None:
        step("Starting PostgreSQL migrations and the PatchTrack services")
        result = run_command(
            ["systemctl", "start", "patchtrack.target"], check=False, capture=True
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            raise InstallerError(
                "could not start the PatchTrack services: "
                + (detail[-1] if detail else "systemctl failed")
            )
        info("services started")

    def load_sample_data(self) -> None:
        if not self.cfg.sample_data:
            return
        step("Loading synthetic sample data")
        info(
            f"seeding {self.cfg.sample_assets} sample servers and "
            f"{self.cfg.sample_years} years of history; every record is marked synthetic"
        )
        environment = dict(os.environ)
        environment.update({
            "PATCHTRACK_DATABASE_URL": self.cfg.database_url_value(),
            "PATCHTRACK_JWT_SECRET": self.jwt_secret,
            "PATCHTRACK_SERVICE_TOKEN": self.service_token,
            "PATCHTRACK_ENVIRONMENT": "production",
            "PATCHTRACK_SCHEDULER_ENABLED": "false",
            "PYTHONPATH": (
                f"{self.cfg.install_dir}/services/common:"
                f"{self.cfg.install_dir}/services"
            ),
        })
        result = run_command(
            [
                str(venv_python(self.cfg)),
                str(self.cfg.install_dir / "scripts" / "seed-demo.py"),
                "--assets", str(self.cfg.sample_assets),
                "--years", str(self.cfg.sample_years),
            ],
            check=False, capture=False, env=environment,
        )
        if result.returncode != 0:
            self.sample_error = f"seed-demo exited with code {result.returncode}"
            warn(
                "sample data could not be loaded; the installation itself is "
                "unaffected and will continue"
            )
            self._update_metadata(sample_data={
                "enabled": True,
                "assets": self.cfg.sample_assets,
                "years": self.cfg.sample_years,
                "loaded": False,
                "loaded_at": None,
                "error": self.sample_error,
            })
            return
        self.sample_loaded = True
        self._update_metadata(sample_data={
            "enabled": True,
            "assets": self.cfg.sample_assets,
            "years": self.cfg.sample_years,
            "loaded": True,
            "loaded_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        })
        info("sample data loaded; remove it later with uninstall.sh --purge-sample-data")

    # -- verification

    def _opener(self, with_cookies: bool = False):
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        handlers = [
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context),
        ]
        if with_cookies:
            handlers.append(urllib.request.HTTPCookieProcessor(CookieJar()))
        return urllib.request.build_opener(*handlers)

    def _get_json(self, opener, path: str, timeout: float = 10.0):
        request = urllib.request.Request(
            self.cfg.base_url + path, method="GET",
            headers={"Accept": "application/json"},
        )
        with opener.open(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def wait_for_ready(self) -> None:
        opener = self._opener()

        def ready() -> bool:
            try:
                status, body = self._get_json(opener, "/readyz", timeout=5)
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                return False
            services = body.get("services") or {}
            required = ("identity", "inventory", "compliance", "reporting")
            return (
                status == 200
                and body.get("status") == "ready"
                and all(services.get(name) == "ok" for name in required)
            )

        wait_for(ready, timeout=240, interval=5, label="the gateway and all four services")

        status, health = self._get_json(opener, "/healthz")
        if status != 200 or health.get("status") != "ok":
            raise InstallerError("gateway health endpoint did not report ok")
        request = urllib.request.Request(self.cfg.base_url + "/login", method="GET")
        with opener.open(request, timeout=10) as response:
            if response.status != 200:
                raise InstallerError("the sign-in page is not available")

    def create_administrator(self) -> None:
        if not self.cfg.create_admin:
            opener = self._opener()
            _, status = self._get_json(opener, "/api/session/status")
            if not status.get("needs_admin"):
                raise InstallerError(
                    "the platform already has an administrator; refusing to claim a fresh install"
                )
            info("no administrator created; the one-time form is available at the sign-in page")
            return

        step("Creating and verifying the first administrator")
        payload = json.dumps({
            "username": self.cfg.admin_username,
            "password": self.cfg.admin_password,
            "display_name": self.cfg.admin_display_name,
            "email": self.cfg.admin_email or None,
        }).encode("utf-8")
        opener = self._opener(with_cookies=True)
        request = urllib.request.Request(
            self.cfg.base_url + "/api/session/bootstrap",
            data=payload, method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with opener.open(request, timeout=30) as response:
                if response.status != 200:
                    raise InstallerError(
                        f"administrator creation returned HTTP {response.status}"
                    )
        except urllib.error.HTTPError as exc:
            detail = f"administrator creation failed (HTTP {exc.code})"
            try:
                body = json.loads(exc.read().decode("utf-8"))
                problem = body.get("detail")
                if isinstance(problem, str):
                    detail += f": {problem}"
                elif isinstance(problem, list):
                    messages = [
                        item.get("msg", "") for item in problem if isinstance(item, dict)
                    ]
                    messages = [message for message in messages if message]
                    if messages:
                        detail += ": " + "; ".join(messages)
            except (ValueError, UnicodeDecodeError, OSError, AttributeError):
                pass
            raise InstallerError(detail) from None
        _, session = self._get_json(opener, "/api/session/status")
        if not session.get("authenticated"):
            raise InstallerError("administrator was created but the verification sign-in failed")
        _, me = self._get_json(opener, "/api/me")
        if me.get("username") != self.cfg.admin_username:
            raise InstallerError("the verified session does not belong to the new administrator")
        if not me.get("must_change_password"):
            raise InstallerError("the first administrator was not marked for a password change")
        self.admin_created = True
        info(f"administrator '{self.cfg.admin_username}' created and verified")

    def verify_permissions(self) -> None:
        env_mode = stat.S_IMODE(self.cfg.env_file.stat().st_mode)
        if env_mode & 0o022:
            raise InstallerError(f"{self.cfg.env_file} is group- or world-writable")
        if env_mode & 0o007:
            raise InstallerError(f"{self.cfg.env_file} is accessible to other users")
        directory_mode = stat.S_IMODE(self.cfg.secrets_dir.stat().st_mode)
        if directory_mode & 0o007:
            raise InstallerError(
                f"{self.cfg.secrets_dir} is accessible to other users"
            )
        for name in ("database_url", "jwt_secret", "service_token", "secrets_key"):
            path = self.cfg.secrets_dir / name
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                raise InstallerError(f"secret file {path} is accessible to other users")
            if not path.is_file():
                raise InstallerError(f"secret file {path} is missing")

    def verify_units(self) -> None:
        for name in ("patchtrack-migrate.service", *(
            f"patchtrack@{service}.service" for service in SERVICES
        ), "patchtrack.target"):
            result = run_command(
                ["systemctl", "is-active", name], check=False, capture=True
            )
            if result.returncode != 0 or result.stdout.strip() != "active":
                raise InstallerError(f"{name} is not active")
        result = run_command(
            ["systemctl", "is-active", "patchtrack-backup.service"],
            check=False, capture=True,
        )
        if result.returncode != 0 or result.stdout.strip() != "active":
            raise InstallerError("patchtrack-backup.service is not active")

    def verify(self) -> None:
        step("Verifying the installation")
        self.verify_permissions()
        self.wait_for_ready()
        info("HTTPS gateway and all four backend services are healthy")
        self.verify_units()
        info("systemd services and the backup worker are active")
        self.create_administrator()
        self.mark_verified()

    # -- orchestration

    def run(self) -> None:
        self.install_packages()
        self.prepare_database()
        self.create_account()
        self.install_files()
        self.write_configuration()
        self.install_systemd_units()
        self.enable_services()
        self.start_services()
        self.load_sample_data()
        self.verify()
        self.completed = True

    def rollback(self) -> bool:
        if not self.actions:
            return True
        print()
        warn("Installation failed. Reversing the changes made by this installer…")
        failures: List[str] = []
        for action in reversed(self.actions):
            try:
                info(f"rollback: {action.description}")
                action.rollback()
            except Exception as exc:  # noqa: BLE001 - report and continue reversing
                failures.append(f"{action.description}: {exc}")
        print()
        if failures:
            error("Automatic rollback could not reverse every change:")
            for failure in failures:
                print(f"    - {failure}", file=sys.stderr)
            print("  Review the messages above before retrying.", file=sys.stderr)
            return False
        info("All installer changes have been reverted.")
        return True


# ------------------------------------------------------------------------ flow

def summary(cfg: Config) -> None:
    print()
    print(colour("Installation summary", "1;1"))
    print(f"    Version               : {cfg.version}")
    print(f"    Application directory : {cfg.install_dir}")
    print(f"    Configuration         : {cfg.config_dir}")
    print(f"    Data                  : {cfg.data_dir}")
    print(f"    Virtualenv            : {cfg.venv_dir}")
    print(f"    Service account       : {cfg.service_user}")
    print(f"    Database              : "
          + ("external URL" if cfg.database_url
             else f"local {cfg.db_name} as role {cfg.db_role}"))
    print(f"    Gateway bind          : {cfg.bind_address}:{cfg.gateway_port}")
    print(f"    Proxy                 : {display_proxy(cfg.proxy_url)}")
    print(f"    Installation mode     : "
          + ("RPM package" if cfg.rpm_mode else "offline" if cfg.offline else "online"))
    if cfg.wheelhouse:
        print(f"    Wheelhouse            : {cfg.wheelhouse}")
    if cfg.rpm_dir:
        print(f"    Offline RPM directory : {cfg.rpm_dir}")
    if cfg.create_admin:
        print(f"    First administrator   : {cfg.admin_username}")
    else:
        print("    First administrator   : created at first sign-in")
    if cfg.sample_data:
        print(f"    Sample data           : {cfg.sample_assets} servers, "
              f"{cfg.sample_years} years (synthetic)")
    else:
        print("    Sample data           : not loaded")
    print(f"    Public URL            : {cfg.public_url}")
    print("    On failure, every change recorded by this run is reversed automatically.")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="install.sh",
        description="Guided native PatchTrack installation with preflight checks and automatic rollback.",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="run all preflight dependency checks and exit without changing anything",
    )
    parser.add_argument(
        "--yes", action="store_true",
        help=(
            "non-interactive: use defaults and PATCHTRACK_INSTALL_* environment variables. "
            "The first administrator is only created when PATCHTRACK_INSTALL_ADMIN_PASSWORD is set."
        ),
    )
    parser.add_argument(
        "--offline", action="store_true",
        help=(
            "offline installation: do not probe the network; install Python "
            "wheels from --wheelhouse and rely on the host's local dnf repository"
        ),
    )
    parser.add_argument(
        "--wheelhouse", default=None, metavar="PATH",
        help=(
            "directory containing the wheels from deploy/requirements "
            "(implies --offline); Satellite supplies RPMs, not Python wheels"
        ),
    )
    parser.add_argument(
        "--rpm-dir", default=None, metavar="PATH",
        help=(
            "directory containing the offline bundle's RPMs (implies --offline); "
            "installs them with every dnf repository disabled. Omit it on a "
            "Satellite-connected host that has the required repositories"
        ),
    )
    parser.add_argument(
        "--rpm", action="store_true",
        help=(
            "package-installed mode used by patchtrack-setup: the application, "
            "systemd units and wheelhouse are already installed by the RPM"
        ),
    )
    parser.add_argument(
        "--database-url", default=None, metavar="URL",
        help=(
            "use an external PostgreSQL database instead of creating a local "
            "cluster; must be a postgresql+psycopg:// URL"
        ),
    )
    parser.add_argument(
        "--db-name", default=None, metavar="NAME",
        help=f"local database name (default: {DEFAULT_DB_NAME})",
    )
    parser.add_argument(
        "--db-role", default=None, metavar="ROLE",
        help=f"local database role (default: {DEFAULT_DB_ROLE})",
    )
    parser.add_argument(
        "--sample-data", action="store_true",
        help=(
            "load synthetic sample inventory and history after the services start, "
            "so the console and reports can be evaluated before the integrations "
            "are connected"
        ),
    )
    parser.add_argument(
        "--sample-assets", type=int, default=None, metavar="N",
        help=f"sample servers to create (default: {SAMPLE_DATA_ASSETS}; implies --sample-data)",
    )
    parser.add_argument(
        "--sample-years", type=int, default=None, metavar="N",
        help=f"years of synthetic history (default: {SAMPLE_DATA_YEARS}; implies --sample-data)",
    )
    parser.add_argument(
        "--allow-permissive", action="store_true",
        help="continue when SELinux is not enforcing (documented exceptions only)",
    )
    parser.add_argument(
        "--allow-unsupported-os", action="store_true",
        help="skip the RHEL/Rocky 9 and architecture requirements",
    )
    parsed = parser.parse_args(argv)
    if parsed.database_url:
        # An explicit URL is the external-database choice; the other flags are
        # then only used to describe the installation.
        pass
    return parsed


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    cfg = config_from_env(args)
    if args.database_url:
        cfg.database_url = args.database_url
    if args.db_name:
        cfg.db_name = args.db_name
    if args.db_role:
        cfg.db_role = args.db_role

    if args.check:
        print(colour("PatchTrack preflight checks", "1;1"))
        problems = validate_config(cfg)
        if problems:
            for problem in problems:
                error(problem)
            return 1
        failures, warnings = print_checks(collect_preflight(cfg))
        print()
        if failures:
            error(
                f"{failures} required check(s) failed. Address the 'how to fix' "
                "lines above and rerun --check."
            )
            return 1
        if warnings:
            warn(
                f"{warnings} warning(s); review the 'how to fix' lines above "
                "before installing."
            )
        else:
            info("All required checks passed.")
        return 0

    if not args.yes:
        if not sys.stdin.isatty():
            error("interactive input is unavailable; use --yes with PATCHTRACK_INSTALL_* variables")
            return 2
        try:
            prompt_config(cfg)
        except (UserCancelled, KeyboardInterrupt) as exc:
            print()
            if str(exc):
                error(str(exc))
            info("Installation cancelled; nothing has been changed.")
            return 130 if isinstance(exc, KeyboardInterrupt) else 2
    else:
        if not cfg.create_admin:
            info("No administrator will be created (set PATCHTRACK_INSTALL_ADMIN_PASSWORD to create one).")

    problems = validate_config(cfg)
    if problems:
        for problem in problems:
            error(problem)
        return 2

    checks = collect_preflight(cfg)
    print()
    print(colour("Preflight checks", "1;1"))
    failures, warnings = print_checks(checks)
    if failures:
        print()
        error(
            f"{failures} required precheck(s) failed; nothing has been changed. "
            "Address the 'how to fix' lines above and rerun."
        )
        return 1
    if warnings:
        print()
        warn(
            f"{warnings} warning(s) — review the 'how to fix' lines above. The "
            "installation may still work if mirrors or caches are available."
        )

    summary(cfg)
    if not args.yes and not _ask_yes_no("Proceed with the installation?", True):
        info("Installation cancelled; nothing has been changed.")
        return 0

    installer = Installer(cfg)

    def _terminate(signum, frame):  # noqa: ANN001
        raise KeyboardInterrupt

    old_term = signal.signal(signal.SIGTERM, _terminate)

    try:
        installer.run()
    except KeyboardInterrupt:
        print()
        error("Installation interrupted.")
        installer.rollback()
        return 130
    except InstallerError as exc:
        print()
        error(str(exc))
        installer.rollback()
        return 1
    except Exception as exc:  # noqa: BLE001 - unexpected failures must still roll back
        print()
        error(f"unexpected installation failure: {exc}")
        installer.rollback()
        return 1
    finally:
        signal.signal(signal.SIGTERM, old_term)

    if not installer.completed:
        return 1

    print()
    print(colour("Installation complete.", "1;32"))
    print(f"    Open {cfg.public_url} and sign in.")
    print(f"    Manage the application with: systemctl start|stop|restart patchtrack")
    print(f"    Follow the log with: journalctl -u 'patchtrack@*' -f")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
