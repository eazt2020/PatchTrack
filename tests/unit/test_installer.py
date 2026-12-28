"""The guided installer checks inputs before it changes the host.

These tests exercise the pure validation, native unit rendering, environment
rendering and rollback ordering. They do not install packages, start services
or touch the host; the destructive path belongs to the installer's own
preflight and is covered by ``install.sh --check`` on a target host.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "patchtrack_installer", ROOT / "scripts" / "patchtrack_install.py"
)
assert SPEC and SPEC.loader
installer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = installer
SPEC.loader.exec_module(installer)


def test_installer_validates_the_gateway_bind_address():
    assert installer.validate_bind("0.0.0.0") is None
    assert installer.validate_bind("192.0.2.10") is None
    assert installer.validate_bind("999.0.0.1") is not None
    assert installer.validate_bind("patchtrack.example.com") is not None
    assert installer.validate_bind("::") is not None


def test_installer_validates_the_gateway_port():
    assert installer.validate_port("8005") is None
    assert installer.validate_port("1") is None
    assert installer.validate_port("0") is not None
    assert installer.validate_port("65536") is not None
    assert installer.validate_port("http") is not None


def test_installer_validates_the_certificate_name_and_accounts():
    assert installer.validate_hostname("patchtrack.example.com") is None
    assert installer.validate_hostname("patchtrack") is None
    assert installer.validate_hostname("bad_name.example.com") is not None
    assert installer.validate_service_user("patchtrack") is None
    assert installer.validate_service_user("PatchTrack") is not None
    assert installer.validate_service_user("root") is not None
    assert installer.validate_admin_username("admin.user") is None
    assert installer.validate_admin_username("ab") is not None


def test_installer_rejects_email_domains_the_identity_service_refuses():
    assert installer.validate_email("") is None
    assert installer.validate_email("admin@example.com") is None
    assert installer.validate_email("admin@corp.example") is None
    for value in (
        "admin@example.invalid",
        "admin@host.local",
        "admin@example.test",
        "admin@example.localhost",
        "admin@node.onion",
        "admin@1.2.3.4.arpa",
    ):
        assert installer.validate_email(value) is not None, value


def test_installer_refuses_to_install_over_its_own_source_tree():
    problem = installer.validate_install_path(str(ROOT), "install directory")
    assert problem is not None
    assert "source directory" in problem


def test_installer_refuses_a_non_empty_target_directory(tmp_path):
    install_dir = tmp_path / "opt" / "patchtrack"
    install_dir.mkdir(parents=True)
    (install_dir / "keep.txt").write_text("user data")
    config_dir = tmp_path / "etc" / "patchtrack"

    cfg = installer.Config(install_dir=install_dir, config_dir=config_dir)
    checks = installer.target_path_checks(cfg)

    failed = [check for check in checks if not check.ok]
    assert any("not empty" in check.detail for check in failed)


def test_generated_environment_contains_no_bootstrap_secret():
    cfg = installer.Config()
    text = installer.build_env(cfg, "patchtrack")

    assert "PATCHTRACK_JWT_SECRET=\n" not in text
    assert "PATCHTRACK_SERVICE_TOKEN=\n" not in text
    assert "PATCHTRACK_DATABASE_URL=\n" not in text
    assert "PATCHTRACK_DATABASE_URL_FILE=/etc/patchtrack/secrets/database_url" in text
    assert "PATCHTRACK_JWT_SECRET_FILE=/etc/patchtrack/secrets/jwt_secret" in text
    assert "CHANGE_ME" not in text
    assert "PATCHTRACK_BIND_ADDRESS=0.0.0.0" in text
    assert "PATCHTRACK_TLS_ENABLED=true" in text
    assert "PATCHTRACK_IDENTITY_URL=http://127.0.0.1:8001" in text
    assert "docker" not in text.lower()
    assert "compose" not in text.lower()


def test_generated_ports_bind_backends_to_loopback_and_gateway_to_the_public_address():
    cfg = installer.Config(bind_address="192.0.2.10", gateway_port=8443)
    ports = installer.build_ports(cfg)

    for service, port in installer.BACKEND_PORTS.items():
        assert ports[service] == f"PORT={port}\nHOST=127.0.0.1\n"
    assert ports["gateway"] == "PORT=8443\nHOST=192.0.2.10\n"


def test_native_systemd_units_are_rendered_for_the_installation(tmp_path):
    cfg = installer.Config(
        install_dir=tmp_path / "opt" / "patchtrack",
        config_dir=tmp_path / "etc" / "patchtrack",
        data_dir=tmp_path / "var" / "patchtrack",
        venv_dir=tmp_path / "opt" / "venv",
        service_user="patchtrack",
    )
    units = installer.render_units(cfg)

    assert set(units) == {
        "patchtrack.service",
        "patchtrack.target",
        "patchtrack@.service",
        "patchtrack-migrate.service",
        "patchtrack-backup.service",
    }
    instance = units["patchtrack@.service"]
    assert "Type=simple" in instance
    assert f"User={cfg.service_user}" in instance
    assert f"EnvironmentFile={cfg.env_file}" in instance
    assert f"EnvironmentFile={cfg.ports_dir}/%i" in instance
    assert f"ExecStart={cfg.venv_dir}/bin/python -m patchtrack_common.serve" in instance
    assert "--host ${HOST} --port ${PORT}" in instance
    assert f"ReadWritePaths={cfg.data_dir}" in instance
    assert "NoNewPrivileges=true" in instance
    assert "ProtectSystem=strict" in instance

    target = units["patchtrack.target"]
    for service in installer.SERVICES:
        assert f"patchtrack@{service}.service" in target
    assert "patchtrack-backup.service" in target

    app = units["patchtrack.service"]
    assert "ExecStart=/usr/bin/systemctl start patchtrack.target" in app

    backup = units["patchtrack-backup.service"]
    assert f"ExecStart={cfg.install_dir}/deploy/backup/backup-worker.sh" in backup

    for text in units.values():
        assert installer.SYSTEMD_UNIT_MARKER in text
        assert "docker" not in text.lower()
        assert "compose" not in text.lower()
        assert "podman" not in text.lower()


def test_systemd_unit_ownership_requires_the_marker_and_the_install_path(tmp_path):
    install_dir = tmp_path / "opt" / "patchtrack"
    text = installer.render_instance_unit(
        installer.Config(install_dir=install_dir)
    )
    assert installer.systemd_unit_is_installer_owned(text, install_dir)
    assert not installer.systemd_unit_is_installer_owned(
        text, tmp_path / "opt" / "elsewhere"
    )
    assert not installer.systemd_unit_is_installer_owned(
        "[Unit]\nDescription=Something else\n", install_dir
    )


def test_installer_validates_the_proxy_and_bypass_list():
    assert installer.validate_proxy("") is None
    assert installer.validate_proxy("http://proxy.example.com:3128") is None
    assert installer.validate_proxy("https://user:pass@proxy.example.com") is None
    assert installer.validate_proxy("socks5://proxy.example.com:1080") is not None
    assert installer.validate_proxy("http://") is not None
    assert installer.validate_proxy("http://proxy.example.com/path") is not None
    assert installer.validate_proxy("http://proxy.example.com:0") is not None
    assert installer.validate_proxy("http://proxy example.com") is not None
    assert installer.validate_proxy('http://proxy/"quoted"') is not None

    assert installer.validate_no_proxy("") is None
    assert installer.validate_no_proxy("localhost,127.0.0.1,*.example.com") is None
    assert installer.validate_no_proxy("localhost,,postgres") is not None
    assert installer.validate_no_proxy("local host") is not None


def test_installer_validates_the_database_url():
    assert installer.validate_database_url("") is None
    assert installer.validate_database_url(
        "postgresql+psycopg://patchtrack:pw@127.0.0.1:5432/patchtrack?sslmode=prefer"
    ) is None
    assert installer.validate_database_url(
        "postgresql://patchtrack:pw@127.0.0.1:5432/patchtrack"
    ) is not None
    assert installer.validate_database_url(
        "postgresql+psycopg://patchtrack:pw@127.0.0.1:5432"
    ) is not None


def test_proxy_display_never_shows_credentials():
    assert installer.display_proxy("") == "direct access"
    assert installer.display_proxy("http://proxy.example.com:3128") == (
        "http://proxy.example.com:3128"
    )
    hidden = installer.display_proxy("http://user:secret@proxy.example.com:8080")
    assert hidden == "http://***@proxy.example.com:8080"
    assert "secret" not in hidden


def test_generated_environment_applies_the_proxy_to_the_services():
    cfg = installer.Config(
        proxy_url="http://user:secret@proxy.example.com:3128",
        no_proxy="localhost,127.0.0.1",
    )
    text = installer.build_env(cfg, "patchtrack")

    assert "HTTP_PROXY='http://user:secret@proxy.example.com:3128'" in text
    assert "HTTPS_PROXY='http://user:secret@proxy.example.com:3128'" in text
    assert "NO_PROXY='localhost,127.0.0.1'" in text
    assert "PATCHTRACK_JWT_SECRET_FILE=" in text
    assert "HTTP_PROXY" not in installer.build_env(installer.Config(), "patchtrack")


def test_command_environment_is_unchanged_without_a_proxy(monkeypatch):
    monkeypatch.setenv("PATCHTRACK_INSTALL_TEST", "kept")
    assert installer.command_environment(installer.Config()) is None

    cfg = installer.Config(proxy_url="http://proxy.example.com:3128")
    environment = installer.command_environment(cfg)
    assert environment["PATCHTRACK_INSTALL_TEST"] == "kept"
    assert environment["HTTPS_PROXY"] == "http://proxy.example.com:3128"
    assert environment["http_proxy"] == "http://proxy.example.com:3128"


def test_probe_uses_loopback_when_the_gateway_is_published_on_all_interfaces():
    cfg = installer.Config(bind_address="0.0.0.0", gateway_port=8443)
    assert cfg.probe_host == "127.0.0.1"
    assert cfg.base_url == "https://127.0.0.1:8443"

    cfg = installer.Config(bind_address="192.0.2.10", gateway_port=8443)
    assert cfg.probe_host == "192.0.2.10"


def test_the_database_url_uses_the_generated_password_for_a_local_cluster():
    cfg = installer.Config(db_name="patchtrack", db_role="patchtrack")
    cfg.db_password = "abc123"
    assert cfg.database_url_value() == (
        "postgresql+psycopg://patchtrack:abc123@127.0.0.1:5432/"
        "patchtrack?sslmode=prefer"
    )

    cfg.database_url = "postgresql+psycopg://other@db.example/patchtrack"
    assert cfg.database_url_value() == cfg.database_url


def test_rollback_runs_actions_in_reverse_order():
    class Recording(installer.RollbackAction):
        def __init__(self, label, calls):
            self.label = label
            self.calls = calls

        def rollback(self):
            self.calls.append(self.label)

    calls = []
    subject = installer.Installer(installer.Config())
    subject.actions = [
        Recording("directory", calls),
        Recording("files", calls),
        Recording("services", calls),
    ]

    assert subject.rollback() is True
    assert calls == ["services", "files", "directory"]


def test_rollback_stops_before_removing_protected_paths():
    with pytest.raises(installer.InstallerError):
        installer.remove_tree(Path("/etc"))


def test_removing_the_instance_template_stops_every_instance(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        import types
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(installer, "run_command", fake_run)
    monkeypatch.setattr(installer, "SYSTEMD_DIR", Path("/tmp/systemd"))
    action = installer.SystemdUnit(Path("/tmp/systemd/patchtrack@.service"))
    action.rollback()

    stopped = [call for call in calls if call[:2] == ["systemctl", "disable"]]
    assert len(stopped) == len(installer.SERVICES)
    assert {
        call[3] for call in stopped
    } == {f"patchtrack@{name}.service" for name in installer.SERVICES}


class _FakeGateway:
    """A minimal HTTPS stand-in for the gateway's bootstrap endpoints."""

    def __init__(self, me_username="admin"):
        self.me_username = me_username
        self.seen = {}

    def handler(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, code, body, headers=()):
                data = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/api/session/status":
                    if "patchtrack_session=" in (self.headers.get("Cookie") or ""):
                        self._send(200, {"authenticated": True, "needs_admin": False})
                    else:
                        self._send(200, {"authenticated": False, "needs_admin": True})
                elif self.path == "/api/me":
                    self._send(200, {
                        "username": parent.me_username,
                        "must_change_password": True,
                    })
                else:
                    self._send(404, {"detail": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                parent.seen["payload"] = json.loads(self.rfile.read(length))
                self._send(200, {"status": "ok"}, [
                    ("Set-Cookie", "patchtrack_session=test; Secure; HttpOnly; Path=/"),
                ])

        return Handler


@pytest.fixture
def fake_gateway(tmp_path):
    import ssl
    import subprocess
    import threading
    from http.server import ThreadingHTTPServer

    if not shutil.which("openssl"):
        pytest.skip("openssl is required to generate the test certificate")
    cert = tmp_path / "gateway.crt"
    key = tmp_path / "gateway.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1",
        ],
        check=True, capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))

    servers = []

    def start(me_username="admin"):
        gateway = _FakeGateway(me_username)
        server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.handler())
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
        cfg = installer.Config(
            bind_address="127.0.0.1",
            gateway_port=server.server_address[1],
            admin_username="admin",
            admin_password="a-sufficiently-long-password",
            create_admin=True,
        )
        return gateway, cfg

    yield start

    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_installer_verifies_the_new_administrator_session(fake_gateway):
    gateway, cfg = fake_gateway()
    subject = installer.Installer(cfg)

    subject.create_administrator()

    assert subject.admin_created is True
    assert gateway.seen["payload"]["username"] == "admin"
    assert gateway.seen["payload"]["password"] == "a-sufficiently-long-password"


