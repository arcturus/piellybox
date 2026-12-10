#!/usr/bin/env python3
"""Print "<url> <extract_sha256>" for a named image in Raspberry Pi Imager's
os_list JSON (entries can be nested in "subitems" submenus)."""
import json
import sys


def walk(items):
    for o in items:
        yield o
        yield from walk(o.get("subitems", []))


def pick(data, name):
    items = data if isinstance(data, list) else data.get("os_list", [])
    for o in walk(items):
        if o.get("name") == name and o.get("url"):
            return o["url"], o.get("extract_sha256", "")
    return None


if __name__ == "__main__":
    found = pick(json.load(open(sys.argv[1])), sys.argv[2])
    if not found:
        sys.exit(f"image not found in os list: {sys.argv[2]}")
    print(*found)
