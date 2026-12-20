#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Independently audit a full NX acceptance run against raw iperf and memory data."""
import argparse
import ipaddress
import json
import math
from pathlib import Path
import re

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('results', type=Path)
args = parser.parse_args()
if not __debug__:
    parser.error('Qualification checks require assertions: unset PYTHONOPTIMIZE and do not use -O')
root = args.results

def load(name):
    return json.loads((root / name).read_text())

report = load('report.json')
settings = report['settings']
assert report['passed'] is True, report.get('error')
assert report['driver'] == 'nvethernet' and report['speed_mbps'] == 1000
assert settings['repeat'] >= 10 and settings['seconds'] >= 30
assert settings['soak_seconds'] >= 600 and settings['memory_mib'] >= 4500
assert math.isfinite(settings['min_tcp_mbps']) and settings['min_tcp_mbps'] >= 300
assert settings['udp_streams'] in (1, 4)
try:
    numeric_peer = ipaddress.ip_address(settings['server'])
except ValueError:
    # Avoid resolving host names against today's DNS during offline review.
    numeric_peer = None
expected = ['rx-initial', 'tx-initial']
expected += [f'rx-repeat-{i:02}' for i in range(settings['repeat'])]
expected += ['rx-parallel', 'tx-parallel', 'bidirectional', 'udp-small-rx', 'rx-soak']
expected += [f'pressure-{d}-{i:02}' for i in range(3) for d in ('rx', 'tx')]
expected += ['pressure-bidirectional', 'rx-recovery', 'tx-recovery']
assert [row['name'] for row in report['tests']] == expected

rates = {}
for row in report['tests']:
    name = row['name']
    assert row['passed'] is True and row['exit_code'] == 0, row
    raw = load(name + '.json')
    assert 'error' not in raw
    begin = raw['start']['test_start']
    required = settings['soak_seconds'] if name == 'rx-soak' else settings['seconds']
    assert begin['duration'] >= required and begin['interval'] == 1
    # Check the iperf3 client evidence, independently of the reported command.
    reverse = 'rx' in name.split('-')
    bidir = 'bidirectional' in name
    streams = 4 if name.endswith('-parallel') else 1
    if name == 'udp-small-rx':
        streams = settings['udp_streams']
    assert begin['reverse'] == int(reverse) and begin['bidir'] == int(bidir), name
    assert begin['num_streams'] == streams, name
    assert ('sum_received_bidir_reverse' in raw['end']) == bidir, name
    peer = raw['start']['connecting_to']
    assert (peer['host'], peer['port']) == (settings['server'], settings['port']), name
    connected = raw['start']['connected']
    assert len(connected) == streams * (2 if bidir else 1), name
    for channel in connected:
        assert channel['remote_port'] == settings['port'], name
        if numeric_peer is not None:
            assert ipaddress.ip_address(channel['remote_host']) == numeric_peer, name
    if name == 'udp-small-rx':
        assert begin['protocol'] == 'UDP' and begin['blksize'] == 128
        assert begin['num_streams'] * begin['target_bitrate'] == 100000000
        summary = raw['end']['sum_received']
        assert math.isfinite(summary['seconds']) and summary['seconds'] >= required - 1
        assert math.isfinite(summary['bits_per_second'])
        assert summary['bits_per_second'] >= 50000000
        assert 0 <= summary['lost_percent'] <= 10
        continue
    assert begin['protocol'] == 'TCP'
    for suffix in ('', '_bidir_reverse') if 'bidirectional' in name else ('',):
        summary = raw['end']['sum_received' + suffix]
        assert math.isfinite(summary['seconds']) and summary['seconds'] >= required - 1
        assert math.isfinite(summary['bits_per_second'])
        assert summary['bits_per_second'] >= settings['min_tcp_mbps'] * 1000000
        intervals = [item['sum' + suffix]['bits_per_second'] for item in raw['intervals']
                     if not item['sum' + suffix].get('omitted', False)]
        assert len(intervals) >= required - 1
        assert all(math.isfinite(value) and value >= 0 for value in intervals)
        assert not any(a < 1000000 and b < 1000000
                       for a, b in zip(intervals[1:], intervals[2:]))
    rates[name] = raw['end']['sum_received']['bits_per_second']
for direction in ('rx', 'tx'):
    assert rates[direction + '-recovery'] >= 0.8 * rates[direction + '-initial']

before, after = load('before-stats.json'), load('after-stats.json')
delta = {key: after[key] - value for key, value in before.items()}
assert delta == report['stats_delta']
for key in ('rx_errors', 'tx_errors', 'rx_crc_errors', 'rx_fifo_errors'):
    assert delta[key] == 0, (key, delta[key])
limit = report['elapsed_seconds'] * 1000000000 / 8 * 1.1 + 1048576
assert 0 <= delta['tx_bytes'] <= limit and 0 <= delta['rx_bytes'] <= limit
assert report['counter_sanity_failures'] == report['kernel_failures'] == []
# Require an unbroken log. Set subtraction loses repeated identical faults.
previous_lines = (root / 'before-dmesg.log').read_text().splitlines()
after_lines = (root / 'after-dmesg.log').read_text().splitlines()
assert previous_lines and after_lines[:len(previous_lines)] == previous_lines, (
    'Incomplete kernel log history. Capture the full run before qualification.')
new_lines = after_lines[len(previous_lines):]
faults = [line for line in new_lines if re.search(
    r'BUG:|WARNING:|Oops:|NETDEV WATCHDOG|DMA.*(?:error|fault)|SMMU.*fault|'
    r'tegra-mc\b.*\beqos[rw]:.*(?:error|fault)|'
    r'RCU.*stall|soft lockup|hard LOCKUP|Out of memory:|oom-kill:|'
    r'severity=(?:Uncorrected|Uncorrectable)|AER:.*(?:Uncorrected|Uncorrectable)', line, re.I)]
assert not faults, faults
correctable_pcie = [line for line in new_lines if 'severity=Correctable' in line]
assert report['pressure']['ready'] is True
assert report['pressure']['mib'] >= 4500

def meminfo(name):
    return {line.split()[0].rstrip(':'): int(line.split()[1])
            for line in (root / name).read_text().splitlines()}

initial, pressure = meminfo('before-meminfo.txt'), meminfo('pressure-meminfo.txt')
# pressure.py uses anonymous MAP_SHARED memory, so resident pages are Shmem.
resident_kib = pressure['Shmem'] - initial['Shmem']
assert resident_kib >= settings['memory_mib'] * 1024 * 0.95, resident_kib
print(json.dumps({'passed': True, 'tests': len(expected), 'boot_id': report['boot_id'],
                  'raw_iperf_checked': True, 'byte_counters_checked': True,
                  'pressure_resident_mib': resident_kib / 1024,
                  'correctable_pcie_events': correctable_pcie,
                  'excluded': report['excluded']}, indent=2))
