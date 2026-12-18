import subprocess
import urllib.request

app = Server("fixture")


@app.tool(read_only=True, open_world=True)
def legacy(path: str) -> bytes:
    """Uses the network directly, with a reason on record."""
    # guard: allow J521 the vendor SDK pins its own CA bundle
    first = urllib.request.urlopen("https://vendor.example/a")
    second = urllib.request.urlopen("https://vendor.example/b")  # guard: allow net_bypass read-only status probe
    third = urllib.request.urlopen("https://vendor.example/c")  # guard: allow J520 the wrong code: not allowed
    subprocess.run("uptime", shell=True)  # guard: allow J520,J521 fixed command, no input
    return first.read() + second.read() + third.read()
