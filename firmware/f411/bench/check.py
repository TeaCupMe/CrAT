"""Hardware smoke test for the dedicated BlackPill F411 bench. No Flash writes."""

import argparse
import hashlib
import json
import os
import select
import subprocess
import time
from pathlib import Path

from observe import events, level, open_line, require, uart

ROOT = Path(__file__).resolve().parent
CASES = {
    "initialization": ["STATUS"],
    "switching": ["ON", "OFF", "ON"],
    "idempotency": ["ON", "ON", "OFF", "OFF"],
    "status": ["STATUS", "ON", "STATUS"],
    "invalid_input": ["INVALID", "ON", "INVALID"],
}


def pulse(probe):
    # Drive NRST only. No debug connection and no system-reset fallback.
    p = subprocess.run(
        [
            "JLinkExe",
            "-USB",
            probe,
            "-AutoConnect",
            "0",
            "-NoGui",
            "1",
            "-ExitOnError",
            "1",
            "-CommandFile",
            "pulse.jlink",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=12,
        stdin=subprocess.DEVNULL,
    )
    require(not p.returncode and "Script processing completed" in p.stdout, p.stdout)
    time.sleep(1)


def exchange(u, line, cmd, before, rows):
    require(level(line) == before, f"unexpected BCM27 level before {cmd}")
    require(not events(line), "unexpected edge between commands")
    require(not u.in_waiting, "unexpected UART data between commands")
    after = int(cmd == "ON") if cmd in ("ON", "OFF") else before
    answer = {"ON": "OK", "OFF": "OK", "STATUS": "ON" if before else "OFF"}.get(cmd, "ERROR")
    sent = time.monotonic_ns()
    u.write((cmd + "\r\n").encode())
    u.flush()
    end = time.monotonic_ns()
    data = bytearray()
    lf = None
    sample = None
    while True:
        now = time.monotonic_ns()
        if sample is None and now >= end + 100_000_000:
            sample = level(line)
            at = (now - end) / 1e6
        until = end + (
            100_000_000 if sample is None else 200_000_000 if lf is not None else 500_000_000
        )
        if now >= until:
            break
        if select.select([u.fileno()], [], [], (until - now) / 1e9)[0]:
            data.extend(u.read(256))
            if lf is None and b"\r\n" in data:
                lf = (time.monotonic_ns() - end) / 1e6
    last = level(line)
    transitions = events(line)
    row = dict(
        command=cmd,
        reply=data.decode("ascii", "replace"),
        reply_ms=lf,
        initial=before,
        sample_ms=at,
        sample=sample,
        final=last,
        edges=[dict(ms=(t - sent) / 1e6, high=v, seq=n) for t, v, n in transitions],
    )
    print(json.dumps(row), flush=True)
    rows.append(row)
    require(data == (answer + "\r\n").encode() and lf is not None and lf <= 500, "UART mismatch")
    require(at <= 110 and sample == last == after, "GPIO sample mismatch or host delayed")
    require(
        [v for t, v, n in transitions] == ([after] if before != after else []),
        "missing or extra BCM27 edge",
    )
    require(
        all(sent <= t <= end + 100_000_000 for t, v, n in transitions), "GPIO edge outside window"
    )
    return row


def test(probe):
    result = {
        "image_sha256": hashlib.sha256((ROOT / "bench.bin").read_bytes()).hexdigest(),
        "kind": "hardware-smoke",
        "pin": "PA1",
        "observer": "BCM27",
        "cases": {},
    }
    require(
        result["image_sha256"]
        == "ad60c46c78e1201ebb9d8ae21d5cd9ff0712f7ba9ad9ae064bf141a69d1310d1",
        "Unexpected local bench.bin",
    )
    line = open_line()
    try:
        with uart() as u:
            try:
                for name, cmds in CASES.items():
                    print(name, flush=True)
                    pulse(probe)
                    u.reset_input_buffer()
                    events(line)
                    require(level(line) == 0, "not LOW after NRST")
                    rows = result["cases"][name] = []
                    state = 0
                    for cmd in cmds:
                        row = exchange(u, line, cmd, state, rows)
                        state = row["final"]
                result["cleanup"] = []
                exchange(u, line, "OFF", state, result["cleanup"])
                result["status"] = "PASS"
            finally:
                if result.get("status") != "PASS":
                    u.write(b"OFF\r\n")
                    u.flush()
    except Exception as exc:
        result.update(status="FAIL", error=str(exc))
        raise
    finally:
        os.close(line)
        Path("last-run.json").write_text(json.dumps(result, indent=2) + "\n")
    print("PASS 5 cases / 14 commands; cleanup OFF, PA1 LOW")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--probe", required=True, type=int, help="USB serial number of the dedicated J-Link"
    )
    args = parser.parse_args()
    if args.probe <= 0:
        parser.error("Expected a positive J-Link serial number")
    test(str(args.probe))
