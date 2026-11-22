"""Does Python load slow a native route? (part of the bridge benchmark protocol)

    python native_under_load.py [port] [--rounds 3] [-n 20000] [--out native_under_load.json]

Against ``benchapp.py`` already serving on ``127.0.0.1:<port>`` (default
``$BENCH_PORT`` or 12100), each round measures ``/native`` with
``ab -k -n <n> -c 32`` twice: alone, then while a second ``ab -k -c 32``
keeps ``/py/big`` (a handler returning 100 dicts, the most Python work per
request of the ten routes) busy for the whole measurement. Prints and writes
requests/s and the 99th-percentile latency for both, and their ratio.

In 2.9.1 the native route fell from about 150k to 8.5k requests/s under that
load, because tokio worker threads waited for the GIL while attaching to hand
requests to Python. The 2.10.0 bridge never attaches on a tokio thread, so
the acceptance bar is "under load within 20% of alone".
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time

AB = "/usr/sbin/ab"


def ab(url: str, n: int, conc: int) -> dict:
    o = subprocess.run([AB, "-k", "-q", "-n", str(n), "-c", str(conc), url],
                       capture_output=True, text=True).stdout
    rps = float(re.search(r"Requests per second:\s+([\d.]+)", o).group(1))
    failed = int(re.search(r"Failed requests:\s+(\d+)", o).group(1))
    p99 = re.search(r"^\s*99%\s+(\d+)", o, re.M)
    assert failed == 0 and "Non-2xx" not in o, o
    return {"rps": rps, "p99_ms": int(p99.group(1)) if p99 else None}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("port", nargs="?", type=int, default=int(os.environ.get("BENCH_PORT", "12100")))
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("-n", type=int, default=20000)
    ap.add_argument("--out", default="native_under_load.json")
    args = ap.parse_args()
    base = f"http://127.0.0.1:{args.port}"
    alone, loaded = [], []
    for r in range(args.rounds):
        alone.append(ab(base + "/native", args.n, 32))
        # A load that outlasts the measurement: ab -t stops on time, not count.
        load = subprocess.Popen([AB, "-k", "-q", "-t", "120", "-n", "50000000", "-c", "32", base + "/py/big"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.0)  # let the load reach steady state
            loaded.append(ab(base + "/native", args.n, 32))
        finally:
            load.terminate()
            load.wait(10)
        time.sleep(0.5)
        print(f"round {r}: alone {alone[-1]['rps']:.0f} rps (p99 {alone[-1]['p99_ms']} ms), "
              f"with /py/big load {loaded[-1]['rps']:.0f} rps (p99 {loaded[-1]['p99_ms']} ms)", flush=True)
    a = statistics.median(x["rps"] for x in alone)
    b = statistics.median(x["rps"] for x in loaded)
    summary = {"alone_median_rps": a, "loaded_median_rps": b, "loaded_over_alone": b / a,
               "alone": alone, "loaded": loaded, "n": args.n, "rounds": args.rounds}
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1)
    print(f"native alone {a:.0f} rps, under /py/big load {b:.0f} rps: {100 * b / a:.0f}% of alone")
    return 0


if __name__ == "__main__":
    sys.exit(main())
