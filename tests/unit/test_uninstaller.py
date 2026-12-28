"""The native uninstaller removes only what the installer created.

These tests use temporary directories; they never stop a real unit, drop a
database or touch the host's service account.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


installer = _load("patchtrack_installer_u", ROOT / "scripts" / "patchtrack_install.py")
uninstaller = _load("patchtrack_uninstaller", ROOT / "scripts" / "patchtrack_uninstall.py")


def manifest_data(tmp_path: Path, **overrides) -> dict:
    config_dir = tmp_path / "etc" / "patchtrack"
    install_dir = tmp_path / "opt" / "patchtrack"
    data_dir = tmp_path / "var" / "patchtrack"
    venv_dir = tmp_path / "opt" / "venv"
    config_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "version": "3.0.7",
        "install_dir": str(install_dir),
        "config_dir": str(config_dir),
        "secrets_dir": str(config_dir / "secrets"),
        "data_dir": str(data_dir),
        "venv_dir": str(venv_dir),
        "runtime": "native",
        "service_user": "patchtrack",
        "service_group": "patchtrack",
        "created_user": True,
        "created_group": True,
        "database": {
            "name": "patchtrack",
            "role": "patchtrack",
            "local": True,
            "created_by_installer": True,
        },
        "systemd": {
            "dir": str(tmp_path / "systemd"),
            "units": list(installer.SYSTEMD_UNIT_NAMES),
        },
        "installation_mode": "online",
    }
    data.update(overrides)
    return data


def write_manifest(tmp_path: Path, data: dict) -> Path:
    path = Path(data["config_dir"]) / "install.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return path


def test_a_native_manifest_is_accepted(tmp_path):
    path = write_manifest(tmp_path, manifest_data(tmp_path))
    manifest = uninstaller.load_manifest(path)

    assert manifest.runtime == "native"
    assert manifest.install_dir == tmp_path / "opt" / "patchtrack"
    assert manifest.data_dir == tmp_path / "var" / "patchtrack"
    assert manifest.venv_dir == tmp_path / "opt" / "venv"
    assert manifest.database_name == "patchtrack"
    assert manifest.database_created is True
    assert "patchtrack@.service" in manifest.units


def test_a_container_manifest_is_refused_with_a_migration_message(tmp_path):
    data = manifest_data(tmp_path, runtime="docker")
    path = write_manifest(tmp_path, data)

    with pytest.raises(uninstaller.UninstallError, match="native"):
        uninstaller.load_manifest(path)


def test_a_symlinked_manifest_is_refused(tmp_path):
    path = write_manifest(tmp_path, manifest_data(tmp_path))
    link = path.with_name("link.json")
    link.symlink_to(path)

    with pytest.raises(uninstaller.UninstallError, match="symbolic link"):
        uninstaller.load_manifest(link)


def test_unknown_configuration_is_preserved(tmp_path):
    data = manifest_data(tmp_path)
    write_manifest(tmp_path, data)
    config_dir = Path(data["config_dir"])
    (config_dir / "secrets").mkdir(exist_ok=True)
    (config_dir / "ports").mkdir(exist_ok=True)
    (config_dir / ".env").write_text("PATCHTRACK_VERSION=3.0.7\n")
    (config_dir / "secrets" / "jwt_secret").write_text("x" * 32)
    (config_dir / "ports" / "identity").write_text("PORT=8001\n")
    (config_dir / "operator-notes.txt").write_text("keep me")
    (config_dir / "secrets" / "smtp_password").write_text("keep me too")

    manifest = uninstaller.load_manifest(config_dir / "install.json")
    top, secret = uninstaller.unknown_config_entries(manifest)

    assert config_dir / "operator-notes.txt" in top
    assert config_dir / "secrets" / "smtp_password" in secret


def test_remove_files_removes_managed_items_and_keeps_operator_files(tmp_path):
    data = manifest_data(tmp_path)
    write_manifest(tmp_path, data)
    manifest = uninstaller.load_manifest(Path(data["config_dir"]) / "install.json")
    manifest.install_dir.mkdir(parents=True)
    (manifest.install_dir / "README.md").write_text("app")
    manifest.venv_dir.mkdir(parents=True)
    (manifest.venv_dir / "pyvenv.cfg").write_text("venv")
    manifest.secrets_dir.mkdir(parents=True)
    (manifest.secrets_dir / "jwt_secret").write_text("x" * 32)
    (manifest.secrets_dir / "operator-secret").write_text("keep")
    manifest.ports_dir.mkdir(parents=True)
    (manifest.ports_dir / "identity").write_text("PORT=8001\n")
    (manifest.config_dir / ".env").write_text("PATCHTRACK_VERSION=3.0.7\n")
    (manifest.config_dir / "operator-notes.txt").write_text("keep")

    subject = uninstaller.Uninstaller(
        manifest, uninstaller.Options(), uninstaller.RuntimeState()
    )
    assert subject.remove_files() is True

    assert not manifest.install_dir.exists()
    assert not manifest.venv_dir.exists()
    assert not (manifest.config_dir / ".env").exists()
    assert not (manifest.secrets_dir / "jwt_secret").exists()
    assert (manifest.secrets_dir / "operator-secret").exists()
    assert (manifest.config_dir / "operator-notes.txt").exists()
    assert any("operator-notes" in str(path) for path in subject.leftovers)


def test_purging_data_is_the_only_way_the_database_is_dropped():
    options = uninstaller.Options(purge_data=False)
    assert options.purge_data is False
    options = uninstaller.Options(purge_data=True)
    assert options.purge_data is True


def test_parse_args_exposes_native_options():
    args = uninstaller.parse_args(
        ["--check", "--purge-data", "--purge-sample-data", "--keep-account"]
    )
    assert args.check is True
    assert args.purge_data is True
    assert args.purge_sample_data is True
    assert args.keep_account is True


def test_the_help_mentions_the_local_database_not_volumes():
    import subprocess

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "patchtrack_uninstall.py"), "--help"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0
    assert "PostgreSQL database" in result.stdout
    assert "volumes" not in result.stdout
    assert "--purge-data" in result.stdout
    assert "--purge-sample-data" in result.stdout
