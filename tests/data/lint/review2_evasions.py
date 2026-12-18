# Review round 2 (ROUND2 G8): ways around the lints that still passed with no finding.
# Each marked line must be flagged by the named rule(s); unmarked look-alikes must not be.
import functools
import io
import operator
import os
import sqlite3
import subprocess
import sys
import builtins
from subprocess import *

from guard import sqlite_readonly

app = Server("fixture")
QUERY = "SELECT * FROM t WHERE n = '%s'"


def read_file(path):
    return open(path).read()


def run_sql(con, sql):
    return con.execute(sql).fetchall()


def harmless(value):
    return value.upper()


@app.tool
def shells(cmd: str) -> str:
    functools.partial(subprocess.run, shell=True)(cmd)  # expect: shell
    functools.partial(os.system)(cmd)  # expect: shell
    functools.partial(subprocess.run, check=True)([cmd])
    Popen(cmd, shell=True)  # expect: shell
    run([cmd], check=True)
    vars(os)["system"](cmd)  # expect: shell
    os.__dict__["popen"](cmd)  # expect: shell
    operator.methodcaller("system", cmd)(os)  # expect: shell
    operator.methodcaller("upper")(cmd)
    getattr(builtins, "ev" + "al")(cmd)  # expect: unsafe_eval
    getattr(os, cmd)()  # expect: unsafe_eval
    vars(subprocess)[cmd](cmd)  # expect: unsafe_eval
    getattr(cmd, "strip")()
    return "ok"


@app.tool
def files(name: str) -> str:
    io.FileIO(name).read()  # expect: path_taint
    os.fdopen(name)  # expect: path_taint
    read_file(name)  # expect: path_taint
    harmless(name)
    read_file("/srv/fixed.txt")
    return "ok"


@app.tool
def queries(name: str, sql: str, db) -> list:
    q = "SELECT * FROM t WHERE n = '%s'"
    db.execute(q % name)  # expect: sql_string
    db.execute(QUERY % name)  # expect: sql_string
    db.execute("SELECT {}".format(name))  # expect: sql_string
    db.execute("SELECT * FROM t WHERE n = ?", (name,))
    con = sqlite3.connect("app.db")
    con.execute(sql)  # expect: sql_string
    con.executescript(sql)  # expect: sql_string
    run_sql(con, sql)  # expect: sql_string
    ro = sqlite_readonly(data, "app.db")
    ro.execute(sql)
    with sqlite_readonly(data, "app.db") as view:
        view.execute(sql)
    return []
