#!/usr/bin/env python3
"""Convert interrupts.raw (@TS-framed /proc/interrupts snapshots) into a single
general_counter file named ``interrupts.counter`` inside the output directory.

Each row of /proc/interrupts is one IRQ line: a label, one cumulative count per
CPU, and (for numbered IRQs) a chip/device description. Counts are summed across
CPUs so every IRQ becomes a single counter track of its interrupts per second.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from counter_file import CounterFile, iter_ts_samples, parse_args, sanitize


def _parse_interrupts_block(lines):
    """Return list of (irq_name, total_count) pairs from a /proc/interrupts block.

    The first line is the CPU header; its column count tells us how many leading
    integer tokens on each row are per-CPU counts. Counts are summed; for numbered
    IRQs the trailing device name disambiguates the track, while named lines
    (NMI, LOC, ...) keep just their label.
    """
    if not lines:
        return []

    ncpu = sum(1 for tok in lines[0].split() if tok.startswith("CPU"))
    pairs = []
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 2 or not parts[0].endswith(":"):
            continue
        label = parts[0].rstrip(":")

        total = 0
        idx = 1
        while idx < len(parts) and (ncpu == 0 or idx <= ncpu):
            tok = parts[idx]
            if not tok.lstrip("-").isdigit():
                break
            total += int(tok)
            idx += 1

        desc = parts[idx:]
        if label.isdigit() and desc:
            name = f"{label}_{sanitize(desc[-1])}"
        else:
            name = sanitize(label)
        pairs.append((name, total))
    return pairs


def main():
    args = parse_args()
    cf = CounterFile(os.path.join(args.output_dir, "interrupts.counter"))
    with open(args.input) as f:
        for ts, lines in iter_ts_samples(f):
            pairs = _parse_interrupts_block(lines)
            if pairs:
                cf.write(ts, pairs)
    # Drop IRQ lines that never fired during the trace window.
    cf.flush(drop_inactive=True, rate=True)


if __name__ == "__main__":
    main()
