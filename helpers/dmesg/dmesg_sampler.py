#!/usr/bin/env python3
"""Stream new kernel log records (/dev/kmsg) into a raw file until terminated.

Each record carries a timestamp, but of a clock that can be minutes off the boot
clock of the other tracks: it stops during suspend and runs slow in some VMs. So
replace it with the boot time at which the record arrives.
parser/dmesg_parser.py turns each record into a Perfetto instant event.
"""

import argparse
import os
import time

ap = argparse.ArgumentParser()
ap.add_argument("-o", "--output", required=True, help="raw output file")
args = ap.parse_args()

kmsg = os.open("/dev/kmsg", os.O_RDONLY)
os.lseek(kmsg, 0, os.SEEK_END)  # skip what was logged before the recording
with open(args.output, "wb", buffering=0) as out:
    while True:
        try:
            record = os.read(kmsg, 8192)  # always exactly one record
        except BrokenPipeError:
            continue  # records were overwritten before we read them
        usec = time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000
        # pri,seq,usec,flags;message
        pri, seq, _, rest = record.split(b",", 3)
        out.write(b"%s,%s,%d,%s" % (pri, seq, usec, rest))
