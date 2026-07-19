#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Quick sampler: dump first N lines of a text/csv file with encoding detection."""
import sys, io
from charset_normalizer import from_bytes

def sample(path, nbytes=4000, nlines=6):
    raw = open(path, "rb").read(nbytes)
    best = from_bytes(raw).best()
    enc = best.encoding if best else "utf-8"
    print(f"FILE: {path}")
    print(f"detected encoding: {enc}")
    text = raw.decode(enc, errors="replace")
    for i, line in enumerate(text.splitlines()[:nlines]):
        print(f"{i:>2}| {line}")

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    for p in sys.argv[1:]:
        sample(p); print("-" * 80)