def test_installer_fails_when_the_verified_session_is_not_the_new_admin(fake_gateway):
    _, cfg = fake_gateway(me_username="someone-else")
    subject = installer.Installer(cfg)

    with pytest.raises(installer.InstallerError, match="does not belong"):
        subject.create_administrator()
    assert subject.admin_created is False


def test_installer_help_is_safe_to_run_without_root():
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "patchtrack_install.py"), "--help"],
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0
    assert "--check" in result.stdout
    assert "--yes" in result.stdout
    assert "--offline" in result.stdout
    assert "--database-url" in result.stdout


def test_installer_accepts_native_options():
    args = installer.parse_args(
        ["--offline", "--wheelhouse", "/srv/wheels", "--database-url",
         "postgresql+psycopg://patchtrack@db.example/patchtrack", "--check"]
    )

    assert args.offline is True
    assert args.wheelhouse == "/srv/wheels"
    assert args.database_url == (
        "postgresql+psycopg://patchtrack@db.example/patchtrack"
    )


def test_installer_accepts_the_air_gap_rpm_directory():
    args = installer.parse_args(
        ["--offline", "--wheelhouse", "/srv/wheels", "--rpm-dir", "/srv/rpms"]
    )
    assert args.rpm_dir == "/srv/rpms"
    assert args.wheelhouse == "/srv/wheels"

    env = {
        "PATCHTRACK_INSTALL_RPM_DIR": "/bundle/rpms",
        "PATCHTRACK_INSTALL_WHEELHOUSE": "/bundle/wheels",
    }
    import os
    old = {name: os.environ.get(name) for name in env}
    try:
        os.environ.update(env)
        cfg = installer.config_from_env(installer.parse_args(["--yes"]))
        assert cfg.rpm_dir == Path("/bundle/rpms")
        assert cfg.wheelhouse == Path("/bundle/wheels")
        assert cfg.offline is True
    finally:
        for name, value in old.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_offline_rpm_checks_require_every_component(tmp_path):
    cfg = installer.Config(rpm_dir=tmp_path / "rpms", offline=True)
    cfg.rpm_dir.mkdir()
    for name in (
        "python3.12-3.12.11-1.el9.x86_64.rpm",
        "python3.12-pip-3.12.11-1.el9.x86_64.rpm",
        "postgresql-server-16.9-1.el9.x86_64.rpm",
        "postgresql-16.9-1.el9.x86_64.rpm",
        "postgresql-contrib-16.9-1.el9.x86_64.rpm",
        "tzdata-2026e-1.el9.noarch.rpm",
        "ca-certificates-2026.2.92-1.el9.noarch.rpm",
    ):
        (cfg.rpm_dir / name).write_text("rpm")
    checks = installer.local_rpm_checks(cfg)
    assert checks and all(check.ok for check in checks)

    (cfg.rpm_dir / "postgresql-contrib-16.9-1.el9.x86_64.rpm").unlink()
    checks = installer.local_rpm_checks(cfg)
    failed = [check for check in checks if not check.ok]
    assert any("PostgreSQL contrib" in check.name for check in failed)


