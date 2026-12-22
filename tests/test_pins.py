"""The control app's dependency pins agree with each other.

requirements.txt pins the direct dependencies and includes constraints.txt
(-c), which pins everything they pull in. A package pinned in both must have
the same version in both, or `pip install -r requirements.txt` cannot
resolve (e.g. after a Dependabot bump that touched only one file)."""
from __future__ import annotations

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "src" / "control_app"
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?==([^\s;#]+)")


def _name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()       # PEP 503


def pins(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-")):
            continue
        m = PIN.match(line)
        assert m, f"{path.name}: not an exact pin: {line!r}"
        name = _name(m.group(1))
        assert name not in out, f"{path.name}: {name} pinned twice"
        out[name] = m.group(3)
    return out


def test_pin_parser():
    assert PIN.match("uvicorn[standard]==0.58.0").groups() == ("uvicorn", "[standard]", "0.58.0")
    assert _name("typing_extensions") == _name("Typing.Extensions") == "typing-extensions"


def test_requirements_include_the_constraints():
    assert "-c constraints.txt" in (APP / "requirements.txt").read_text().splitlines()


def test_requirements_pins_match_constraints():
    req = pins(APP / "requirements.txt")
    con = pins(APP / "constraints.txt")
    assert req, "no pins found in requirements.txt"
    clash = {n: (v, con[n]) for n, v in req.items() if n in con and con[n] != v}
    assert clash == {}, f"requirements.txt vs constraints.txt: {clash}"


def test_every_direct_dependency_is_in_the_constraints():
    # constraints.txt is the full resolved set, so it lists the direct ones too
    req = pins(APP / "requirements.txt")
    con = pins(APP / "constraints.txt")
    assert sorted(set(req) - set(con)) == []


def test_dev_requirements_are_pinned_and_build_on_the_runtime_ones():
    text = (APP / "requirements-dev.txt").read_text().splitlines()
    assert "-r requirements.txt" in text
    dev = pins(APP / "requirements-dev.txt")
    con = pins(APP / "constraints.txt")
    assert "pytest" in dev
    assert {n: v for n, v in dev.items() if n in con and con[n] != v} == {}
