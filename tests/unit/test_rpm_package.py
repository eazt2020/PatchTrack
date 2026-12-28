"""The 3.1.0 RPM packaging stays complete and installable offline."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

SPEC = ROOT / "packaging" / "rpm" / "patchtrack.spec"
SETUP = ROOT / "packaging" / "rpm" / "patchtrack-setup"
BUILD = ROOT / "scripts" / "build-rpm.sh"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


installer = _load("patchtrack_installer_rpm", ROOT / "scripts" / "patchtrack_install.py")
uninstaller = _load("patchtrack_uninstaller_rpm", ROOT / "scripts" / "patchtrack_uninstall.py")


def test_the_spec_packages_every_runtime_artifact():
    text = SPEC.read_text()
    for needle in (
        "Name:           patchtrack",
        "%global _version 3.1.0",
        "Requires:       python3.12",
        "Requires:       python3.12-pip",
        "Requires:       postgresql-server",
        "Requires:       postgresql",
        "Requires:       postgresql-contrib",
        "Requires:       tzdata",
        "Requires:       ca-certificates",
        "--find-links /usr/share/patchtrack/wheels",
        "--require-hashes",
        "%{_datadir}/patchtrack/wheels",
        "%{_bindir}/patchtrack-setup",
        "/opt/patchtrack",
        "PATCHTRACK_VERSION=%{version}",
        "/etc/patchtrack/install.json",
        "rm -rf /opt/patchtrack-venv",
    ):
        assert needle in text, needle
    for unit in (
        "patchtrack.service",
        "patchtrack.target",
        "patchtrack@.service",
        "patchtrack-migrate.service",
        "patchtrack-backup.service",
    ):
        assert unit in text


def test_the_setup_wrapper_runs_the_installer_in_package_mode():
    assert SETUP.is_file()
    assert SETUP.stat().st_mode & 0o111
    text = SETUP.read_text()
    assert "/opt/patchtrack/scripts/patchtrack_install.py" in text
    assert "--rpm" in text
    assert "/usr/bin/python3.12" in text


def test_the_build_script_downloads_hashed_wheels_and_builds_an_rpm():
    assert BUILD.is_file()
    assert BUILD.stat().st_mode & 0o111
    text = BUILD.read_text()
    assert "rpmbuild" in text
    assert "pip download" in text
    assert "--require-hashes" in text
    assert "--only-binary=:all:" in text
    assert "packaging/rpm/patchtrack.spec" in text
    assert "_wheelsdir" in text
    assert "git -C \"$ROOT\" archive" in text
    assert "BUILD_FROM_WORKTREE" in text


def test_rpm_mode_uses_fixed_paths_and_the_bundled_wheelhouse(monkeypatch):
    for name in (
        "PATCHTRACK_INSTALL_OFFLINE",
        "PATCHTRACK_INSTALL_WHEELHOUSE",
        "PATCHTRACK_INSTALL_RPM_DIR",
        "PATCHTRACK_INSTALL_DIR",
        "PATCHTRACK_INSTALL_CONFIG_DIR",
        "PATCHTRACK_INSTALL_DATA_DIR",
        "PATCHTRACK_INSTALL_VENV_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = installer.config_from_env(installer.parse_args(["--rpm"]))
    assert cfg.rpm_mode is True
    assert cfg.offline is True
    assert cfg.wheelhouse == Path("/usr/share/patchtrack/wheels")
    assert cfg.install_dir == Path("/opt/patchtrack")
    assert cfg.config_dir == Path("/etc/patchtrack")
    assert cfg.data_dir == Path("/var/lib/patchtrack")
    assert cfg.venv_dir == Path("/opt/patchtrack-venv")
    assert installer.validate_config(cfg) == []


def test_rpm_mode_skips_dnf_and_unit_file_installation(tmp_path, monkeypatch):
    import types

    calls = []
    monkeypatch.setattr(
        installer, "run_command",
        lambda args, **kwargs: (calls.append(list(args))
                                or types.SimpleNamespace(returncode=0, stdout="", stderr="")),
    )
    verified = []
    subject = installer.Installer(installer.Config(rpm_mode=True, offline=True))
    monkeypatch.setattr(subject, "_verify_installed_tools", lambda: verified.append(True))
    monkeypatch.setattr(
        installer, "write_file",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("wrote a unit")),
    )

    subject.install_packages()
    subject.install_systemd_units()

    assert verified == [True]
    assert ["systemctl", "daemon-reload"] in calls
    assert not any(call[:2] == ["dnf", "-y"] for call in calls)


def test_rpm_mode_does_not_take_ownership_of_the_application_tree(tmp_path, monkeypatch):
    install_dir = tmp_path / "opt" / "patchtrack"
    venv_dir = tmp_path / "opt" / "venv"
    install_dir.mkdir(parents=True)
    cfg = installer.Config(
        rpm_mode=True, offline=True,
        install_dir=install_dir, venv_dir=venv_dir,
    )
    subject = installer.Installer(cfg)
    monkeypatch.setattr(installer, "create_venv", lambda cfg: venv_dir / "bin" / "python")
    monkeypatch.setattr(installer, "install_requirements", lambda cfg: None)

    subject.install_files()

    removed = [
        action.path for action in subject.actions
        if isinstance(action, installer.RemoveTree)
    ]
    assert install_dir not in removed
    assert venv_dir in removed


def test_package_managed_manifest_is_recognised(tmp_path):
    config_dir = tmp_path / "etc" / "patchtrack"
    config_dir.mkdir(parents=True)
    data = {
        "version": "3.1.0",
        "install_dir": str(tmp_path / "opt" / "patchtrack"),
        "config_dir": str(config_dir),
        "secrets_dir": str(config_dir / "secrets"),
        "data_dir": str(tmp_path / "var" / "patchtrack"),
        "venv_dir": str(tmp_path / "opt" / "venv"),
        "runtime": "native",
        "package_managed": True,
        "database": {"name": "patchtrack", "role": "patchtrack", "local": True},
        "systemd": {
            "dir": "/usr/lib/systemd/system",
            "units": ["patchtrack.target"],
            "package_managed": True,
        },
    }
    path = config_dir / "install.json"
    path.write_text(json.dumps(data))
    manifest = uninstaller.load_manifest(path)
    assert manifest.package_managed is True
    assert manifest.systemd_dir == Path("/usr/lib/systemd/system")


def test_the_uninstaller_refuses_an_rpm_managed_installation(tmp_path, capsys):
    config_dir = tmp_path / "etc" / "patchtrack"
    config_dir.mkdir(parents=True)
    data = {
        "version": "3.1.0",
        "install_dir": str(tmp_path / "opt" / "patchtrack"),
        "config_dir": str(config_dir),
        "secrets_dir": str(config_dir / "secrets"),
        "data_dir": str(tmp_path / "var" / "patchtrack"),
        "venv_dir": str(tmp_path / "opt" / "venv"),
        "runtime": "native",
        "package_managed": True,
        "database": {"name": "patchtrack", "role": "patchtrack", "local": True},
        "systemd": {
            "dir": "/usr/lib/systemd/system",
            "units": ["patchtrack.target"],
            "package_managed": True,
        },
    }
    (config_dir / "install.json").write_text(json.dumps(data))

    assert uninstaller.main(["--config-dir", str(config_dir)]) == 1
    assert "dnf remove patchtrack" in capsys.readouterr().err


def test_the_release_version_is_consistent():
    assert installer.DEFAULT_VERSION == "3.1.0"
    assert "PATCHTRACK_VERSION=3.1.0" in (ROOT / ".env.example").read_text()
    assert "v3.1.0" in (ROOT / "services" / "gateway" / "static" / "app.html").read_text()
    assert "%global _version 3.1.0" in SPEC.read_text()
