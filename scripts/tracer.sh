#!/usr/bin/env bash
set -e

SYSFS_TRACE=/sys/kernel/tracing
[ -d $SYSFS_TRACE/events ] || SYSFS_TRACE=/sys/kernel/debug/tracing
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HELPERS_DIR="$SCRIPT_DIR/../helpers"

OUTPUT="/tmp/trace_log"
EVENT_LIST=()
ALL_EVENTS=0
PID=0
TRACERS=()
# What each bundled tracer samples; helpers/<name>/<name>_parser.py reads it.
declare -A SAMPLE_CMD=(
    [ss]="ss -tin"
    [netstat]="cat /proc/net/netstat"
    [interrupts]="cat /proc/interrupts"
    [diskstats]="cat /proc/diskstats"
)
declare -A BUNDLED=()
SAMPLE_DMESG=0
SAMPLE_NVME=0
NVME_DEVS=()
PROBE_LIST=()

function enable_event()
{
    EVENT=$1
    if [[ ! -e $SYSFS_TRACE/events/$EVENT/enable ]]; then
        echo "Error: this kernel has no ftrace event '$EVENT'" >&2
        exit 1
    fi
    echo write enable to $SYSFS_TRACE/events/$EVENT/enable
    echo 1 > $SYSFS_TRACE/events/$EVENT/enable
}

function ftrace_sampler()
{
    local phase=$1
    case $phase in
        setup)
            # Clean the trace buffer at start
            echo 0 > $SYSFS_TRACE/trace

            # Disable the trace first before we setup everything
            echo 0 > $SYSFS_TRACE/events/enable
            echo 0 > $SYSFS_TRACE/tracing_on

            # Large per-CPU buffer so heavy event rates don't
            # overwrite the ring buffer mid-trace, but at most a quarter of
            # the available memory in total.
            local kb
            kb=$(awk -v cpus="$(nproc --all)" '/^MemAvailable/ { print int($2 / 4 / cpus) }' /proc/meminfo)
            echo $((kb < 100000 ? kb : 100000)) > $SYSFS_TRACE/buffer_size_kb

            # Use the boot clock so ftrace timestamps line up with /proc/uptime
            # (the clock the samplers and START_TS use); the trace_clock write
            # must happen while the buffer is empty.
            echo boot > $SYSFS_TRACE/trace_clock

            if [[ $ALL_EVENTS -eq 1 ]]; then
                echo Enable all events
                enable_event ""
            else
                for ev in ${EVENT_LIST[@]}; do
                    echo Enable event $ev
                    enable_event $ev
                done
            fi

            # Choose the tracer with target setting
            echo event-fork > $SYSFS_TRACE/trace_options
            echo 1 > $SYSFS_TRACE/options/record-tgid
            echo nop > $SYSFS_TRACE/current_tracer
            ;;
        start)
            local cpid=$2
            # Extra setting to focus on the process from the command
            if [[ $PID -eq 1 ]]; then
                # The filter takes global PIDs, which differ from ours inside WSL or
                # a container, so look up the one ftrace logged for the marker.
                cpid=$(sed -n 's/.*-\([0-9][0-9]*\) .*: trace-graph-target$/\1/p' $SYSFS_TRACE/trace)
                if [[ -z "$cpid" ]]; then
                    # An empty filter would record every process.
                    echo "Error: -p could not find the PID of the command in ftrace" >&2
                    exit 1
                fi
                echo 0 > $SYSFS_TRACE/tracing_on
                echo > $SYSFS_TRACE/trace
                echo $cpid > $SYSFS_TRACE/set_event_pid
            fi
            echo 1 > $SYSFS_TRACE/tracing_on
            ;;
        stop)
            echo 0 > $SYSFS_TRACE/tracing_on
            echo 0 > $SYSFS_TRACE/events/enable

            # Output result
            cat $SYSFS_TRACE/trace > "$FTRACE_OUTPUT"

            # Cleanup the change of ftrace
            echo > $SYSFS_TRACE/set_event_pid
            echo nop > $SYSFS_TRACE/current_tracer
            echo local > $SYSFS_TRACE/trace_clock
            # Shrink the buffer back so the RAM isn't held between traces
            echo 1408 > $SYSFS_TRACE/buffer_size_kb
            ;;
    esac
}

