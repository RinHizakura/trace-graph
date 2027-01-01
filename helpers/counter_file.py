"""Shared building blocks for @TS-framed sampler raw files.

Every sampler writes a raw file as a stream of
``@TS <seconds>`` lines interleaved with the snapshot body (e.g.
``/proc/diskstats``). Every parser then reduces that into a
``general_counter`` file with one ``#`` header row and ``[ts] v1,v2,...``
data rows. This module factors out the pieces every parser needs:

* :func:`parse_args` — the ``-i`` / ``-o`` command line.
* :func:`iter_ts_samples` — yield ``(ts_str, lines)`` per ``@TS`` block.
* :class:`CounterFile` — buffer the counter rows and flush them at the end,
  in either fixed- or dynamic-column mode.

Trimming the pre-command warmup window is the job of ``parser/main.py``,
which reads ``$OUTPUT/start_ts`` and filters rows at plot time; helpers
emit the full sample series unmodified.
"""

import argparse
import re


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("-i", "--input", required=True, help="raw file recorded by tracer.sh")
    ap.add_argument("-o", "--output-dir", required=True, help="existing directory for the .counter files")
    return ap.parse_args()


def sanitize(name):
    """Replace what could break a file name or the comma-separated header."""
    return re.sub(r"[^A-Za-z0-9_.:%\-\[\]]+", "_", name)


def iter_ts_samples(file):
    """Yield ``(ts_str, lines)`` for each ``@TS <seconds>`` block.

    Lines before the first ``@TS`` are discarded — they are the sampler's
    one-off header (e.g. probe_sampler's ``@PROBES`` line). If a caller needs
    that preamble it should read the file directly.
    """
    ts = None
    lines = []
    for raw in file:
        line = raw.rstrip("\n")
        if line.startswith("@TS "):
            if ts is not None:
                yield ts, lines
            ts = line[4:].strip()
            lines = []
        else:
            lines.append(line)
    if ts is not None:
        yield ts, lines


class CounterFile:
    """Buffer header + rows in memory; flush as a complete file at the end.

    Two modes:

    * **Fixed columns** — pass ``columns=[...]`` to ``__init__``. Each
      ``write(ts, values)`` call provides a list of values aligned with the
      declared columns. Used when the schema is known up front (diskstats).

    * **Dynamic columns** — omit ``columns``. Each ``write(ts, pairs)`` call
      provides ``[(name, value), ...]``; new names are appended as columns
      in first-seen order. Used when the column set emerges from the data
      (probe, netstat, interrupts, ss).
    """

    def __init__(self, path, columns=None):
        self.path = path
        if columns is None:
            self.columns = []
            self.col_index = {}
            self._dynamic = True
        else:
            self.columns = list(columns)
            self.col_index = {n: i for i, n in enumerate(self.columns)}
            self._dynamic = False
        self.rows = []

    def declare_columns(self, names):
        """Pre-register column names in dynamic mode so they appear in this order
        even if some rows are missing them. No-op for already-registered names."""
        if not self._dynamic:
            return
        for name in names:
            if name in self.col_index:
                continue
            self.col_index[name] = len(self.columns)
            self.columns.append(name)

    def write(self, ts, data):
        if self._dynamic:
            for name, _ in data:
                if name in self.col_index:
                    continue
                self.col_index[name] = len(self.columns)
                self.columns.append(name)
            row = [""] * len(self.columns)
            for name, value in data:
                idx = self.col_index.get(name)
                if idx is not None:
                    row[idx] = str(value)
        else:
            row = [str(v) for v in data]
        self.rows.append((ts, row))

    def _active_columns(self):
        """Indices of columns whose integer value rises above its first sample.

        Drops counter columns that never moved during the trace window. Used
        by interrupts where many IRQ lines are idle. Non-integer columns are
        treated as active (the filter only makes sense for cumulative counts).
        """
        keep = []
        for i in range(len(self.columns)):
            first = None
            active = False
            for _, row in self.rows:
                if i >= len(row):
                    continue
                cell = row[i]
                if not cell:
                    continue
                try:
                    val = int(cell)
                except ValueError:
                    active = True
                    break
                if first is None:
                    first = val
                elif val > first:
                    active = True
                    break
            if active:
                keep.append(i)
        return keep

    def _rates(self, gauges):
        """Rows with each cumulative count turned into its per-second rate since
        the previous sample. Columns in ``gauges`` are not counts: kept as is."""
        rates = []
        for (prev_ts, prev), (ts, row) in zip(self.rows, self.rows[1:]):
            dt = float(ts) - float(prev_ts)
            out = []
            for i, cell in enumerate(row):
                if self.columns[i] in gauges:
                    out.append(cell)
                    continue
                before = prev[i] if i < len(prev) else ""
                delta = int(cell) - int(before) if cell and before else -1
                # Blank if unknown: no previous sample, or the count was reset.
                out.append(f"{delta / dt:.2f}" if delta >= 0 and dt > 0 else "")
            rates.append((ts, out))
        return rates

    def flush(self, drop_inactive=False, rate=False, gauges=()):
        if not self.columns or not self.rows:
            return
        if drop_inactive:
            keep = self._active_columns()
            if not keep:
                return
        else:
            keep = list(range(len(self.columns)))
        ncols = len(self.columns)
        rows, names = self.rows, self.columns
        if rate:
            rows = self._rates(gauges)
            if not rows:
                return
            names = [n if n in gauges else f"{n}/s" for n in names]
        with open(self.path, "w") as f:
            f.write("# " + ",".join(names[i] for i in keep) + "\n")
            for ts, row in rows:
                # Dynamic-mode rows from before later columns appeared are
                # short; pad so column indices line up.
                if len(row) < ncols:
                    row = row + [""] * (ncols - len(row))
                f.write(f"[{ts}] " + ",".join(row[i] for i in keep) + "\n")
