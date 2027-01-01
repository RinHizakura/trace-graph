import re


def _findall_first(pattern, line):
    try:
        return re.findall(pattern, line)[0]
    except IndexError:
        print(f"[ERROR] No match for pattern {pattern!r} in line: {line}")
        raise


class DurationTracker:

    def __init__(self):
        self.data = {}
        self.missing_starts = 0

    def entry(self, name, data):
        if self.data.get(name) != None:
            print(
                f"[WARN] Missing the paired end event for {name}, data({self.data[name]}) will be ignored"
            )

        # The data should be a pair of (name, timestamp)
        assert isinstance(data, tuple)
        self.data[name] = data
        return True

    def exit(self, name, timestamp):
        if not self.data.get(name):
            self.missing_starts += 1
            return None

        data = self.data[name]
        self.data.pop(name)
        name = data[0]
        start = data[1]
        dur = timestamp - start
        return (name, start, dur)


def handle_sched_switch_event(info, cpu, duration, timestamp):
    regex = (
        r"prev_comm=(.+?) prev_pid=(\d+) prev_prio=\S+ prev_state=\S+ "
        r"==> next_comm=(.+?) next_pid=(\d+) next_prio=\S+"
    )
    prev, prev_pid, cur, cur_pid = _findall_first(regex, info)

    # Ignore the swapper thread
    if not "swapper" in cur:
        duration.entry(f"sched-{cur_pid}@{cpu}", (f"{cur}-{cur_pid}", timestamp))

    if not "swapper" in prev:
        return duration.exit(f"sched-{prev_pid}@{cpu}", timestamp)
    else:
        return None


def handle_cpu_idle_event(info):
    d = _findall_first(r"state=(\d+) cpu_id=(\d+)", info)
    state, cpu_id = int(d[0]), int(d[1])
    if 4294967295 == state:
        state = 0
    else:
        state += 1
    return (f"CPU{cpu_id:03d}", state)


def handle_bio_start_event(info, task, duration, timestamp):
    key = _findall_first(
        r"(\d+),(\d+) \w+ \d+ \(\w*\) (\d+) \+ (\d+) (?:[\w,]+ )?\[.+\]$", info
    )
    # No cpu in the key: a request is usually completed on a different CPU
    # (IRQ affinity) than the one that issued it.
    # block_rq_issue fires in the submitting task's context, so the ftrace
    # line prefix (comm-pid) identifies who issued the request.
    duration.entry(f"block_rq-{'_'.join(key)}", (task, timestamp))


def handle_bio_end_event(info, duration, timestamp):
    key = _findall_first(r"(\d+),(\d+) \w+ \(\w*\) (\d+) \+ (\d+) ", info)
    exit_info = duration.exit(f"block_rq-{'_'.join(key)}", timestamp)
    return f"{key[0]},{key[1]}", exit_info


def handle_nvme_setup_event(info, task, duration, timestamp):
    # nvme0: disk=nvme0n1, qid=1, cmdid=8202, nsid=1, flags=0x0, meta=0x0,
    # cmd=(nvme_cmd_read slba=190896, len=7, ...)
    # Admin commands have no "disk=..." part.
    ctrl, qid, cmdid, opcode = _findall_first(
        r"nvme(\d+): (?:disk=\S+, )?qid=(\d+), cmdid=(\d+), .*cmd=\((\S+)", info
    )
    # ponytail: cmdid low 12 bits are the blk-mq tag, upper bits are a
    # generation counter (kernel >= 5.17; older kernels have no genctr so
    # the mask is a no-op).
    tag = int(cmdid) & 0xFFF
    # nvme_setup_cmd fires in the submitting task's context, so the ftrace
    # line prefix (comm-pid) identifies who issued the command.
    duration.entry(
        f"nvme_cmd-{ctrl}_{qid}_{cmdid}", (f"{opcode} tag={tag} {task}", timestamp)
    )


def handle_nvme_complete_event(info, duration, timestamp):
    # nvme0: disk=nvme0n1, qid=1, cmdid=8202, res=0x0, retries=0, ...
    ctrl, qid, cmdid = _findall_first(
        r"nvme(\d+): (?:disk=\S+, )?qid=(\d+), cmdid=(\d+)", info
    )
    exit_info = duration.exit(f"nvme_cmd-{ctrl}_{qid}_{cmdid}", timestamp)
    return f"nvme{ctrl}-q{qid}", exit_info


def handle_irq_start_event(info, cpu, duration, timestamp):
    """irq_handler_entry and softirq_entry"""
    kind, number, irq, softirq = _findall_first(
        r"^(irq|vec)=(\d+) (?:name=(.+)|\[action=(.+)\])", info
    )
    duration.entry(f"{kind}-{number}@{cpu}", (irq or softirq, timestamp))


def handle_irq_end_event(info, cpu, duration, timestamp):
    """irq_handler_exit and softirq_exit"""
    kind, number = _findall_first(r"^(irq|vec)=(\d+)", info)
    return duration.exit(f"{kind}-{number}@{cpu}", timestamp)


# Slices grouped by CPU. Start event -> handler, end event -> (group, handler)
CPU_STARTS = {
    "irq_handler_entry": handle_irq_start_event,
    "softirq_entry": handle_irq_start_event,
}
CPU_ENDS = {
    "irq_handler_exit": ("irq_handler", handle_irq_end_event),
    "softirq_exit": ("softirq", handle_irq_end_event),
}
# The same for requests, grouped by device or hardware queue instead.
REQUEST_STARTS = {
    # Not block_rq_insert: it is skipped when the disk has no I/O scheduler.
    "block_rq_issue": handle_bio_start_event,
    "nvme_setup_cmd": handle_nvme_setup_event,
}
REQUEST_ENDS = {
    "block_rq_complete": ("block_rq", handle_bio_end_event),
    "nvme_complete_rq": ("nvme_cmd", handle_nvme_complete_event),
}


