"""What the strict-mode tripwire costs when no tool call is running (its fast path).

    python benchmarks/tripwire.py

Runs sys.audit() for a no-op event N times in two fresh interpreters, without and with the
guard's audit hook installed, and prints the cost per event. The target (PLAN-shared 5) is
under 1 microsecond of added cost per event outside a tool call.
"""
import json
import subprocess
import sys

N = 1_000_000
CODE = """
import sys, time
{setup}
audit = sys.audit
start = time.perf_counter()
for _ in range({n}):
    audit("guard.bench", 1)
print((time.perf_counter() - start) / {n} * 1e9)
"""


def run(setup: str) -> float:
    out = subprocess.run([sys.executable, "-c", CODE.format(setup=setup, n=N)], capture_output=True, text=True,
                         check=True)
    return float(out.stdout.strip())


def main() -> dict:
    bare = min(run("") for _ in range(3))
    hooked = min(run("from webcortex.guard import _core; _core.install_tripwire()") for _ in range(3))
    result = {"events": N, "ns_per_event_without_hook": round(bare, 1), "ns_per_event_with_hook": round(hooked, 1),
              "added_ns_per_event": round(hooked - bare, 1), "target_ns": 1000}
    print(json.dumps(result, indent=2))
    return result


if __name__ == "__main__":
    main()