# Append the output of a command to FILE every second, each time after a
# "@TS <seconds>" line. Parsing waits until the end to keep this loop cheap.
# Usage: sample FILE CMD...
function sample()
{
    local out=$1
    shift
    while true; do
        {
            echo "@TS $(awk '{print $1}' /proc/uptime)"
            "$@" 2>/dev/null || true
        } >> "$out"
        sleep 1
    done
}

# Stop whatever is still running. Also the EXIT trap, so that no error or signal
# leaves the target, a sampler or ftrace active.
function stop_recording()
{
    trap - EXIT
    if [[ -n "$CPID" ]]; then
        # SIGKILL: the target may still be SIGSTOP'd, which would queue SIGTERM.
        # Its children too, as a pipeline runs in those.
        pkill -KILL -P "$CPID" 2>/dev/null || true
        kill -KILL "$CPID" 2>/dev/null || true
    fi
    # Removing a kprobe clears the ftrace buffer, so the probe sampler may only
    # exit once that is saved: while it is stopped, its SIGTERM stays pending.
    if [[ -n "$PROBE_PID" ]]; then
        kill -STOP "$PROBE_PID" 2>/dev/null || true
    fi
    for pid in "${TRACER_PIDS[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
    if [[ $FTRACE -eq 1 ]]; then
        ftrace_sampler stop || true
        echo "ftrace sampler stopped. Output: $FTRACE_OUTPUT"
    fi
    if [[ -n "$PROBE_PID" ]]; then
        kill -CONT "$PROBE_PID" 2>/dev/null || true
    fi
    for pid in "${TRACER_PIDS[@]}"; do
        wait "$pid" 2>/dev/null || true
    done
}

# Run all the post-cmd reductions: convert each bundled sampler's raw file
# into a general_counter file. Pre-command warmup samples are not trimmed
# here — parser/main.py reads $OUTPUT/start_ts and filters at plot time so
# the raw artifacts on disk stay complete.
function post_parse()
{
    for name in "${RAW_NAMES[@]}"; do
        echo "Parsing: $name"
        as_user "$HELPERS_DIR/$name/${name}_parser.py" -i "$OUTPUT/$name.raw" -o "$OUTPUT"
    done
}

# Run a command as the user who invoked sudo: the perfetto package usually lives
# in their ~/.local or venv, and the trace file should belong to them.
function as_user()
{
    if [[ -n "$SUDO_USER" ]]; then
        sudo -u "$SUDO_USER" -H env PATH="${CALLER_PATH:-$PATH}" "$@"
    else
        "$@"
    fi
}

function print_help()
{
    cat <<EOF
Usage: $(basename "$0") [options] [--] cmd...

Record cmd and write trace.pftrace to the current directory.

  -h                   show this help text
  -o DIR               raw log directory (default: /tmp/trace_log)
  -p                   limit ftrace to cmd and its children

What to record. All can be combined and repeated, and the long options take
comma-separated lists. With none of them, --ftrace sched is used.

  --ftrace all         every ftrace event
  --ftrace bio         block requests, from issue to completion
  --ftrace cpuidle     CPU idle states
  --ftrace irq         hard and soft IRQs
  --ftrace nvme        NVMe commands, from setup to completion
  --ftrace sched       task switches
  -e EVENT             one ftrace event, e.g. sched/sched_switch

  --tracer ss          TCP socket stats (ss -tin)
  --tracer netstat     /proc/net/netstat, per second
  --tracer interrupts  /proc/interrupts, per second
  --tracer diskstats   throughput and IOPS from /proc/diskstats
  --tracer dmesg       kernel log
  --tracer nvme-smart  NVMe SMART log of every device, or nvme-smart=/dev/nvme0

  --probe FUNC         calls per second of a kernel function, via kprobe
  -t CMD               your own helper, run alongside cmd
EOF
}