def parse_ftrace(trace, file, start_ts=None):
    # ftrace line: name-pid (tgid) [cpu] stat time: event: info
    # ``start_ts`` (seconds, boot clock — matches /proc/uptime and tracer.sh's
    # $OUTPUT/start_ts) drops events from the pre-command warmup window so the
    # ftrace timeline starts at the same moment as the counter tracks.
    name = r"[\w<>\-.:/() ]"
    regex = rf"({name}+)-(\d+)\s+(\([\d -]+\))\s+\[(\d+)\]\s+([\w.]+)\s+(\d+\.\d+):\s+(\w+):\s(.+)"

    duration = DurationTracker()
    # Overlapping request slices (many commands in flight on one queue or
    # device) buffered here and emitted onto sibling "lane" tracks at the
    # end: Perfetto's track model only nests slices, two overlapping slices
    # on one track render with garbage widths.
    pending = {}
    timestamp = None

    for line in file:
        sample = line.strip()

        written = re.match(r"# entries-in-buffer/entries-written: (\d+)/(\d+)", sample)
        if written and int(written[1]) < int(written[2]):
            print(
                f"[WARN] ftrace buffer overflowed: only the last {written[1]} of "
                f"{written[2]} events were kept. Record fewer events or for less time"
            )

        items = re.findall(regex, sample)
        if not items:
            continue

        items = items[0]
        # Define every field of the ftrace sample
        name, process_id, tgid, cpu, stat, time, event, info = (
            items[0],
            int(items[1]),
            items[2],
            int(items[3]),
            items[4],
            float(items[5]),
            items[6],
            items[7],
        )

        if start_ts is not None and time < start_ts:
            continue

        # Perfetto wants nanoseconds
        timestamp = int(time * 10**9)

        exit_info = None
        if event == "sched_switch":
            exit_info = handle_sched_switch_event(info, cpu, duration, timestamp)
            if not exit_info:
                continue
        elif event == "cpu_idle":
            counter_name, value = handle_cpu_idle_event(info)
            counter_uuid = trace.make_track(
                f"{event}/{counter_name}",
                name=counter_name,
                parent_key=event,
                counter=True,
            )
            trace.add_counter_event(counter_uuid, timestamp, value)
            continue
        elif event in CPU_STARTS:
            CPU_STARTS[event](info, cpu, duration, timestamp)
            continue
        elif event in CPU_ENDS:
            event, handler = CPU_ENDS[event]
            exit_info = handler(info, cpu, duration, timestamp)
        elif event in REQUEST_STARTS:
            task = f"{name}-{process_id}"
            REQUEST_STARTS[event](info, task, duration, timestamp)
            continue
        elif event in REQUEST_ENDS:
            event, handler = REQUEST_ENDS[event]
            track_name, exit_info = handler(info, duration, timestamp)
            if exit_info:
                pending.setdefault((event, track_name), []).append((*exit_info, info))
                continue

        if event in ("sched_switch", "irq_handler", "softirq"):
            track_key = track_name = f"CPU{cpu}"
        elif event in ("block_rq", "nvme_cmd"):
            track_key = track_name
        else:
            # Keyed by PID alone: exec changes the name.
            track_key, track_name = f"thread:{process_id}", f"{name}-{process_id}"
        track_uuid = trace.make_track(
            f"{event}/{track_key}", name=track_name, parent_key=event
        )

        if exit_info:
            (slice_name, start, dur) = exit_info
            trace.add_complete_event(track_uuid, slice_name, start, dur, info)
        else:
            trace.add_instant_event(track_uuid, name, timestamp, info)

    if duration.missing_starts:
        print(
            f"[INFO] {duration.missing_starts} tasks, IRQs or I/O requests began "
            "before the recording, so their first slice is missing"
        )

    # Tasks still on a CPU when the trace ended have no switch-out event.
    running = {}
    for key, data in duration.data.items():
        if key.startswith("sched-"):
            running[key.rpartition("@")[2]] = data
    for cpu, (task, start) in running.items():
        track_uuid = trace.make_track(
            f"sched_switch/CPU{cpu}", name=f"CPU{cpu}", parent_key="sched_switch"
        )
        trace.add_complete_event(
            track_uuid, task, start, timestamp - start, "still running at trace end"
        )

    emit_lanes(trace, pending)


def emit_lanes(trace, pending):
    """Emit buffered overlapping slices onto per-lane sibling tracks.

    Greedy interval partitioning: sort by start time, place each slice on
    the first lane that is already free, open a new lane otherwise.
    """
    for (event, track_name), slices in pending.items():
        base_key = f"{event}/{track_name}"
        trace.make_track(base_key, name=track_name, parent_key=event)
        slices.sort(key=lambda s: s[1])
        lane_ends = []
        for slice_name, start, dur, info in slices:
            for i, end in enumerate(lane_ends):
                if end < start:
                    lane_ends[i] = start + dur
                    break
            else:
                i = len(lane_ends)
                lane_ends.append(start + dur)
            track_uuid = trace.make_track(
                f"{base_key}/{i}", name=f"{i}", parent_key=base_key
            )
            trace.add_complete_event(track_uuid, slice_name, start, dur, info)
