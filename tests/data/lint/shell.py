import os
import subprocess
from subprocess import run as sh

app = Server("fixture")


@app.tool(read_only=True)
def grep_logs(pattern: str) -> str:
    """Search the logs."""
    bad = subprocess.run(f"grep -r {pattern} logs", shell=True, capture_output=True)  # expect: shell
    os.system("ls " + pattern)  # expect: shell
    os.popen("ls")  # expect: shell
    subprocess.getoutput("date")  # expect: shell
    sh("echo", shell=1)  # expect: shell
    ok = subprocess.run(["grep", "-r", "--", pattern, "logs"], capture_output=True)
    also_ok = subprocess.run(["ls"], shell=False)
    return bad.stdout + ok.stdout + str(also_ok)
