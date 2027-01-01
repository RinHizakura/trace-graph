# trace-graph

Record ftrace events and system counters while a command runs, and view them on
one timeline in [Perfetto UI](https://ui.perfetto.dev/).

## Quick start

```
$ pip install perfetto
$ scripts/tracer.sh "sleep 5"
$ scripts/open_trace.py
```

`tracer.sh` writes `./trace.pftrace`. `open_trace.py [FILE]` opens it in Perfetto UI
by serving it once from `127.0.0.1:9001`; you can also drag the file into the page.

### Trace on a remote machine

Run `open_trace.py` there, then use either way to reach it from your own browser:

- **SSH tunnel** (encrypted, nothing exposed): run
  `ssh -L 9001:127.0.0.1:9001 <remote host>` on your own machine and visit the
  URL that `open_trace.py` prints.
- **Direct IP** (trusted networks only): pass the remote machine's own IP, visit
  the printed URL, click *Open in Perfetto* and accept the prompt. Until it is
  downloaded, anyone who can reach that IP can fetch the trace, unencrypted.

  ```
  $ scripts/open_trace.py --host 192.168.1.50
  ```

### Target command

`tracer.sh` calls `sudo` itself, and the target command also runs as root.
Pipes and quotes work, as in `"dd if=/dev/zero bs=1M count=100 | sha256sum"`.
Press Ctrl-C to stop it early; the trace is still written.

## Choosing what to record

```
$ scripts/tracer.sh --ftrace sched,irq --tracer ss,diskstats "sleep 5"
```

The options below can be combined and repeated, and the long ones take
comma-separated lists. With none of them, `--ftrace sched` is used.

| Option             | Records                                                        |
|--------------------|----------------------------------------------------------------|
| `--ftrace sched`   | Task switches                                                  |
| `--ftrace irq`     | Hard and soft IRQ entry/exit                                   |
| `--ftrace bio`     | Block requests, from issue to completion                       |
| `--ftrace nvme`    | NVMe commands, from setup to completion                        |
| `--ftrace cpuidle` | CPU idle states                                                |
| `--ftrace all`     | Every kernel event (large traces)                              |
| `-e EVENT`         | One ftrace event, e.g. `-e sched/sched_switch`                 |
| `--tracer ss`      | TCP socket stats                                               |
| `--tracer netstat` | `/proc/net/netstat`, as events per second                      |
| `--tracer interrupts` | Interrupts per second for each IRQ                          |
| `--tracer diskstats`  | Throughput and IOPS per block device                        |
| `--tracer dmesg`      | Kernel log                                                  |
| `--tracer nvme-smart` | NVMe SMART log, needs `nvme-cli`. One device: `nvme-smart=/dev/nvme0` |
| `--probe FUNC`     | Calls per second of a kernel function, via kprobe              |
| `-t CMD`           | Your own sampler, see below                                    |

Other options:

- `-p`: limit ftrace to the target command and its children.
- `-o DIR`: where to keep the raw logs (default `/tmp/trace_log`). An existing
  directory is replaced only if it is empty or came from an earlier run.

## Adding your own data

Every `$OUTPUT/*.counter` file is plotted, one track per column:

```
# temp,power
[12345.67] 41,3.2
[12346.67] 42,3.5
```

Timestamps are seconds since boot, as in `/proc/uptime`. Samples taken before
the command starts are dropped. Run your sampler with `-t`, in single quotes so
that `tracer.sh` expands `$OUTPUT`. It must keep running until it is stopped:

```
$ scripts/tracer.sh -t './my_sampler.sh > $OUTPUT/my.counter' "sleep 5"
```

## Tests

```
$ pip install pytest
$ pytest ./parser/test_parser.py -v
```

## Why not Perfetto's own ftrace importer?

It gives more detail for plain kernel tracing. Use trace-graph to put other data
on the same timeline, or to control how events are grouped into tracks.
