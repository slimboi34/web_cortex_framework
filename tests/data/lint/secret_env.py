import os
from os import getenv

app = Server("fixture")
token = app.secret("ACME_API_TOKEN")
EXAMPLE = "sk-live-0123456789abcdefABCDEF"  # expect: secret_env
DEBUG = os.environ.get("ACME_DEBUG")
HOME = os.environ["HOME"]


@app.tool(read_only=True)
def call() -> dict:
    """Reads secrets the unsafe ways."""
    a = os.environ["ACME_API_TOKEN"]  # expect: secret_env
    b = os.getenv("STRIPE_SECRET")  # expect: secret_env
    c = getenv("DB_PASSWORD")  # expect: secret_env
    d = os.environ.get("AWS_CREDENTIALS")  # expect: secret_env
    e = "AKIAABCDEFGHIJKLMNOP"  # expect: secret_env
    f = token.reveal()
    g = os.environ.get("ACME_REGION", "eu")
    return {"n": len(a + b + c + d + e + f + g)}
