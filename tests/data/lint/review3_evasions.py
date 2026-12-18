# Review round 3 (ROUND3 H4): SQL by keyword and through an alias, helpers more than one level deep.
# Each marked line must be flagged by the named rule(s); unmarked look-alikes must not be.
import sqlite3

from jongo.guard import sqlite_readonly

app = object()
data = object()
read_file = lambda p: open(p).read()  # noqa: E731


def inner(p):
    return open(p).read()


def outer(p):
    return inner(p)


def outermost(p):
    return outer(p)


def safe_helper(p):
    return len(p)


@app.tool
def by_keyword(name: str, db) -> list:
    db.execute(sql=name)  # expect: sql_string
    db.executemany(sql=name, seq_of_parameters=[])  # expect: sql_string
    db.cursor().executescript(sql_script=name)  # expect: sql_string
    db.execute(operation=name)  # expect: sql_string
    db.execute(sql="SELECT 1 WHERE ? = 1", parameters=(name,))
    return []


@app.tool
def by_alias(name: str, db) -> list:
    run_sql = db.execute
    run_sql(name)  # expect: sql_string
    run_sql(sql=name)  # expect: sql_string
    run_sql("SELECT * FROM t WHERE n = ?", (name,))
    many = db.cursor().executemany
    many(name, [])  # expect: sql_string
    return []


@app.tool
def read_only_alias(name: str) -> list:
    con = sqlite_readonly(data, "app.db")
    query = con.execute
    return query(name).fetchall()


@app.tool
def built(name: str, db) -> list:
    go = db.execute
    go("SELECT * FROM t WHERE n = '%s'" % name)  # expect: sql_string
    db.execute(sql=f"SELECT * FROM t WHERE n = '{name}'")  # expect: sql_string
    return []


@app.tool
def helpers(path: str) -> str:
    outer(path)  # expect: path_taint
    outermost(path)  # expect: path_taint
    read_file(path)  # expect: path_taint
    safe_helper(path)
    return "ok"
