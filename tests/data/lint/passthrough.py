app = Server("fixture")
acme = app.upstream("acme", "https://api.acme.com")


@app.tool(read_only=True, open_world=True)
def forward(request) -> dict:
    """Forwards the caller's token upstream."""
    token = request.headers["Authorization"]  # expect: passthrough
    other = request.headers.get("authorization")  # expect: passthrough
    raw = request.environ["HTTP_AUTHORIZATION"]  # expect: passthrough
    agent = request.headers.get("User-Agent")
    return acme.get("/me", headers={"X-T": token + other + raw + agent}).json()


def middleware(request):
    return request.headers.get("Authorization")
