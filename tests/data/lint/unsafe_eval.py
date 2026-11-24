import importlib
import marshal
import pickle

import yaml

app = Server("fixture")


@app.tool(read_only=True)
def load(blob: str, name: str) -> dict:
    """Evaluates data the unsafe ways."""
    eval(blob)  # expect: unsafe_eval
    exec(blob)  # expect: unsafe_eval
    pickle.loads(blob.encode())  # expect: unsafe_eval
    marshal.loads(blob.encode())  # expect: unsafe_eval
    yaml.load(blob)  # expect: unsafe_eval
    yaml.load(blob, Loader=yaml.FullLoader)  # expect: unsafe_eval
    __import__(name)  # expect: unsafe_eval
    importlib.import_module(name)  # expect: unsafe_eval
    yaml.load(blob, Loader=yaml.SafeLoader)
    yaml.safe_load(blob)
    importlib.import_module("json")
    return {}
