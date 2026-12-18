"""Throughput of the Python bridge against a native route, with ApacheBench.

    python runab.py <port> <concurrency> <requests> <rounds> <out-prefix>

Runs ``ab -k -q -n <requests> -c <concurrency>`` against each of the ten routes
of ``benchapp.py`` (already serving on ``127.0.0.1:<port>``), round-robin, for
``<rounds>`` rounds, so a drift in machine load spreads over every route
instead of landing on one. Writes ``<out-prefix>.json`` (median, min and max
requests/s per route, plus every run) and ``<out-prefix>.raw.txt`` (ab's own
output), and prints a table with each route's ratio to the native route.
Every run must have zero failed and zero non-2xx responses.

The protocol behind every number quoted in DESIGN.md and the CHANGELOG:

* a release build (``maturin develop --release``, fat LTO), never a debug one;
* ``ab -k -n 20000 -c 32`` and ``ab -k -n 20000 -c 1``;
* the ten routes below; five interleaved rounds; medians with min and max;
* the old and the new build measured in the same session, one after the
  other, on the same machine;
* both a GIL build (CPython 3.13) and the free-threaded build (3.14t);
* the server's log sent to ``/dev/null`` at the default ``info`` level, e.g.
  ``BENCH_PORT=12301 python benchapp.py > /dev/null 2>&1 &``;
* plus ``native_under_load.py`` (a native route while ``/py/big`` is loaded).

``ab`` is single-threaded, so the native figure at c=32 is bound by the
client: the true native/Python ratio is at least the one printed.
"""
import json
import os
import re
import statistics
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BODY = os.path.join(HERE, "body.json")

ROUTES = [
    ("native", "/native", None),
    ("py_dict", "/py/dict", None),
    ("py_req", "/py/req", None),
    ("py_async", "/py/async", None),
    ("py_typed", "/py/typed/42?limit=5&active=true&day=2026-01-02&ratio=0.5&colour=blue", None),
    ("py_body", "/py/body", BODY),
    ("py_reqjson", "/py/reqjson", BODY),
    ("py_dc", "/py/dc", None),
    ("py_dcdict", "/py/dcdict", None),
    ("py_big", "/py/big", None),
]


def main(argv: list[str]) -> int:
    port, conc, n, rounds, out = int(argv[1]), int(argv[2]), int(argv[3]), int(argv[4]), argv[5]
    base = f"http://127.0.0.1:{port}"
    res: dict[str, list[float]] = {name: [] for name, *_ in ROUTES}
    with open(out + ".raw.txt", "w", encoding="utf-8") as raw:
        for r in range(rounds):
            for name, path, body in ROUTES:
                cmd = ["/usr/sbin/ab", "-k", "-q", "-n", str(n), "-c", str(conc)]
                if body:
                    cmd += ["-p", body, "-T", "application/json"]
                cmd.append(base + path)
                o = subprocess.run(cmd, capture_output=True, text=True).stdout
                raw.write(f"### round {r} {name}\n{o}\n")
                rps = float(re.search(r"Requests per second:\s+([\d.]+)", o).group(1))
                failed = int(re.search(r"Failed requests:\s+(\d+)", o).group(1))
                non2 = re.search(r"Non-2xx responses:\s+(\d+)", o)
                assert failed == 0 and not non2, (name, o)
                res[name].append(rps)
    summary = {
        k: {"median_rps": statistics.median(v), "min": min(v), "max": max(v),
            "us_per_req_serialised": 1e6 / statistics.median(v), "runs": v}
        for k, v in res.items()
    }
    with open(out + ".json", "w", encoding="utf-8") as fh:
        json.dump({"conc": conc, "n": n, "rounds": rounds, "results": summary}, fh, indent=1)
    nat = summary["native"]["median_rps"]
    print(f"c={conc} n={n} rounds={rounds}")
    for k, v in summary.items():
        print(f"{k:11s} median {v['median_rps']:9.0f} rps  [{v['min']:.0f}-{v['max']:.0f}]  "
              f"native/this = {nat / v['median_rps']:.2f}x  {1e6 * conc / v['median_rps']:.0f} us latency  "
              f"{1e6 / v['median_rps']:.1f} us/req")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
