# Xavier platform acceptance tests

The Ethernet runner, memory load, independent result auditor and their fixture
tests are imported from the qualified integration recipe without changing the
driver test workload. provenance.json records the Git origin and original blobs.
Test module filenames use underscores for standard unittest discovery.
They are acceptance assertions, not a build, installation or service framework.
Ordinary Make/RPM install these scripts; tmt can schedule and retain their output.

Run the Python Ethernet fixture suite with `make check`.
The archived storage work stays out of the build, tests and installed files.
Fixture checks must reject partial
runs, TCP stalls (including the reverse bidirectional stream), shortened soaks,
reduced UDP load, impossible byte counters, unreported faults, degraded recovery,
and a memory-pressure process that did not actually retain its requested pages.
The independent auditor deliberately refuses Python -O/PYTHONOPTIMIZE rather
than allowing its assertion-based qualification gates to be silently removed.

For the full 8-GB Xavier NX Ethernet workload, use an iperf3 server on the local
gigabit switch to avoid including another bottleneck. Start it with
`iperf3 -s -p 5203` and run on the candidate as its normal video/wheel user:

```sh
python3 /usr/libexec/tegra-platform-tests/ethernet/run.py \
    --server "$SERVER" --interface "$INTERFACE" --output NEW_RESULTS_DIRECTORY \
    --repeat 10 --seconds 30 --soak-seconds 600 --memory-mib 4500 \
    --min-tcp-mbps 300
python3 /usr/libexec/tegra-platform-tests/ethernet/audit.py NEW_RESULTS_DIRECTORY
```

Set SERVER to the peer hostname and INTERFACE to the actual link name. The output must
not already exist. The driver is checked to be nvethernet and the strict auditor
expects a 1-Gbps link. sudo -n is used only for read-only kernel/ethtool snapshots.
No interface reset, link-down, feature change or disk access is performed; the
NFS root link must stay up. Memory load refuses to start without 1 GiB available
headroom and has the highest OOM victim preference. It can still disrupt other
workloads: run it only on the dedicated test image, not alongside live containers.

The full Ethernet run includes repeated RX, forward/reverse/parallel/bidirectional
TCP, small UDP, a 600-second RX soak, memory-pressure traffic and recovery. The
auditor rechecks raw iperf JSON, counters, memory residency and new kernel faults.
Correctable PCIe events are retained separately, not silently classified as fatal.

Separate evaluation is needed for link reset, suspend, WoL, PTP accuracy,
forced allocation failures and any other subsystem or image changes.
