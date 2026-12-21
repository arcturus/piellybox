"""jellyfin.py: the optional jellyfin_address pin (health check + Chromium
rule), and its plumbing through config, piellybox-config and the image."""
import http.server
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "control_app"))

import jellyfin  # noqa: E402


# ---------------------------------------------------------------------------
# Chromium --host-resolver-rules
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("url,address,rule", [
    ("https://jellyfin.lab.example", "100.117.0.26", "MAP jellyfin.lab.example 100.117.0.26"),
    ("http://media.example:8096/web", "100.64.0.7", "MAP media.example 100.64.0.7"),
    ("https://jf.example", "fd7a:115c:a1e0::1", "MAP jf.example [fd7a:115c:a1e0::1]"),
    ("https://jf.example", "", ""),                 # not configured
    ("https://jf.example", "not-an-ip", ""),        # never hand Chromium junk
    ("not a url", "100.64.0.7", ""),                # no host to map
])
def test_host_resolver_rule(url, address, rule):
    assert jellyfin.host_resolver_rule(url, address) == rule


def test_chromium_rule_cli_reads_the_config(tmp_path):
    (tmp_path / "config.yaml").write_text(
        'jellyfin_url: https://jellyfin.lab.example\njellyfin_address: "100.117.0.26"\n')
    out = subprocess.run(
        [sys.executable, str(ROOT / "src/control_app/jellyfin.py"), "chromium-rule"],
        env={**os.environ, "PIELLYBOX_CONFIG_DIR": str(tmp_path)},
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout
    assert out.strip() == "MAP jellyfin.lab.example 100.117.0.26"


# ---------------------------------------------------------------------------
# health check at a pinned address
# ---------------------------------------------------------------------------
@pytest.fixture
def health_server():
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Host")))
            self.send_response(200 if self.path == "/health" else 404)
            self.end_headers()
            self.wfile.write(b"Healthy")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], seen
    srv.shutdown()


def test_reachable_connects_to_the_pinned_address_with_the_real_host(health_server):
    port, seen = health_server
    # .invalid never resolves: only the pin can get this request through
    assert jellyfin.reachable(f"http://jellyfin.invalid:{port}/", "127.0.0.1") is True
    assert seen == [("/health", f"jellyfin.invalid:{port}")]


def test_reachable_with_a_path_prefix_and_failures(health_server):
    port, seen = health_server
    assert jellyfin.reachable(f"http://jf.invalid:{port}/jellyfin", "127.0.0.1") is False  # 404
    assert seen[-1][0] == "/jellyfin/health"
    assert jellyfin.reachable("http://jf.invalid:1", "127.0.0.1", timeout=1) is False  # refused


def test_https_pin_checks_the_certificate_for_the_host_name(monkeypatch):
    dialed, wrapped = [], []
    monkeypatch.setattr(jellyfin.socket, "create_connection",
                        lambda addr, timeout=None: dialed.append(addr) or "sock")

    class Ctx:
        def wrap_socket(self, sock, server_hostname=None):
            wrapped.append((sock, server_hostname))
            return "tls"

    c = jellyfin._PinnedHTTPS("jellyfin.lab.example", 443, "100.117.0.26", 3)
    c._context = Ctx()
    c.connect()
    assert dialed == [("100.117.0.26", 443)]
    assert wrapped == [("sock", "jellyfin.lab.example")]
    assert c.sock == "tls"


def test_reachable_without_a_pin_uses_normal_dns(monkeypatch):
    calls = []

    class R:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(jellyfin.urllib.request, "urlopen",
                        lambda req, timeout: calls.append(req.full_url) or R())
    assert jellyfin.reachable("https://jf.example/", "") is True
    assert calls == ["https://jf.example/health"]


# ---------------------------------------------------------------------------
# config + piellybox-config
# ---------------------------------------------------------------------------
def test_config_roundtrips_jellyfin_address(tmp_path, monkeypatch):
    import config as C
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    assert C.Config().jellyfin_address == ""
    c = C.Config(jellyfin_address="100.117.0.26")
    c.save()
    assert C.Config.load().jellyfin_address == "100.117.0.26"


def _config_cli(tmp_path, *args):
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    log = tmp_path / "systemctl.log"
    (fake / "systemctl").write_text(f"""#!/bin/sh
echo "$*" >> {log}
case "$1" in
  list-unit-files) echo "piellybox-control.service enabled enabled" ;;
  is-active) case "$3" in piellybox-control.service|piellybox-kiosk.service) exit 0;; esac; exit 3 ;;
esac
""")
    (fake / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    cfg = tmp_path / "cfg"
    if not cfg.exists():
        cfg.mkdir()
        (cfg / "config.yaml").write_text((ROOT / "config/config.example.yaml").read_text())
    if log.exists():
        log.unlink()
    p = subprocess.run(
        ["bash", str(ROOT / "scripts/piellybox-config"), *args],
        env={**os.environ, "PATH": f"{fake}:{os.environ['PATH']}",
             "PIELLYBOX_CONFIG_DIR": str(cfg)},
        capture_output=True, text=True, timeout=60,
    )
    return p, (log.read_text() if log.exists() else ""), cfg


def test_piellybox_config_sets_the_address_and_restarts_the_kiosk(tmp_path):
    p, log, cfg = _config_cli(tmp_path, "set", "jellyfin_address", "100.117.0.26")
    assert p.returncode == 0, p.stderr
    assert "restart piellybox-control.service" in log
    assert "restart piellybox-kiosk.service" in log
    assert 'jellyfin_address: 100.117.0.26' in (cfg / "config.yaml").read_text()
    # the URL's host changes the Chromium rule too while a pin is set
    p, log, _ = _config_cli(tmp_path, "set", "jellyfin_url", "https://other.example")
    assert "restart piellybox-kiosk.service" in log
    # clearing it works ("" = normal DNS)
    p, log, cfg = _config_cli(tmp_path, "set", "jellyfin_address", "")
    assert p.returncode == 0, p.stderr
    assert "jellyfin_address: ''" in (cfg / "config.yaml").read_text()
    assert "restart piellybox-kiosk.service" in log


def test_piellybox_config_leaves_the_kiosk_alone_without_a_pin(tmp_path):
    p, log, _ = _config_cli(tmp_path, "set", "jellyfin_url", "https://jf.example")
    assert p.returncode == 0, p.stderr
    assert "restart piellybox-control.service" in log
    assert "piellybox-kiosk" not in log


def test_piellybox_config_rejects_a_non_ip_address(tmp_path):
    p, log, cfg = _config_cli(tmp_path, "set", "jellyfin_address", "jellyfin.lab")
    assert p.returncode != 0
    assert "must be an IP address" in p.stderr
    assert "jellyfin_address: \"\"" in (cfg / "config.yaml").read_text()  # untouched
    assert "restart" not in log