def test_a_missing_offline_rpm_directory_is_reported(tmp_path):
    cfg = installer.Config(rpm_dir=tmp_path / "missing", offline=True)
    checks = installer.local_rpm_checks(cfg)
    assert len(checks) == 1
    assert checks[0].ok is False


def test_local_rpm_install_disables_every_repository(tmp_path, monkeypatch):
    import types

    rpm_dir = tmp_path / "rpms"
    rpm_dir.mkdir()
    names = [
        "python3.12-3.12.11-1.el9.x86_64.rpm",
        "python3.12-pip-3.12.11-1.el9.x86_64.rpm",
        "postgresql-server-16.9-1.el9.x86_64.rpm",
        "postgresql-16.9-1.el9.x86_64.rpm",
        "postgresql-contrib-16.9-1.el9.x86_64.rpm",
        "tzdata-2026e-1.el9.noarch.rpm",
        "ca-certificates-2026.2.92-1.el9.noarch.rpm",
    ]
    for name in names:
        (rpm_dir / name).write_text("rpm")

    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(installer, "run_command", fake_run)
    monkeypatch.setattr(installer, "latest_dnf_transaction", lambda: None)
    monkeypatch.setattr(installer, "find_python", lambda: "/usr/bin/python3.12")
    monkeypatch.setattr(installer, "command_exists", lambda name: True)

    subject = installer.Installer(
        installer.Config(rpm_dir=rpm_dir, offline=True)
    )
    subject.install_local_packages()

    assert calls
    command = calls[0]
    assert command[:4] == ["dnf", "-y", "--disablerepo=*", "--noplugins"]
    assert command[4] == "--setopt=install_weak_deps=False"
    assert command[5] == "install"
    assert {Path(item).name for item in command[6:]} == set(names)


