#!/usr/bin/env python3
"""Print "<boot_offset> <boot_size> <root_offset> <root_size>" (bytes) for a
Raspberry Pi OS disk image, read from its MBR partition table."""
import struct
import sys

d = open(sys.argv[1], "rb").read(512)
assert d[510:512] == b"\x55\xaa", "no MBR signature"
parts = []
for i in range(4):
    e = d[446 + i * 16: 446 + (i + 1) * 16]
    ptype, first, nsect = e[4], struct.unpack("<I", e[8:12])[0], struct.unpack("<I", e[12:16])[0]
    if ptype == 0 and nsect == 0:
        continue
    parts.append((ptype, first * 512, nsect * 512))
boot = [p for p in parts if p[0] in (0x0C, 0x0E, 0x14, 0xEF)]   # FAT
root = [p for p in parts if p[0] in (0x83, 0x82, 0x81)]          # Linux
if not boot or not root:
    sys.exit("could not identify boot/root partitions: %r" % parts)
print(boot[0][1], boot[0][2], root[0][1], root[0][2])