function add_ftrace_preset()
{
    local IFS=','
    local item
    for item in $1; do
        [ -z "$item" ] && continue
        case "$item" in
            all) ALL_EVENTS=1;;
            bio) EVENT_LIST+=("block/block_rq_issue" "block/block_rq_complete");;
            cpuidle) EVENT_LIST+=("power/cpu_idle");;
            irq) EVENT_LIST+=("irq/irq_handler_entry" "irq/irq_handler_exit" \
                              "irq/softirq_entry" "irq/softirq_exit");;
            nvme) EVENT_LIST+=("nvme/nvme_setup_cmd" "nvme/nvme_complete_rq");;
            sched) EVENT_LIST+=("sched/sched_switch");;
            *) echo "Unknown --ftrace preset: $item" >&2; print_help; exit 1;;
        esac
    done
}

function add_bundled_tracer()
{
    local IFS=','
    local item
    for item in $1; do
        [ -z "$item" ] && continue
        case "$item" in
            dmesg) SAMPLE_DMESG=1;;
            nvme-smart) SAMPLE_NVME=1;;
            nvme-smart=*) SAMPLE_NVME=1; NVME_DEVS+=("${item#nvme-smart=}");;
            *)
                if [[ -z "${SAMPLE_CMD[$item]}" ]]; then
                    echo "Unknown --tracer name: $item" >&2; print_help; exit 1
                fi
                BUNDLED[$item]=1;;
        esac
    done
}

function add_probe()
{
    local IFS=','
    local item
    for item in $1; do
        [ -z "$item" ] && continue
        PROBE_LIST+=("$item")
    done
}

ORIG_ARGS=("$@")
while getopts ":o:e:t:ph-:" opt
do
    case $opt in
        -)
            case "$OPTARG" in
                ftrace)
                    val="${!OPTIND}"; OPTIND=$((OPTIND + 1))
                    add_ftrace_preset "$val";;
                tracer)
                    val="${!OPTIND}"; OPTIND=$((OPTIND + 1))
                    add_bundled_tracer "$val";;
                probe)
                    val="${!OPTIND}"; OPTIND=$((OPTIND + 1))
                    add_probe "$val";;
                help) print_help; exit 0;;
                *) echo "Unknown option --$OPTARG" >&2; print_help; exit 1;;
            esac;;
        o)
            OUTPUT="$OPTARG";;
        e)
            EVENT_LIST+=("$OPTARG");;
        p)
            PID=1;;
        t)
            TRACERS+=("$OPTARG");;
        h)
            print_help; exit 0;;
        :)
            echo "Error: option -$OPTARG requires an argument" >&2
            exit 1;;
        \?)
            echo "Error: unknown option -$OPTARG" >&2
            exit 1;;
    esac
done