def test_the_offline_bundle_builder_covers_release_wheels_and_rpms():
    script = ROOT / "scripts" / "build-offline-bundle.sh"
    assert script.is_file()
    assert script.stat().st_mode & 0o111
    text = script.read_text()
    assert "pip download" in text
    assert "--require-hashes" in text
    assert "dnf download" in text
    assert "--resolve --alldeps" in text
    assert "postgresql-contrib" in text
    assert "INSTALL.txt" in text
    assert "SHA256SUMS" in text
    assert "--rpm-dir" in text
    assert "docker" not in text.lower()


def test_installer_accepts_sample_data_options():
    args = installer.parse_args(
        ["--yes", "--sample-assets", "250", "--sample-years", "3"]
    )
    assert args.sample_data is False
    assert args.sample_assets == 250
    assert args.sample_years == 3

    args = installer.parse_args(["--yes", "--sample-data"])
    assert args.sample_data is True


def test_installer_reads_native_configuration_from_the_environment(monkeypatch):
    monkeypatch.setenv("PATCHTRACK_INSTALL_SAMPLE_DATA", "yes")
    monkeypatch.setenv("PATCHTRACK_INSTALL_SAMPLE_ASSETS", "500")
    monkeypatch.setenv("PATCHTRACK_INSTALL_SAMPLE_YEARS", "2")
    monkeypatch.setenv("PATCHTRACK_INSTALL_DATA_DIR", "/srv/patchtrack-data")

    cfg = installer.config_from_env(installer.parse_args(["--yes"]))

    assert cfg.sample_data is True
    assert cfg.sample_assets == 500
    assert cfg.sample_years == 2
    assert cfg.data_dir == Path("/srv/patchtrack-data")


