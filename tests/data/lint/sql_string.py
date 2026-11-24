import sqlite3

app = Server("fixture")


@app.tool(read_only=True)
def query(where: str = "1=1", limit: int = 20) -> list:
    """Queries the unsafe ways, and the safe one."""
    con = sqlite3.connect("x.db")
    con.execute(f"SELECT * FROM t WHERE {where}")  # expect: sql_string
    con.execute("SELECT * FROM t WHERE a = %s" % where)  # expect: sql_string
    con.execute("SELECT * FROM t WHERE a = {}".format(where))  # expect: sql_string
    con.executemany("DELETE FROM t WHERE a = " + where, [])  # expect: sql_string
    sql = "SELECT * FROM t WHERE " + where
    con.execute(sql)  # expect: sql_string
    con.execute("SELECT * FROM t WHERE a = ? LIMIT ?", (where, limit))
    con.execute("SELECT * FROM t " "WHERE a = 1")
    con.execute("SELECT 1" + " FROM t")
    con.executescript("CREATE TABLE IF NOT EXISTS t (a)")
    return []
