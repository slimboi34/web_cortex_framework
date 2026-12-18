"""The app every bridge benchmark runs against: one native route and nine
Python routes covering the shapes the bridge handles (a small dict, a handler
taking ``Request``, async, six typed path/query params, a JSON body bound to
four params, ``req.json()``, a dataclass return and the same data as a dict,
and a list of 100 dicts).

    BENCH_PORT=12301 python benchapp.py > /dev/null 2>&1 &

See ``runab.py`` for the protocol.
"""
import dataclasses, datetime, enum, os, sys
from webcortex import WebCortex, Request

app = WebCortex("bench", port=int(os.environ.get("BENCH_PORT", "12100")), request_timeout=30)

app.static("GET", "/native", {"ok": True, "n": 1})

@app.get("/py/dict")
def py_dict():
    return {"ok": True, "n": 1}

@app.get("/py/req")
def py_req(req: Request):
    return {"ok": True, "n": 1}

@app.get("/py/async")
async def py_async():
    return {"ok": True, "n": 1}

class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"

@app.get("/py/typed/{id}")
def py_typed(id: int, limit: int = 10, active: bool = False, day: datetime.date | None = None,
             ratio: float = 1.0, colour: Colour = Colour.RED):
    return {"ok": True, "n": 1}

@app.post("/py/body")
def py_body(name: str, qty: int, price: float, tags: list[str]):
    return {"ok": True, "n": 1}

@app.post("/py/reqjson")
def py_reqjson(req: Request):
    req.json()
    return {"ok": True, "n": 1}

@dataclasses.dataclass
class Book:
    id: int
    title: str
    price: float
    published: datetime.date
    tags: list[str]
    colour: Colour

BOOK = Book(7, "Dune", 9.99, datetime.date(1965, 8, 1), ["sf", "classic"], Colour.BLUE)
BOOK_DICT = {"id": 7, "title": "Dune", "price": 9.99, "published": "1965-08-01", "tags": ["sf", "classic"], "colour": "blue"}

@app.get("/py/dc")
def py_dc() -> Book:
    return BOOK

@app.get("/py/dcdict")
def py_dcdict():
    return BOOK_DICT

BIG = [dict(BOOK_DICT, id=i) for i in range(100)]
@app.get("/py/big")
def py_big():
    return BIG

if __name__ == "__main__":
    app.run()