def test_sample_data_options_imply_sample_data_and_are_validated(monkeypatch):
    monkeypatch.delenv("PATCHTRACK_INSTALL_SAMPLE_DATA", raising=False)
    cfg = installer.config_from_env(
        installer.parse_args(["--yes", "--sample-assets", "25"])
    )
    assert cfg.sample_data is True
    assert installer.validate_config(cfg) == []

    cfg.sample_assets = 0
    assert any("sample server count" in item for item in installer.validate_config(cfg))
    cfg.sample_assets = installer.MAX_SAMPLE_ASSETS + 1
    assert any("sample server count" in item for item in installer.validate_config(cfg))

    cfg = installer.Config(sample_data=True, sample_years=0)
    assert any("sample history years" in item for item in installer.validate_config(cfg))


def test_preflight_output_includes_remediation_only_for_problems(capsys):
    checks = [
        installer.Check(
            "memory", False, "1 GiB",
            remediation="Allocate at least 4 GiB.",
        ),
        installer.Check(
            "package repository", True, "not reachable",
            required=False, warning=True,
            remediation="Use a proxy or an offline wheelhouse.",
        ),
        installer.Check(
            "CPU", True, "4 vCPU", remediation="This line should not be printed.",
        ),
    ]

    failures, warnings = installer.print_checks(checks)
    output = capsys.readouterr().out

    assert (failures, warnings) == (1, 1)
    assert "how to fix: Allocate at least 4 GiB." in output
    assert "note: Use a proxy or an offline wheelhouse." in output
    assert "This line should not be printed." not in output


def test_the_requirements_live_outside_the_removed_container_directory():
    requirements = ROOT / "deploy" / "requirements"
    assert (requirements / "requirements.txt").is_file()
    assert (requirements / "requirements.lock.txt").is_file()
    assert (requirements / "requirements-dev.txt").is_file()
    assert not (ROOT / "deploy" / "container").exists()
    assert not (ROOT / "docker-compose.yml").exists()
    assert not (ROOT / "docker-compose.secrets.yml").exists()


def test_runtime_requirements_are_exactly_pinned_and_hashed():
    requirements = ROOT / "deploy" / "requirements"
    direct = [
        line.strip() for line in (requirements / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert direct
    for line in direct:
        assert "==" in line, line
    lock = (requirements / "requirements.lock.txt").read_text()
    assert "--hash=sha256:" in lock
    assert "fastapi==" in lock
