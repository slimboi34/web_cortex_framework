import urllib.request

app = Server("fixture")
acme = app.upstream("acme", "https://api.acme.com")


def _fetch(path):
    return urllib.request.urlopen(path).read()


def _indirect(path):
    return _fetch(path)


@app.tool(read_only=True)
def closed_but_networked(issue_id: int) -> dict:  # expect: open_world
    """Uses an upstream without open_world."""
    return acme.get("/issues/{id}", id=issue_id).json()


@app.tool(read_only=True)
def indirect(path: str) -> bytes:  # expect: open_world
    """Uses the network through two helpers."""
    return _indirect(path)


@app.tool(read_only=True, open_world=True)
def says_open_but_local() -> int:  # expect: open_world
    """Declares open_world, makes no network call."""
    return 3


@app.tool(read_only=True, open_world=True)
def right(issue_id: int) -> dict:
    """open_world and an upstream."""
    return acme.get("/issues/{id}", id=issue_id).json()


@app.tool(read_only=True)
def local() -> int:
    """Neither."""
    return 4
