"""scripts/build_image.sh needs root and loop devices, so it is not run here:
the kernel regulatory-domain step is cut out of it and run on its own against
a fake boot partition."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_image.sh"
CMDLINE = "console=serial0,115200 root=PARTUUID=abcd-02 rootwait\n"


def _regdom_step() -> str:
    text = SCRIPT.read_text()
    m = re.search(r"^  CC=.*?^  fi\n", text, re.S | re.M)
    assert m, "regdom step not found in build_image.sh"
    assert "cfg80211.ieee80211_regdom" in m.group(0)
    return m.group(0)


def _run(tmp_path, env_extra):
    boot = tmp_path / "boot"
    boot.mkdir()
    (boot / "cmdline.txt").write_text(CMDLINE)
    env = {"PATH": "/usr/bin:/bin", "BOOT": str(boot), **env_extra}
    subprocess.run(["bash", "-euo", "pipefail", "-c", _regdom_step()],
                   env=env, check=True)
    return (boot / "cmdline.txt").read_text()


pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _gnu_sed() -> bool:
    # build_image.sh runs on a Linux build box: `sed -i` without a suffix
    # argument is GNU sed (BSD/macOS sed reads the script as the suffix)
    p = subprocess.run(["sed", "--version"], capture_output=True, text=True)
    return p.returncode == 0 and "GNU" in p.stdout


def test_no_wifi_country_leaves_the_regdomain_unset(tmp_path):
    assert _run(tmp_path, {}) == CMDLINE
    assert "WIFI_COUNTRY:-US" not in SCRIPT.read_text()


@pytest.mark.skipif(not _gnu_sed(), reason="build_image.sh needs GNU sed")
def test_wifi_country_sets_the_kernel_regdomain(tmp_path):
    out = _run(tmp_path, {"WIFI_COUNTRY": "es"})
    assert out == CMDLINE.rstrip("\n") + " cfg80211.ieee80211_regdom=ES\n"


def test_existing_regdomain_is_kept(tmp_path):
    boot = tmp_path / "boot"
    boot.mkdir()
    line = CMDLINE.rstrip("\n") + " cfg80211.ieee80211_regdom=GB\n"
    (boot / "cmdline.txt").write_text(line)
    subprocess.run(["bash", "-euo", "pipefail", "-c", _regdom_step()],
                   env={"PATH": "/usr/bin:/bin", "BOOT": str(boot), "WIFI_COUNTRY": "ES"},
                   check=True)
    assert (boot / "cmdline.txt").read_text() == line