shift $(($OPTIND - 1))
CMD=$*
# One argument is a shell command line; several are a command and its arguments.
if [[ $# -eq 1 ]]; then
    TARGET=(bash -c "$1")
else
    TARGET=("$@")
fi

if [ "$CMD" == "" ]; then
    echo "Error: no command specified" >&2
    exit 1
fi

if [[ $EUID -ne 0 ]]; then
    exec sudo env CALLER_PATH="$PATH" "$SCRIPT_DIR/$(basename "$0")" "${ORIG_ARGS[@]}"
fi

# Check before recording, so a missing package doesn't surface only afterwards.
if ! as_user python3 -c 'import perfetto'; then
    echo "Error: Python package 'perfetto' not found, run: pip install perfetto" >&2
    exit 1
fi

OUT_FILE=.
[[ -e trace.pftrace ]] && OUT_FILE=trace.pftrace
if ! as_user test -w "$OUT_FILE"; then
    echo "Error: cannot write $PWD/trace.pftrace, run from another directory" >&2
    exit 1
fi

# We are root: only replace a directory that an earlier run created.
if [[ -e "$OUTPUT" && ! -e "$OUTPUT/start_ts" ]] &&
   ! { [[ -d "$OUTPUT" ]] && [[ -z "$(ls -A "$OUTPUT")" ]]; }; then
    echo "Error: $OUTPUT exists and is not a tracer.sh output directory, refusing to overwrite it" >&2
    exit 1
fi
rm -rf "$OUTPUT"
mkdir -p "$OUTPUT"
# Mark the directory as ours now, so a failed run can still be overwritten.
touch "$OUTPUT/start_ts"
FTRACE_OUTPUT="$OUTPUT/ftrace.log"

# Translate the convenience long options into a bundled sampler (run alongside
# the target via the same -t machinery) plus a parse step run after it stops.
# TRACERS are eval'd, hence the @Q quoting.
RAW_NAMES=("${!BUNDLED[@]}")
for name in "${!BUNDLED[@]}"; do
    TRACERS+=("sample ${OUTPUT@Q}/$name.raw ${SAMPLE_CMD[$name]}")
done
if [[ $SAMPLE_DMESG -eq 1 ]]; then
    # Not in RAW_NAMES: parser/main.py picks up $OUTPUT/dmesg.log directly,
    # like ftrace.log.
    TRACERS+=("${HELPERS_DIR@Q}/dmesg/dmesg_sampler.py -o ${OUTPUT@Q}/dmesg.log")
fi
if [[ $SAMPLE_NVME -eq 1 ]]; then
    nvme_dev_args=""
    for d in "${NVME_DEVS[@]}"; do
        nvme_dev_args+=" -d ${d@Q}"
    done
    TRACERS+=("${HELPERS_DIR@Q}/nvme_smart/nvme_smart_sampler.sh -o ${OUTPUT@Q}/nvme_smart.raw -p 1$nvme_dev_args")
    RAW_NAMES+=(nvme_smart)
fi
if [[ ${#PROBE_LIST[@]} -gt 0 ]]; then
    probe_args=""
    for f in "${PROBE_LIST[@]}"; do
        probe_args+=" -f ${f@Q}"
    done
    TRACERS+=("${HELPERS_DIR@Q}/probe/probe_sampler.sh -o ${OUTPUT@Q}/probe.raw -p 1$probe_args")
    RAW_NAMES+=(probe)
fi

if [[ $ALL_EVENTS -eq 0 && ${#EVENT_LIST[@]} -eq 0 && ${#TRACERS[@]} -eq 0 ]]; then
    add_ftrace_preset sched
fi

FTRACE=0
if [[ $ALL_EVENTS -eq 1 || ${#EVENT_LIST[@]} -gt 0 ]]; then
    FTRACE=1
else
    echo "No event is selected for ftrace, will skip ftrace part."
fi

CPID=
TRACER_PIDS=()
PROBE_PID=
trap stop_recording EXIT
if [[ $FTRACE -eq 1 ]]; then
    ftrace_sampler setup
fi

# Start tracers BEFORE the target command so the kernel-side setup (kprobe
# registration, file opens, ...) is complete and we know they're healthy
# before any cmd output is sampled. The command is launched in a subshell
# that SIGSTOPs itself just before exec'ing $TARGET so we get the cmd's real
# PID into $CPID (exec keeps the PID) and have a precise moment to write
# the ftrace pid filter and capture START_TS. SIGCONT releases it.
#
# Ctrl-C ends the target, not this script, so the trace is still produced. Bash
# makes background jobs ignore SIGINT, hence --default-signal. The PATH of the
# caller comes first, as sudo resets it and would miss their own programs.
trap : INT
trap 'pkill -TERM -P "$CPID"; kill -TERM "$CPID" 2>/dev/null' TERM
MARKER=/dev/null
if [[ $FTRACE -eq 1 && $PID -eq 1 ]]; then
    MARKER=$SYSFS_TRACE/trace_marker
    echo 1 > $SYSFS_TRACE/tracing_on
fi
(exec env --default-signal=INT PATH="${CALLER_PATH:+$CALLER_PATH:}$PATH" bash -c \
    'echo trace-graph-target > "$0"; kill -STOP $$; exec "$@"' "$MARKER" "${TARGET[@]}") &
CPID=$!

# Wait until the child is actually stopped so set_event_pid is written
# against a task the kernel knows; /proc/<pid>/stat field 3 = 'T' when
# stopped.
while :; do
    state=$(awk '{print $3}' "/proc/$CPID/stat" 2>/dev/null) || break
    [ "$state" = "T" ] && break
done
echo "Prepared command '$CMD' (pid=$CPID), waiting for tracer setup..."

if [[ $FTRACE -eq 1 ]]; then
    ftrace_sampler start $CPID
fi

for tracer in "${TRACERS[@]}"; do
    # Background inside eval so the cmd runs as a direct child of this shell.
    # `eval "$tracer" &` would fork a subshell first; $! would then be the
    # subshell PID and the actual tracer survives cleanup as an orphan.
    eval "$tracer &"
    TRACER_PIDS+=($!)
    echo "Started tracer '$tracer' pid=${TRACER_PIDS[-1]}"
done
if [[ ${#PROBE_LIST[@]} -gt 0 ]]; then
    PROBE_PID=${TRACER_PIDS[-1]}  # always added last
fi

# Give tracers a moment to finish their setup phase, then verify each one is
# still alive. A tracer that died during setup (e.g. kprobe registration
# failed) would otherwise leave the command running with no data and break
# post-parsing on the missing raw file.
if [[ ${#TRACER_PIDS[@]} -gt 0 ]]; then
    sleep 0.5
    for i in "${!TRACER_PIDS[@]}"; do
        pid=${TRACER_PIDS[$i]}
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "Error: tracer '${TRACERS[$i]}' exited during startup" >&2
            exit 1
        fi
    done
fi

# Capture the start timestamp (matches /proc/uptime which the samplers use)
# and release the command. Parsers will drop any sample whose @TS is earlier
# than this so the warmup window doesn't show up on the timeline; the
# timestamp is also persisted to $OUTPUT/start_ts so downstream tools can
# read it back without re-deriving from the parser CLI.
START_TS=$(awk '{print $1}' /proc/uptime)
echo "$START_TS" > "$OUTPUT/start_ts"
kill -CONT "$CPID"
echo "Command released at @TS=$START_TS, press Ctrl-C to stop it early"

# Stop error exit temporary to make sure we can get the return code of the command
set +e
while :; do
    wait "$CPID"
    ret=$?
    # A trapped signal interrupts wait while the command is still running.
    kill -0 "$CPID" 2>/dev/null || break
done
set -e
CPID=
echo "Command '$CMD' finished. Return code: $ret"

stop_recording
trap - INT TERM

if [[ -n "$SUDO_USER" ]]; then
    chown -R "$SUDO_USER" "$OUTPUT"
fi
post_parse
echo "Raw logs: $OUTPUT"
as_user "$SCRIPT_DIR/../parser/main.py" "$OUTPUT" --output trace.pftrace
for name in "${RAW_NAMES[@]}"; do
    if ! awk -v start="$START_TS" '$1 == "@TS" && $2 >= start { n++ } END { exit !n }' \
            "$OUTPUT/$name.raw"; then
        echo "[WARN] $name is missing from the trace: it is sampled once per second" \
             "and the command ended before that. Record for longer."
    fi
done
echo "Done. Trace: $PWD/trace.pftrace"
echo "To view it in Perfetto UI run:"
echo "  $SCRIPT_DIR/open_trace.py trace.pftrace"
exit $ret
