#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('ethernet_run', Path(__file__).with_name('run.py'))
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def result(rates):
    return {'intervals': [{'sum': {'bits_per_second': rate}} for rate in rates],
            'end': {'sum_received': {'bits_per_second': sum(rates) / len(rates)}}}


class MetricsTest(unittest.TestCase):
    def test_eqos_memory_controller_faults(self):
        errors = [f'tegra-mc 2c00000.memory-controller: eqos{op[0]}: {op} '
                  '@0x0000000075108000: EMEM address decode error (EMEM decode error)'
                  for op in ('read', 'write')]
        self.assertEqual(runner.kernel_failures(['nvethernet end0: Link is Up', *errors]), errors)

    def test_healthy(self):
        row = runner.tcp_metrics(result([900e6] * 10))
        self.assertFalse(row['stalled'])
        self.assertEqual(row['mbps'], 900)

    def test_russell_reproducer(self):
        self.assertTrue(runner.tcp_metrics(result([254e6] + [0] * 9))['stalled'])

    def test_single_slow_interval_is_not_stall(self):
        self.assertFalse(runner.tcp_metrics(result([900e6, 0, 900e6]))['stalled'])

    def test_low_but_nonzero_consecutive_intervals_are_stall(self):
        self.assertTrue(runner.tcp_metrics(result([900e6, 500, 200]))['stalled'])

    def test_error(self):
        with self.assertRaises(ValueError):
            runner.tcp_metrics({'error': 'server unavailable'})

    def test_no_intervals(self):
        with self.assertRaises(ValueError):
            runner.tcp_metrics(result([1]) | {'intervals': []})

    def test_bidirectional(self):
        data = result([900e6] * 3)
        for row in data['intervals']:
            row['sum_bidir_reverse'] = {'bits_per_second': 800e6}
        data['end']['sum_received_bidir_reverse'] = {'bits_per_second': 800e6}
        self.assertEqual(runner.tcp_metrics(data, '_bidir_reverse')['mbps'], 800)

    def test_invalid_rates(self):
        for value in (-1, float('nan'), float('inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                runner.tcp_metrics(result([value]))

    def test_udp_aggregate_rate_is_unchanged(self):
        for count in (1, 4):
            args = runner.udp_load(count)
            self.assertEqual(int(args[args.index('-b') + 1]) * count, 100000000)
            self.assertEqual(args[args.index('-P') + 1], str(count))
            self.assertEqual(args[args.index('-l') + 1], '128')

    def test_tx_context_counter_regression(self):
        self.assertEqual(runner.counter_sanity(
            {'tx_bytes': 923182994988421, 'rx_bytes': 45010714891}, 1500, 1000), ['tx_bytes'])

    def test_plausible_counters(self):
        self.assertEqual(runner.counter_sanity(
            {'tx_bytes': 100000000000, 'rx_bytes': 150000000000}, 1500, 1000), [])

    def test_counter_reset_is_failure(self):
        self.assertEqual(runner.counter_sanity(
            {'tx_bytes': -1, 'rx_bytes': 0}, 1500, 1000), ['tx_bytes'])


if __name__ == '__main__':
    unittest.main()
