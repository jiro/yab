#!/usr/bin/env python3
"""Judge the early-exit check runs by the rules fixed before the push
(research/early-exit-check/push-plan.md in the coordinator's notes).

For each artifact directory (<arm>-<trial>, holding swift-test.log,
stall-watch/ and crash/), print one TSV row:
  outcome   summary: swift-testing printed its "Test run with ..." line
            ended:   the host ended without a summary and was not stopped
            stall:   stopped by the watcher, host alive, log quiet >= 600 s
            slow:    stopped by the watcher, the log grew in the last 600 s
            nohost:  swift-testing never started
  ending    how the swift-testing host ended, from stall-watch/host-exit.txt
            (exit=N or signal=N; "stopped" when the watcher stopped it)
  swiftpm   SwiftPM's own line about the host, if any ("signal code N")
  fatal     the first "Fatal error" or uncaught exception line in the log
  crash     crash reports of the host: count and exception, and the first
            test frame on the crashed thread
  xctest    XCTest's last "Executed N tests, with F failures" line
  st_*      swift-testing tests started / passed / failed (one line per test)
  summary   the summary line's counts
  menu      whether SteadyMenuTests' menu test started in the full run
  spy       (spy arm) from the host's rlspy file: main-run-loop stops, how the
            outermost run loop returned, the exit() code, who queued the
            last stop (HIToolbox event thread, AppKit postEvent, other), and
            the first test frame on the stack of the first stop
  alone     the summary of the separate `swift test --filter SteadyMenuTests`
            (its own artifact, <arm>-<trial>-alone/steady-alone.log)

Usage: judge.py DIR...   (the <arm>-<trial> directories, not the -alone ones)
"""
import json, os, re, sys

MENU = "aKeptTabsMenuKeepsItsLinesWhileItsRowRedraws"


def read(path):
    try:
        return open(path, errors="replace").read()
    except OSError:
        return ""


def summary_of(log):
    m = re.search(r"Test run with (\d+) tests? in (\d+) suites? (passed|failed) after ([\d.]+) seconds(?: with (\d+) issues?)?", log)
    return f"{m.group(1)} tests {m.group(3)} {m.group(4)}s issues={m.group(5) or 0}" if m else ""


def crash_of(d):
    folder = os.path.join(d, "crash")
    names = sorted(f for f in os.listdir(folder) if f.startswith("swiftpm-testing-helper")) if os.path.isdir(folder) else []
    if not names:
        return "0"
    parts = []
    for name in names:
        text = read(os.path.join(folder, name))
        body = text.split("\n", 1)[1] if "\n" in text else ""
        try:
            doc = json.loads(body)
        except ValueError:
            parts.append(f"{name}: unreadable")
            continue
        exc = doc.get("exception", {})
        threads = doc.get("threads", [])
        crashed = next((t for t in threads if t.get("triggered")), threads[0] if threads else {})
        frame = next((f.get("symbol", "") for f in crashed.get("frames", []) if "Tests" in f.get("symbol", "")), "-")
        parts.append(f"{exc.get('type', '?')}/{exc.get('signal', '?')} {frame[:90]}")
    return f"{len(names)}: " + " | ".join(parts)


def spy_of(d):
    folder = os.path.join(d, "spy")
    if not os.path.isdir(folder):
        return "-"
    host = ""
    for name in sorted(os.listdir(folder)):
        text = read(os.path.join(folder, name))
        if "prog=swiftpm-testing-helper" in text and "RUN-ENTER main=1 depth=0" in text and len(text) > len(host):
            host = text
    if not host:
        return "no host file"
    stops = re.findall(r"^\S+ STOP-MAIN#(\d+)", host, re.M)
    ret = re.search(r"RUN-RETURN main=1 result=(\d+)", host)
    code = re.search(r"EXIT\((-?\d+)\) main=1 depth=0", host)
    blocks = len(re.findall(r"QUEUE-HITOOLBOX", host))
    queued = re.findall(r"QUEUED-BY\n(.*?)END-QUEUED", host, re.S)
    last = queued[-1] if queued else ""
    by = "hitoolbox" if "PushToCGEventQueue" in last else ("not-a-block" if "not inside a block" in last else ("other" if last else "-"))
    first = re.search(r"STOP-MAIN#1 .*?\n(.*?)END\n", host, re.S)
    frame = next((l.split()[3] for l in (first.group(1).splitlines() if first else []) if "Tests" in l and len(l.split()) > 3), "-")
    return (f"stops={len(stops)} hitoolbox_blocks={blocks} return={'stopped' if ret and ret.group(1) == '2' else (ret.group(1) if ret else '-')} "
            f"exit={code.group(1) if code else '-'} last_stop_by={by} first_stop_in={frame[:80]}")


def judge(d):
    log = read(os.path.join(d, "swift-test.log"))
    watch = os.path.join(d, "stall-watch")
    stopped = read(os.path.join(watch, "stopped.txt"))
    exits = re.findall(r"library=swift-testing (exit=\d+|signal=\d+)", read(os.path.join(watch, "host-exit.txt")))
    xctest = re.findall(r"Executed (\d+) tests?, with (?:\d+ tests? skipped and )?(\d+) failures?", log)
    summary = summary_of(log)
    started = len(re.findall(r"Test \S+\(.*\) started\.", log))
    passed = len(re.findall(r"Test \S+\(.*\) passed after", log))
    failed = len(re.findall(r"Test \S+\(.*\) failed after", log))
    swiftpm = re.search(r"exited with unexpected signal code \d+", log)
    fatal = re.search(r"(Fatal error: [^\n]{0,120}|Terminating app due to uncaught exception[^\n]{0,120})", log)
    rows = [l.split("\t") for l in read(os.path.join(watch, "watch.tsv")).splitlines()[1:]]
    host_seen = started > 0 or bool(exits) or any(len(r) > 3 and r[3] != "-" for r in rows)
    if summary:
        outcome = "summary"
    elif stopped:
        quiet = int(re.search(r"quiet=(\d+)s", stopped).group(1))
        alive = not re.search(r"host=-", stopped)
        outcome = "stall" if alive and quiet >= 600 else "slow"
    elif not host_seen:
        outcome = "nohost"
    else:
        outcome = "ended"
    ending = exits[-1] if exits else ("stopped" if stopped else "-")
    alone_log = os.path.join(d.rstrip("/") + "-alone", "steady-alone.log")
    alone = summary_of(read(alone_log)) or ("ran, no summary" if os.path.exists(alone_log) else "-")
    return [os.path.basename(d.rstrip("/")), outcome, ending, swiftpm.group(0) if swiftpm else "-",
            fatal.group(0) if fatal else "-", crash_of(d),
            f"{xctest[-1][0]}/{xctest[-1][1]}fail" if xctest else "-",
            str(started), str(passed), str(failed), summary or "-",
            "started" if re.search(rf"Test {MENU}\(\) started", log) else "no", spy_of(d), alone]


print("\t".join(["run", "outcome", "ending", "swiftpm", "fatal", "crash", "xctest",
                 "st_started", "st_passed", "st_failed", "summary", "menu", "spy", "alone"]))
for d in sys.argv[1:]:
    print("\t".join(judge(d)))
