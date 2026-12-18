import os
import shutil
from pathlib import Path

app = Server("fixture")
ROOT = Path("/srv/data")
data = app.files("data", "~/data")


@app.tool(read_only=True)
def read_file(name: str, count: int = 1) -> str:
    """Reads a file the unsafe ways."""
    text = (ROOT / name).read_text()  # expect: path_taint
    full = os.path.join("/srv", name)  # expect: path_taint
    handle = open(full)  # expect: path_taint
    other = f"/tmp/{name}.bak"
    shutil.copy(other, "/tmp/x")  # expect: path_taint
    Path(name).exists()  # expect: path_taint
    half = count / 2
    safe = data.read_text(name)
    fixed = open("/etc/hostname").read()
    return text + handle.read() + safe + fixed + str(half)


def not_a_tool(name):
    return open(name).read()
