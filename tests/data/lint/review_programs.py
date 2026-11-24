# Review round 1 (FINDINGS-wc-exec 5, FIX-DECISIONS D6): declared programs, code runners, any-file
# readers and sockets the lints used to pass. Marked lines must be flagged by the named rule(s).
import asyncio
import code
import linecache
import runpy
import socket
import timeit

app = Server("fixture")
sh = app.program("sh")
py = app.program("/usr/bin/python3")
sort = app.program("sort")
git = app.program("git")


def helper():
    return 1


@app.tool
def run_shell(cmd: str) -> str:
    return sh.run("-c", cmd).stdout  # expect: shell, program_args


@app.tool
def run_fixed_shell() -> str:
    return sh.run("-c", "uptime").stdout  # expect: shell


@app.tool
def run_python(source: str) -> str:
    return py.run("-c", "--", source).stdout  # expect: shell


@app.tool
def run_script() -> str:
    return sh.run("scripts/report.sh").stdout


@app.tool
def sort_lines(lines: str, flags: str = "-f") -> str:
    return sort.run(flags, input=lines).stdout  # expect: program_args


@app.tool
def sort_file(name: str, count: int) -> str:
    sort.run("-n", str(count), "--", name)
    sort.run(f"--key={name}")
    git.run("log", "-n", str(count))
    return git.run("show", name).stdout  # expect: program_args


@app.tool
def calc(expression: str) -> str:
    timeit.timeit(lambda: helper(), number=1)
    timeit.timeit("1 + 1", number=1)
    timeit.timeit(helper, number=1)
    return str(timeit.timeit(expression, number=1))  # expect: unsafe_eval


@app.tool
def run_named(name: str) -> dict:
    return runpy.run_path(name)  # expect: unsafe_eval, path_taint


@app.tool
def repl(source: str) -> bool:
    return bool(code.InteractiveInterpreter().runsource(source))  # expect: unsafe_eval


@app.tool(read_only=True)
def peek(name: str) -> str:
    return "".join(linecache.getlines(name)[:50])  # expect: path_taint


@app.tool(read_only=True, open_world=True)
async def ping(host: str) -> str:
    loop = asyncio.get_running_loop()
    await loop.create_connection(asyncio.Protocol, host, 80)  # expect: net_bypass
    await loop.getaddrinfo(host, 443)  # expect: net_bypass
    return "ok"


@app.tool(read_only=True, open_world=True)
def lookup(name: str) -> str:
    return str(socket.getaddrinfo(name, 443)[0][4])  # expect: net_bypass
