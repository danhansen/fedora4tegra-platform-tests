#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Bounded Xavier Ethernet acceptance tests. No interface resets on the NFS root link."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import select
import statistics
import subprocess
import sys
import time


def tcp_metrics(data, suffix=''):
    if 'error' in data:
        raise ValueError(data['error'])
    rates = [row['sum' + suffix]['bits_per_second'] for row in data['intervals']
             if not row['sum' + suffix].get('omitted', False)]
    if not rates:
        raise ValueError('No measured intervals')
    # Russell's reproducer transferred data briefly and then stayed at zero.
    stalled = any(a < 1e6 and b < 1e6 for a, b in zip(rates[1:], rates[2:]))
    received = data['end']['sum_received' + suffix]['bits_per_second']
    if any(not math.isfinite(rate) or rate < 0 for rate in [*rates, received]):
        raise ValueError('Invalid throughput measurement')
    return {'mbps': received / 1e6, 'stalled': stalled,
            'lowest_interval_mbps': min(rates) / 1e6,
            'interval_count': len(rates)}


def udp_load(streams):
    """Keep aggregate offered load at 100 Mbps, independent of stream count."""
    if streams not in (1, 4):
        raise ValueError('Use one or four UDP streams')
    return ['-R', '-u', '-b', str(100000000 // streams), '-P', str(streams), '-l', '128']


def counter_sanity(delta, seconds, speed_mbps):
    # Allow 10% timing slack plus 1 MiB. Software byte counts cannot exceed
    # the physical link's wire capacity; TX context sentinels violate this.
    bound = seconds * speed_mbps * 1000000 / 8 * 1.1 + 1048576
    return [key for key in ('tx_bytes', 'rx_bytes')
            if not 0 <= delta[key] <= bound]


def kernel_failures(lines):
    return [line for line in lines if re.search(
        r'BUG:|WARNING:|Oops:|NETDEV WATCHDOG|DMA.*(?:error|fault)|SMMU.*fault|'
        r'tegra-mc\b.*\beqos[rw]:.*(?:error|fault)|'
        r'RCU.*stall|soft lockup|hard LOCKUP|Out of memory:|oom-kill:|'
        r'severity=(?:Uncorrected|Uncorrectable)|AER:.*(?:Uncorrected|Uncorrectable)', line, re.I)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server', required=True)
    parser.add_argument('--port', type=int, default=5203)
    parser.add_argument('--interface', default='eth0')
    parser.add_argument('--expected-driver', default='nvethernet')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--repeat', type=int, default=10)
    parser.add_argument('--seconds', type=int, default=30)
    parser.add_argument('--soak-seconds', type=int, default=600)
    parser.add_argument('--memory-mib', type=int, default=0)
    parser.add_argument('--min-tcp-mbps', type=float, default=300)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--udp-streams', type=int, choices=(1, 4), default=4,
                        help='100 Mbps aggregate; four receiver threads avoid single-core socket overruns')
    parser.add_argument('--keep-going', action='store_true',
                        help='Collect later traffic tests after measured-rate failures; never changes pass criteria')
    args = parser.parse_args()
    if not 1 <= args.repeat <= 100 or not 10 <= args.seconds <= 300:
        parser.error('Repeat must be 1..100 and duration 10..300 seconds')
    if not 10 <= args.soak_seconds <= 3600:
        parser.error('Soak must be 10..3600 seconds')
    if Path(args.interface).name != args.interface:
        parser.error('Invalid interface')
    args.output.mkdir(parents=True, exist_ok=False)
    out = args.output
    net = Path('/sys/class/net') / args.interface
    driver = (net / 'device/driver').resolve().name
    if driver != args.expected_driver:
        parser.error(f'Expected {args.expected_driver}, found {driver}')
    speed_mbps = int((net / 'speed').read_text())
    if speed_mbps <= 0:
        parser.error('Expected an active link with known speed')
    report = {'passed': False, 'uname': list(os.uname()),
              'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
              'driver': driver, 'speed_mbps': speed_mbps, 'settings': vars(args).copy(), 'tests': [],
              'scope': 'Bounded traffic/pressure/recovery; not exhaustive Ethernet certification',
              'excluded': ['suspend/resume', 'Wake-on-LAN', 'PTP accuracy',
                           'link-down resets on the NFS-root interface',
                           'forced allocation failures (kernel fault injection disabled)']}
    report['settings'] = {k: str(v) if isinstance(v, Path) else v
                          for k, v in report['settings'].items()}
    pressure = None
    start = time.monotonic()

    def command(argv, name, check=True):
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        (out / name).write_text(result.stdout + result.stderr)
        if check:
            result.check_returncode()
        return result.stdout

    def save():
        (out / 'report.json').write_text(json.dumps(report, indent=2) + '\n')

    def snapshot(name):
        values = {p.name: int(p.read_text()) for p in (net / 'statistics').iterdir()}
        (out / (name + '-stats.json')).write_text(json.dumps(values, indent=2) + '\n')
        command(['sudo', '-n', 'dmesg'], name + '-dmesg.log')
        command(['sudo', '-n', 'ethtool', '-S', args.interface], name + '-ethtool.log')
        (out / (name + '-meminfo.txt')).write_text(Path('/proc/meminfo').read_text())
        for source in ('net/snmp', 'net/softnet_stat', 'stat', 'vmstat'):
            (out / (name + '-' + source.replace('/', '-') + '.txt')).write_text(
                (Path('/proc') / source).read_text())
        return values

    def traffic(name, extra=(), duration=None, tcp=True):
        duration = duration or args.seconds
        argv = ['iperf3', '-c', args.server, '-p', str(args.port), '-J',
                '-t', str(duration), '-i', '1', *extra]
        begin = time.monotonic()
        try:
            result = subprocess.run(argv, capture_output=True, text=True,
                                    timeout=duration + 30)
        except subprocess.TimeoutExpired as error:
            row = {'name': name, 'passed': False, 'error': 'timeout'}
            report['tests'].append(row)
            (out / (name + '.stdout')).write_bytes(error.stdout or b'')
            save()
            raise RuntimeError(name + ': timed out')
        (out / (name + '.json')).write_text(result.stdout)
        (out / (name + '.stderr')).write_text(result.stderr)
        row = {'name': name, 'command': argv, 'seconds': time.monotonic() - begin,
               'exit_code': result.returncode, 'passed': False}
        report['tests'].append(row)
        try:
            result.check_returncode()
            data = json.loads(result.stdout)
            if 'error' in data:
                raise ValueError(data['error'])
            if tcp:
                row.update(tcp_metrics(data))
                if '--bidir' in extra:
                    row['reverse'] = tcp_metrics(data, '_bidir_reverse')
                if row['stalled'] or row['mbps'] < args.min_tcp_mbps:
                    raise ValueError('TCP stall or throughput below acceptance floor')
                if '--bidir' in extra:
                    if row['reverse']['stalled'] or row['reverse']['mbps'] < args.min_tcp_mbps:
                        raise ValueError('Reverse bidirectional TCP failed acceptance')
            else:
                summary = data['end'].get('sum_received', data['end'].get('sum', {}))
                row['udp'] = summary
                if summary.get('bits_per_second', 0) < 50e6:
                    raise ValueError('UDP receiver not making useful progress')
                if summary.get('lost_percent', 0) > 10:
                    raise ValueError('UDP loss exceeds 10 percent')
            row['passed'] = True
        except Exception as error:
            row['error'] = repr(error)
            if args.keep_going and result.returncode == 0 and ('mbps' in row or 'udp' in row):
                return
            raise
        finally:
            save()
            print(json.dumps(row), flush=True)

    try:
        before = snapshot('before')
        command(['sudo', '-n', 'ethtool', '-i', args.interface], 'driver.log')
        command(['sudo', '-n', 'ethtool', '-k', args.interface], 'features.log')
        command(['sudo', '-n', 'ethtool', args.interface], 'link.log')
        command(['ip', '-s', 'link', 'show', 'dev', args.interface], 'link-stats.log')
        command(['modinfo', 'nvethernet'], 'module.log', check=False)
        traffic('rx-initial', ['-R'])
        traffic('tx-initial')
        for index in range(args.repeat):
            traffic(f'rx-repeat-{index:02}', ['-R'])
        traffic('rx-parallel', ['-R', '-P', '4'])
        traffic('tx-parallel', ['-P', '4'])
        traffic('bidirectional', ['--bidir'])
        traffic('udp-small-rx', udp_load(args.udp_streams), tcp=False)
        traffic('rx-soak', ['-R'], args.soak_seconds)
        if args.memory_mib:
            pressure_log = (out / 'pressure.stderr').open('w')
            pressure = subprocess.Popen([sys.executable,
                str(Path(__file__).with_name('pressure.py')), '--mib', str(args.memory_mib)],
                stdout=subprocess.PIPE, stderr=pressure_log, text=True)
            if not select.select([pressure.stdout], [], [], 60)[0]:
                raise RuntimeError('Memory load did not become ready')
            ready = json.loads(pressure.stdout.readline())
            if not ready.get('ready'):
                raise RuntimeError('Memory load failed')
            report['pressure'] = ready
            for index in range(3):
                if pressure.poll() is not None:
                    raise RuntimeError('Memory load exited early')
                traffic(f'pressure-rx-{index:02}', ['-R'])
                traffic(f'pressure-tx-{index:02}')
            traffic('pressure-bidirectional', ['--bidir'])
            snapshot('pressure')
            if pressure.poll() is not None:
                raise RuntimeError('Memory load exited before the pressure snapshot completed')
            pressure.terminate()
            pressure.wait(timeout=15)
            pressure = None
            pressure_log.close()
        traffic('rx-recovery', ['-R'])
        traffic('tx-recovery')
        for direction in ('rx', 'tx'):
            initial = next(t['mbps'] for t in report['tests'] if t['name'] == direction + '-initial')
            recovery = next(t['mbps'] for t in report['tests'] if t['name'] == direction + '-recovery')
            if recovery < initial * 0.8:
                raise RuntimeError(direction + ': recovery throughput fell below 80% of initial')
        after = snapshot('after')
        report['stats_delta'] = {k: after[k] - before[k] for k in before}
        report['counter_sanity_failures'] = counter_sanity(
            report['stats_delta'], time.monotonic() - start, speed_mbps)
        if report['counter_sanity_failures']:
            raise RuntimeError('Interface byte counters exceed physical link capacity or went backwards')
        if report['stats_delta']['rx_crc_errors'] or report['stats_delta']['tx_errors']:
            raise RuntimeError('CRC or TX errors increased')
        messages = (out / 'after-dmesg.log').read_text()
        # Existing boot warnings are evidence, not new test failures.
        new_lines = []
        for line in messages.splitlines():
            match = re.match(r'\[\s*(\d+\.\d+)\]', line)
            if match and float(match[1]) >= start:
                new_lines.append(line)
        bad = kernel_failures(new_lines)
        report['kernel_failures'] = bad
        report['correctable_pcie_events'] = [line for line in new_lines
                                            if 'severity=Correctable' in line]
        if bad:
            raise RuntimeError('New kernel warning/error during acceptance test')
        report['rx_median_mbps'] = statistics.median(
            t['mbps'] for t in report['tests'] if t['name'].startswith('rx-repeat-'))
        if args.baseline:
            baseline = json.loads(args.baseline.read_text())
            if report['rx_median_mbps'] < baseline['rx_median_mbps'] * 0.8:
                raise RuntimeError('RX median below 80% of reference driver')
        report['passed'] = all(row['passed'] for row in report['tests'])
        if not report['passed']:
            raise RuntimeError('One or more traffic acceptance gates failed; see individual results')
    except BaseException as error:
        report['error'] = repr(error)
        try:
            snapshot('failure')
        except Exception as snapshot_error:
            report['failure_snapshot_error'] = repr(snapshot_error)
        raise
    finally:
        if pressure is not None and pressure.poll() is None:
            pressure.terminate()
            pressure.wait(timeout=15)
        report['elapsed_seconds'] = time.monotonic() - start
        save()
        print(json.dumps({'passed': report['passed'], 'output': str(out)}), flush=True)


if __name__ == '__main__':
    main()
