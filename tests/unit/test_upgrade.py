"""The native upgrader refuses unsafe inputs and prepares a reversible swap.

These tests use temporary directories and never stop a unit, dump a real
database or replace an installed tree.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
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


installer = _load("patchtrack_installer_up", ROOT / "scripts" / "patchtrack_install.py")
uninstaller = _load("patchtrack_uninstaller_up", ROOT / "scripts" / "patchtrack_uninstall.py")
upgrade = _load("patchtrack_upgrader", ROOT / "scripts" / "patchtrack_upgrade.py")


def manifest_data(tmp_path: Path, **overrides) -> dict:
    config_dir = tmp_path / "etc" / "patchtrack"
    config_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "version": "3.0.7",
        "install_dir": str(tmp_path / "opt" / "patchtrack"),
        "config_dir": str(config_dir),
        "secrets_dir": str(config_dir / "secrets"),
        "data_dir": str(tmp_path / "var" / "patchtrack"),
        "venv_dir": str(tmp_path / "opt" / "venv"),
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


def test_upgrade_version_must_change_and_cannot_downgrade():
    assert upgrade.validate_upgrade_version("3.0.7", "3.1.0") is None
    assert upgrade.validate_upgrade_version("3.1.0", "3.2.0") is None
    assert upgrade.validate_upgrade_version("3.0.7", "") is not None
    assert upgrade.validate_upgrade_version("3.0.7", "3.0.7") is not None
    assert upgrade.validate_upgrade_version("3.0.7", "3.0.6") is not None
    assert upgrade.validate_upgrade_version("3.0.7", "not-a-version") is not None


def test_upgrade_only_starts_from_a_published_release():
    assert upgrade.validate_published_source_version("3.0.7") is None
    assert upgrade.validate_published_source_version("3.1.0") is None
    assert upgrade.validate_published_source_version("3.0.3") is None
    assert "withdrawn" in upgrade.validate_published_source_version("3.0.5")
    assert "not a published release" in upgrade.validate_published_source_version("3.0.6")


def test_withdrawn_release_cannot_be_an_upgrade_target():
    assert upgrade.validate_upgrade_version("3.0.7", "3.0.5") is not None


def test_version_key_compares_numeric_parts():
    assert upgrade.version_key("3.0.7") == (3, 0, 7)
    assert upgrade.version_key("3.0.10") > upgrade.version_key("3.0.9")


def test_env_version_is_replaced_in_place_preserving_mode_and_other_lines(tmp_path):
    env = tmp_path / ".env"
    env.write_text("PATCHTRACK_LOG_LEVEL=info\nPATCHTRACK_VERSION=3.0.7\n")
    env.chmod(0o640)

    upgrade.replace_env_version(env, "3.1.0")

    assert env.read_text() == (
        "PATCHTRACK_LOG_LEVEL=info\nPATCHTRACK_VERSION=3.1.0\n"
    )
    assert stat.S_IMODE(env.stat().st_mode) == 0o640


def test_env_version_is_appended_when_the_installer_did_not_write_it(tmp_path):
    env = tmp_path / ".env"
    env.write_text("PATCHTRACK_LOG_LEVEL=info\n")

    upgrade.replace_env_version(env, "3.1.0")

    assert env.read_text().endswith("PATCHTRACK_VERSION=3.1.0\n")


def test_read_env_ignores_comments_and_unquotes_values(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n"
        "PATCHTRACK_BIND_ADDRESS=0.0.0.0\n"
        "HTTP_PROXY='http://proxy.example.com:3128'\n"
        "EXPORTED=\"quoted value\"\n"
        "EMPTY=\n"
    )

    values = upgrade.read_env(env)

    assert values["PATCHTRACK_BIND_ADDRESS"] == "0.0.0.0"
    assert values["HTTP_PROXY"] == "http://proxy.example.com:3128"
    assert values["EXPORTED"] == "quoted value"
    assert values["EMPTY"] == ""


def test_probe_url_uses_the_bind_address_and_tls_setting(tmp_path):
    data = manifest_data(tmp_path)
    write_manifest(tmp_path, data)

    env = Path(data["config_dir"]) / ".env"
    env.write_text(
        "PATCHTRACK_BIND_ADDRESS=0.0.0.0\n"
        "PATCHTRACK_GATEWAY_PORT=8443\n"
        "PATCHTRACK_TLS_ENABLED=true\n"
    )
    assert upgrade.probe_url(uninstaller.load_manifest(Path(data["config_dir"]) / "install.json")) == (
        "https://127.0.0.1:8443"
    )

    env.write_text(
        "PATCHTRACK_BIND_ADDRESS=192.0.2.10\n"
        "PATCHTRACK_GATEWAY_PORT=8080\n"
        "PATCHTRACK_TLS_ENABLED=false\n"
    )
    assert upgrade.probe_url(uninstaller.load_manifest(Path(data["config_dir"]) / "install.json")) == (
        "http://192.0.2.10:8080"
    )


def test_staging_paths_sit_beside_the_installed_tree_and_venv(tmp_path):
    install_dir = tmp_path / "opt" / "patchtrack"
    venv_dir = tmp_path / "opt" / "venv"

    staging, previous, previous_venv = upgrade.staging_paths(install_dir, venv_dir)

    assert staging == tmp_path / "opt" / "patchtrack.upgrade-new"
    assert previous == tmp_path / "opt" / "patchtrack.upgrade-old"
    assert previous_venv == tmp_path / "opt" / "venv.upgrade-old"


def test_admin_url_points_at_the_maintenance_database():
    assert upgrade.admin_url(
        "postgresql+psycopg://role:pw@127.0.0.1:5432/patchtrack?sslmode=prefer"
    ) == "postgresql://role:pw@127.0.0.1:5432/postgres?sslmode=prefer"


def test_backup_must_not_live_inside_the_application_tree(tmp_path):
    data = manifest_data(tmp_path)
    write_manifest(tmp_path, data)
    manifest = uninstaller.load_manifest(Path(data["config_dir"]) / "install.json")
    args = upgrade.parse_args(
        [
            "--config-dir", str(Path(data["config_dir"])),
            "--source-dir", str(tmp_path / "source"),
            "--backup-dir", str(manifest.install_dir / "backups"),
            "--version", "3.1.0",
        ]
    )

    with pytest.raises(upgrade.UpgradeError, match="must not be inside"):
        upgrade.build_context(args)


def _tree(root: Path, entries: dict[str, str]) -> Path:
    for relative, content in entries.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


def test_tree_comparison_accepts_an_exact_release_copy(tmp_path):
    source = _tree(tmp_path / "source", {
        "README.md": "readme",
        "services/app.py": "code",
    })
    installed = _tree(tmp_path / "installed", {
        "README.md": "readme",
        "services/app.py": "code",
    })
    assert upgrade.tree_differences(source, installed) == []


def test_tree_comparison_reports_missing_differing_and_stale_files(tmp_path):
    source = _tree(tmp_path / "source", {
        "README.md": "readme",
        "services/app.py": "new code",
        "services/new.py": "new",
    })
    installed = _tree(tmp_path / "installed", {
        "README.md": "readme",
        "services/app.py": "old code",
        "services/stale.py": "stale",
    })

    problems = upgrade.tree_differences(source, installed)

    assert any("missing from the installation: services/new.py" in item for item in problems)
    assert any("left over from an earlier release: services/stale.py" in item for item in problems)
    assert any("content differs: services/app.py" in item for item in problems)


def test_tree_comparison_ignores_runtime_state_and_secrets(tmp_path):
    source = _tree(tmp_path / "source", {
        ".env.example": "example",
        "services/app.py": "code",
    })
    installed = _tree(tmp_path / "installed", {
        ".env.example": "example",
        ".env": "secret",
        "services/app.py": "code",
        ".runtime/cert.pem": "generated",
    })

    assert upgrade.tree_differences(source, installed) == []


def test_upgrade_help_is_safe_to_run_without_root():
    import subprocess

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "patchtrack_upgrade.py"), "--help"],
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0
    assert "--version" in result.stdout
    assert "--check" in result.stdout
    assert "--backup-dir" in result.stdout
    assert "container" not in result.stdout.lower()
    assert "compose" not in result.stdout.lower()
