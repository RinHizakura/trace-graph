#!/usr/bin/env python3
"""Convert probe.raw (@TS-framed kprobe_profile snapshots) into a single
general_counter file named ``probe.counter`` inside the output directory.

Each row of kprobe_profile is one kprobe event: ``<name>  <hits>  <misses>``.
The parser keeps only the names listed in the ``@PROBES`` header line emitted
by probe_sampler.sh, and writes one column per probe carrying the cumulative
hit count. On the Perfetto timeline the slope of each track is the call rate
of the probed function.
"""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from counter_file import CounterFile, iter_ts_samples


def _parse_probes_header(line):
    """Map kprobe event names back to functions, from the first line of the raw
    file: ``@PROBES func=kprobe_event_name ...``."""
    name2func = {}
    for token in line.split()[1:]:
        func, _, name = token.partition("=")
        name2func[name] = func
    return name2func


def _parse_kprobe_profile(lines, name2func):
    out = []
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        # kprobe_profile reports event names without their group prefix.
        name = parts[0]
        func = name2func.get(name)
        if func is None:
            continue
        try:
            hits = int(parts[1])
        except ValueError:
            continue
        out.append((func, hits))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-i", "--input", required=True,
                    help="raw probe samples produced by probe_sampler.sh")
    ap.add_argument("-o", "--output-dir", required=True,
                    help="directory to write probe.counter into")
    args = ap.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)
    with open(args.input) as f:
        name2func = _parse_probes_header(f.readline())
        cf = CounterFile(os.path.join(args.output_dir, "probe.counter"))
        cf.declare_columns(name2func.values())
        for ts, lines in iter_ts_samples(f):
            pairs = _parse_kprobe_profile(lines, name2func)
            if pairs:
                cf.write(ts, pairs)
    cf.flush()


if __name__ == "__main__":
    main()
