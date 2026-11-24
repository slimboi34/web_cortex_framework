import logging
import os
import sys

app = Server("fixture")
log = logging.getLogger(__name__)


@app.tool(read_only=True)
def noisy() -> dict:
    """Writes to stdout the ways that corrupt stdio."""
    print("debug")  # expect: stdout
    print("debug", file=sys.stdout)  # expect: stdout
    sys.stdout.write("x\n")  # expect: stdout
    sys.stdout.buffer.write(b"x\n")  # expect: stdout
    os.write(1, b"raw\n")  # expect: stdout
    print("fine", file=sys.stderr)
    sys.stderr.write("fine\n")
    os.write(2, b"fine\n")
    log.info("fine")
    return {}
