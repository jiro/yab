#!/usr/bin/env python3
"""Temporary, for the early-exit check on a fork. Records how each test host
that `swift test` starts ends, without touching `swift test`: SwiftPM prints
nothing when the swift-testing host exits 0 before its summary, so the exit
status has to be read from outside.

Every second it looks for new swiftpm-testing-helper processes, and for each
one it asks the kernel for that process's exit status (kqueue EVFILT_PROC with
NOTE_EXIT | NOTE_EXITSTATUS, which works for processes that are not our
children). One line per host goes to <out>:
  <epoch> pid=<pid> library=<xctest|swift-testing> exit=<code>|signal=<n>

Usage: hostexit.py <out-file>   (runs until killed)
"""
import os, select, subprocess, sys, time

NOTE_EXITSTATUS = 0x04000000
out = sys.argv[1]
kq = select.kqueue()
seen = {}


def note(line):
    with open(out, "a") as f:
        f.write(f"{time.time():.3f} {line}\n")


while True:
    try:
        ps = subprocess.run(["pgrep", "-fl", "swiftpm-testing-helper"], capture_output=True, text=True).stdout
    except OSError:
        ps = ""
    for line in ps.splitlines():
        pid_text, _, args = line.partition(" ")
        if not pid_text.isdigit():
            continue
        pid = int(pid_text)
        if pid in seen:
            continue
        library = "swift-testing" if "swift-testing" in args else "xctest"
        seen[pid] = library
        ev = select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                           fflags=select.KQ_NOTE_EXIT | NOTE_EXITSTATUS)
        try:
            kq.control([ev], 0, 0)
            note(f"pid={pid} library={library} started")
        except OSError as e:
            note(f"pid={pid} library={library} not-watched ({e.strerror})")
    for e in kq.control(None, 8, 1.0):
        st = e.data
        how = f"exit={os.WEXITSTATUS(st)}" if os.WIFEXITED(st) else f"signal={os.WTERMSIG(st)}"
        note(f"pid={e.ident} library={seen.get(e.ident, '?')} {how}")
