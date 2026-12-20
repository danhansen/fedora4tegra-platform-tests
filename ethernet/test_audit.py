#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Discoverable fixture regression tests for the independent result auditor."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='nvethernet-audit-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        names = ['rx-initial', 'tx-initial']
        names += [f'rx-repeat-{i:02}' for i in range(10)]
        names += ['rx-parallel', 'tx-parallel', 'bidirectional', 'udp-small-rx', 'rx-soak']
        names += [f'pressure-{d}-{i:02}' for i in range(3) for d in ('rx', 'tx')]
        names += ['pressure-bidirectional', 'rx-recovery', 'tx-recovery']
        self.report = {
            'passed': True, 'driver': 'nvethernet', 'speed_mbps': 1000,
            'boot_id': 'SYNTHETIC-NOT-HARDWARE', 'elapsed_seconds': 1400,
            'settings': {'repeat': 10, 'seconds': 30, 'soak_seconds': 600,
                         'memory_mib': 4500, 'min_tcp_mbps': 300,
                         'udp_streams': 4, 'server': '192.0.2.1', 'port': 5203},
            'tests': [{'name': n, 'passed': True, 'exit_code': 0} for n in names],
            'stats_delta': {'rx_bytes': 100000000000, 'tx_bytes': 10000000000,
                            'rx_errors': 0, 'tx_errors': 0, 'rx_crc_errors': 0,
                            'rx_fifo_errors': 0},
            'counter_sanity_failures': [], 'kernel_failures': [],
            'pressure': {'ready': True, 'mib': 4500}, 'excluded': ['synthetic fixture']}
        self.raw = {}
        for name in names:
            seconds = 600 if name == 'rx-soak' else 30
            summary = {'seconds': seconds, 'bits_per_second': 900000000}
            data = {'start': {'test_start': {'protocol': 'TCP', 'duration': seconds}},
                    'end': {'sum_received': summary},
                    'intervals': [{'sum': {'bits_per_second': 900000000}}
                                  for _ in range(seconds)]}
            if 'bidirectional' in name:
                data['end']['sum_received_bidir_reverse'] = copy.deepcopy(summary)
                for interval in data['intervals']:
                    interval['sum_bidir_reverse'] = copy.deepcopy(interval['sum'])
            if name == 'udp-small-rx':
                data['start']['test_start'].update(protocol='UDP', blksize=128,
                    num_streams=4, target_bitrate=25000000)
                data['end']['sum_received'].update(bits_per_second=100000000, lost_percent=0)
            streams = 4 if name in ('rx-parallel', 'tx-parallel', 'udp-small-rx') else 1
            bidir = name in ('bidirectional', 'pressure-bidirectional')
            reverse = name.startswith(('rx-', 'pressure-rx-')) or name == 'udp-small-rx'
            data['start']['test_start'].update(num_streams=streams, bidir=int(bidir),
                                               reverse=int(reverse), interval=1)
            data['start']['connecting_to'] = {'host': '192.0.2.1', 'port': 5203}
            data['start']['connected'] = [{'remote_host': '192.0.2.1', 'remote_port': 5203}
                                          for _ in range(streams * (2 if bidir else 1))]
            self.raw[name] = data

    def audit(self, expect_pass, python_options=()):
        def save(name, data):
            (self.root / name).write_text(json.dumps(data))
        save('report.json', self.report)
        for name, raw in self.raw.items():
            save(name + '.json', raw)
        stats = self.report['stats_delta']
        save('before-stats.json', {key: 0 for key in stats})
        save('after-stats.json', stats)
        for name, value in (('before', 1000), ('pressure', self.resident_kib)):
            (self.root / (name + '-meminfo.txt')).write_text(f'Shmem: {value} kB\n')
        (self.root / 'before-dmesg.log').write_text(self.boot_dmesg)
        (self.root / 'after-dmesg.log').write_text(self.boot_dmesg + self.new_dmesg)
        result = subprocess.run([sys.executable, *python_options, str(Path(__file__).with_name('audit.py')),
                                 str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, expect_pass, result.stdout + result.stderr)

    resident_kib = 4500 * 1024 + 1000
    boot_dmesg = '[1.000] boot\n'
    new_dmesg = ''

    def test_complete_fixture(self):
        self.audit(True)

    def test_optimized_python_cannot_bypass_qualification(self):
        self.report['tests'].pop()
        self.audit(False, ('-O',))

    def test_optimized_python_refuses_even_valid_fixture(self):
        self.audit(False, ('-O',))

    def test_partial_run(self):
        self.report['tests'].pop()
        self.audit(False)

    def test_weakened_floor(self):
        self.report['settings']['min_tcp_mbps'] = 100
        self.audit(False)

    def test_impossible_byte_counter(self):
        self.report['stats_delta']['tx_bytes'] = 923182994988421
        self.audit(False)

    def test_missing_resident_memory(self):
        self.resident_kib = 1000
        self.audit(False)

    def test_unreported_kernel_fault(self):
        self.new_dmesg = '[99.000] NETDEV WATCHDOG: eth0 timed out\n'
        self.audit(False)

    def test_only_new_eqos_faults_fail(self):
        fault = ('tegra-mc 2c00000.memory-controller: eqosw: write @0x0000000075108000: '
                 'EMEM address decode error (EMEM decode error)\n')
        self.boot_dmesg = '[0.350] ' + fault
        self.audit(True)
        self.new_dmesg = '[99.000] ' + fault
        self.audit(False)

    def test_duplicate_fault_is_still_new(self):
        self.boot_dmesg = '[12.345] NETDEV WATCHDOG: timeout\n'
        self.new_dmesg = self.boot_dmesg
        self.audit(False)

    def test_missing_log_prefix_is_inconclusive(self):
        self.boot_dmesg = ''
        self.audit(False)

    def test_uncorrectable_pcie(self):
        self.new_dmesg = '[99.000] PCIe Bus Error: severity=Uncorrected (Fatal)\n'
        self.audit(False)

    def test_correctable_pcie_is_reported_separately(self):
        self.new_dmesg = '[99.000] PCIe Bus Error: severity=Correctable\n'
        self.audit(True)

    def test_wrong_direction_or_stream_count(self):
        for case, key, wrong in (('rx-initial', 'reverse', 0),
                                 ('pressure-rx-00', 'reverse', 0),
                                 ('tx-recovery', 'reverse', 1),
                                 ('udp-small-rx', 'reverse', 0),
                                 ('rx-parallel', 'num_streams', 1),
                                 ('tx-parallel', 'num_streams', 1),
                                 ('pressure-bidirectional', 'bidir', 0),
                                 ('rx-soak', 'interval', 0.1)):
            with self.subTest(case=case, field=key):
                start = self.raw[case]['start']['test_start']
                original = start[key]
                start[key] = wrong
                self.audit(False)
                start[key] = original

    def test_wrong_peer(self):
        self.raw['tx-initial']['start']['connected'][0]['remote_host'] = '192.0.2.2'
        self.audit(False)

    def test_bidir_requires_both_connections(self):
        self.raw['bidirectional']['start']['connected'].pop()
        self.audit(False)

    def test_single_stream_udp_with_same_total_load(self):
        udp = self.raw['udp-small-rx']['start']
        udp['test_start'].update(num_streams=1, target_bitrate=100000000)
        udp['connected'] = udp['connected'][:1]
        self.audit(False)
        self.report['settings']['udp_streams'] = 1
        self.audit(True)

    def test_nonfinite_summary(self):
        self.raw['rx-initial']['end']['sum_received']['bits_per_second'] = float('inf')
        self.audit(False)

    def test_reverse_direction_stall(self):
        intervals = self.raw['bidirectional']['intervals']
        for interval in intervals[1:3]:
            interval['sum_bidir_reverse']['bits_per_second'] = 0
        self.audit(False)

    def test_udp_reduced_offered_load(self):
        self.raw['udp-small-rx']['start']['test_start']['target_bitrate'] = 10000000
        self.audit(False)

    def test_short_soak(self):
        self.raw['rx-soak']['end']['sum_received']['seconds'] = 60
        self.audit(False)

    def test_degraded_recovery(self):
        self.raw['rx-recovery']['end']['sum_received']['bits_per_second'] = 400000000
        self.audit(False)


if __name__ == '__main__':
    unittest.main()
