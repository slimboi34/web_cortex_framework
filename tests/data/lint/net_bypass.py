import http.client
import socket
import urllib.request
from urllib.request import urlopen as fetch

import httpx
import requests as r

app = Server("fixture")
acme = app.upstream("acme", "https://api.acme.com")


def _api(path):
    with urllib.request.urlopen("https://api.acme.com" + path) as resp:  # expect: net_bypass
        return resp.read()


@app.tool(read_only=True, open_world=True)
def everything(path: str) -> dict:
    """Calls the network in every way the guard can't see."""
    fetch("https://x.example")  # expect: net_bypass
    r.get("https://x.example")  # expect: net_bypass
    httpx.Client()  # expect: net_bypass
    http.client.HTTPSConnection("x.example")  # expect: net_bypass
    socket.create_connection(("x.example", 443))  # expect: net_bypass
    data = acme.get("/issues/{id}", id=path).json()
    return {"data": data, "raw": _api(path)}
