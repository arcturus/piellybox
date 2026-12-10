#!/usr/bin/env python3
"""Build a cloud-init NoCloud seed ISO (user-data + meta-data).

Uses `pycdlib` (pip install pycdlib) so the image is spec-valid ISO9660 with:
  * volume label `CIDATA` — Ubuntu's cloud-init NoCloud datasource ONLY
    accepts seed media whose filesystem label is cidata/CIDATA;
  * Rock Ridge (RRIP) records — so files appear as lowercase `user-data` /
    `meta-data`, which is what cloud-init looks for by name.

QEMU mounts it as a second CDROM:  -cdrom seed.iso
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

try:
    import pycdlib
except ImportError:
    sys.exit("pycdlib is required: pip install pycdlib")


def build(out_path: Path, files: dict[str, bytes]) -> None:
    with tempfile.TemporaryDirectory() as td:
        for name, data in files.items():
            (Path(td) / name).write_bytes(data)
        iso = pycdlib.PyCdlib()
        # interchange_level 3 + Rock Ridge: kernel sees lowercase names
        iso.new(interchange_level=3, vol_ident="CIDATA",
                app_ident_str="piellybox-dev-seed", rock_ridge="1.10")
        for name in files:
            iso.add_file(filename=str(Path(td) / name),
                         iso_path=f"/{name.replace('-', '').upper()}",
                         rr_name=name)
        iso.write(out_path)
    print(f"seed iso: {out_path} ({out_path.stat().st_size} bytes, "
          f"{len(files)} files, label=CIDATA)")


if __name__ == "__main__":
    d = Path(__file__).parent
    build(d / "seed.iso", {
        "user-data": (d / "user-data").read_bytes(),
        "meta-data": (d / "meta-data").read_bytes(),
    })
