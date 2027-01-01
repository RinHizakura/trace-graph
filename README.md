# trace-graph

## Introduction

Trace-graph is a tool for leveraging time-sampling event traces on Linux systems
and plotting them on the [Perfetto UI](https://ui.perfetto.dev/) for visual analysis.

For example, run the following command to capture the scheduler ftrace as a native
Perfetto trace
([synthetic track event](https://perfetto.dev/docs/reference/synthetic-track-event)).
```
$ scripts/tracer.sh "sleep 5"
```

Then open `./trace.pftrace` in [Perfetto UI](https://ui.perfetto.dev/).

`tracer.sh` asks for root through `sudo` by itself; the target command also runs
as root. With no event, tracer or probe selected it records `--ftrace sched`. Raw
logs go to `/tmp/trace_log`, or to the directory given with `-o`. An existing
directory is only replaced if it is empty or came from an earlier run.

It depends on the [`perfetto`](https://pypi.org/project/perfetto/) Python package:
```
$ pip install perfetto
```

## Why trace-graph?

Perfetto already accepts the ftrace format natively, and for typical
kernel-tracing workflows its built-in importer gives you more detail
out of the
box (see
[Instrumenting the Linux kernel with ftrace](https://perfetto.dev/docs/getting-started/ftrace)).

Trace-graph exists for two cases where owning the parser pays off:

1. **Combining ftrace with other time-aligned data.** Once we control the
   parsing, we can splice in data that ftrace itself does not carry — power
   rails, thermal sensors, custom userspace samples — and emit them as
   additional tracks on the same timeline as the kernel events.

2. **Customised grouping.** The parser decides how events are organised into
   tracks. For example, interrupts can be grouped by IRQ number (one track per
   device) instead of by the CPU they fired on, depending on what you are
   investigating. Pick whichever grouping fits the question at hand.

## Features
### general_counter format

Any file whose rows look like

```
# col1,col2,col3
[<seconds>] v1,v2,v3
[<seconds>] v1,v2,v3
```

can be plotted as counter tracks. The leading `# ...` header line names the
columns (otherwise they fall back to `v1, v2, ...`); every column becomes one
counter track grouped under `counter/<file basename>`.

Every `*.counter` file in the output directory is plotted.

### Pre-command warmup trim

`tracer.sh` brings every tracer up *before* releasing the target command and
records a `START_TS` (matching `/proc/uptime`, captured against the boot
clock that ftrace is also pinned to) at the exact moment the command is
allowed to run. The value is written to `<output>/start_ts`. The raw
artifacts on disk — `ftrace.log` and the `.counter` files — keep the full
sample series including the warmup window.

`parser/main.py` reads `<output>/start_ts` and drops the pre-command rows
when it builds the Perfetto trace, so every track lines up at the moment
the command really started. The file is mandatory — `parser/main.py`
refuses to run without it.

## Ftrace event selection

`tracer.sh` enables ftrace events for the duration of the target command and
dumps the resulting trace into `ftrace.log`. Pick events with `-e <event>` for
a single raw event by name (e.g. `sched/sched_switch`, repeatable), or with
`--ftrace <preset>` for a curated group of related events. Each preset expands
to a small set of events that are usually wanted together; presets are
repeatable and may be mixed with `-e`:

| Preset      | Events enabled                                                            |
|-------------|---------------------------------------------------------------------------|
| `all`       | every event the kernel exposes (large traces)                             |
| `bio`       | `block/block_rq_insert`, `block/block_rq_complete`                        |
| `cpuidle`   | `power/cpu_idle`                                                          |
| `irq`       | `irq/irq_handler_entry`, `irq/irq_handler_exit`, `irq/softirq_entry`, `irq/softirq_exit` |
| `sched`     | `sched/sched_switch`                                                      |

Combine presets freely — repeat the option, or pass a comma-separated list:

```
$ scripts/tracer.sh --ftrace sched --ftrace irq -o trace_output "sleep 5"
$ scripts/tracer.sh --ftrace sched,irq,bio      -o trace_output "sleep 5"
```

## Tracer helpers

`tracer.sh -t` accepts a *tracer*: a small daemon that collects some kind of
useful, time-aligned data alongside the ftrace. Each `-t` is repeatable, runs
in the background while the target command executes, and is stopped when the
target exits. The bundled helpers below also have a shorthand `--tracer <name>`
form that starts the matching sampler and converts its raw file into a counter
once the target exits:

```
$ scripts/tracer.sh --ftrace sched --tracer ss,netstat,interrupts,diskstats -o trace_output "sleep 5"
```

| Option                | Samples              | Produces                 |
|-----------------------|----------------------|--------------------------|
| `--tracer ss`         | `ss -tin`            | `ss_*.counter`           |
| `--tracer netstat`    | `/proc/net/netstat`  | `netstat.counter`        |
| `--tracer interrupts` | `/proc/interrupts`   | `interrupts.counter`     |
| `--tracer diskstats`  | `/proc/diskstats`    | `diskstats_*.counter`    |

`--tracer` accepts the same comma-separated form as `--ftrace` (e.g.
`--tracer ss,netstat`).

`ss` and `netstat` cover the network. `interrupts` sums each IRQ's per-CPU
counts; they are cumulative since boot, so the slope of each track is the
interrupt rate. It complements `--ftrace irq`, which gives per-interrupt
entry/exit slices. `diskstats` gives per-device throughput and IOPS
(`read_bps, write_bps, read_iops, write_iops`).

### Custom helpers

Pass your own helper with `-t`. Whatever it writes to `$OUTPUT/*.counter` in the
[general_counter format](#general_counter-format) is plotted automatically.
Keep the single quotes so that `tracer.sh` expands `$OUTPUT`:

```
$ scripts/tracer.sh -t './my_sampler.sh > $OUTPUT/my.counter' "sleep 5"
```

## Kprobe call-count counters

`--probe FUNC` installs a kprobe on the given kernel symbol for the duration
of the target command and reports its cumulative hit count as one column in
`probe.counter`. The slope of each track on the Perfetto timeline is the call
rate of that function — useful for things that have no dedicated tracepoint.
Repeat the option or pass a comma-separated list to probe several symbols at
once:

```
$ scripts/tracer.sh --ftrace sched -o trace_output \
    --probe arm_smmu_atc_inv_domain,__arm_smmu_tlb_inv_range \
    "sleep 5"
```

Under the hood this writes `p:<sanitized_name> <FUNC>` to
`/sys/kernel/tracing/kprobe_events` (lands in the default `kprobes/` group),
samples `kprobe_profile` once per second, and removes the probes on exit.
Symbols that the kernel does not expose to kprobes (inlined, `notrace`,
missing) cause the helper to abort with an error before the target command
runs.
