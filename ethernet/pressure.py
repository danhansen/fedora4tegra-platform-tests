#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Bounded anonymous-memory load; no files, caches, swap settings or sysctls changed."""
import argparse
import json
import mmap
from pathlib import Path
import signal
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--mib', type=int, required=True)
args = parser.parse_args()
available = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
                     if line.startswith('MemAvailable:'))) // 1024
if not 64 <= args.mib <= available - 1024:
    parser.error('Must leave at least 1 GiB MemAvailable at allocation time')
Path('/proc/self/oom_score_adj').write_text('1000')
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
with mmap.mmap(-1, args.mib * 1024 * 1024) as memory:
    for offset in range(0, len(memory), 4096):
        memory[offset] = 0x5a
    print(json.dumps({'ready': True, 'mib': args.mib}), flush=True)
    while running:
        for offset in range(0, len(memory), 4096):
            memory[offset] ^= 1
        time.sleep(0.05)
