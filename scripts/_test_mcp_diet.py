# -*- coding: utf-8 -*-
"""Regression tests for mcp_diet_measure.py, mcp_diet_verify.py and mcp_diet_unused.py.

    python _test_mcp_diet.py          # exit 0 = all green, 1 = something regressed

No pytest, no network, no fixtures directory: every case builds its own config in a temp
file and its own fake process list, so this runs anywhere Python does. A real listening
socket is opened on an ephemeral port for the "daemon alive" cases -- binding 127.0.0.1
is the only OS interaction, and it is the one thing worth testing for real.

The cases are written to FAIL on a broken checker, not merely to pass on a working one:
a stdio server, a dead port and a zombie (listening but not answering HTTP) must each be
reported, and a config with none of those must come back clean.
"""
import contextlib
import datetime
import io
import json
import os
import socket
import sys
import tempfile
import tracemalloc
import threading
import http.server

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcp_diet_measure as measure          # noqa: E402
import mcp_diet_verify as verify            # noqa: E402
import mcp_diet_unused as unused            # noqa: E402

FAILURES = []


def check(label, condition, detail=""):
    if condition:
        print("  ok   %s" % label)
    else:
        print("  FAIL %s %s" % (label, detail))
        FAILURES.append(label)


def write_config(servers):
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"mcpServers": servers}, fh)
    return path


class _Quiet(http.server.BaseHTTPRequestHandler):
    def do_GET(self):                                   # noqa: N802
        self.send_response(404)
        self.end_headers()

    def log_message(self, *_args):                      # keep the test output clean
        pass


def serving_port():
    """A real HTTP server on an ephemeral port -> (port, shutdown callable)."""
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Quiet)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1], srv.shutdown


def silent_port():
    """A socket that LISTENS but never answers -> the zombie-daemon case."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    return sock.getsockname()[1], sock.close


def dead_port():
    """A port number nothing is listening on."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


# --------------------------------------------------------------------- verify
def test_verify():
    print("mcp_diet_verify")
    port, stop = serving_port()
    try:
        cfg = write_config({"good": {"type": "http", "url": "http://127.0.0.1:%d/mcp" % port}})
        servers, _ = verify.load_servers(cfg)
        problems, notes = verify.check(servers)
        check("live daemon passes", problems == [], problems)
        check("live daemon has no notes either", notes == [], notes)
        os.unlink(cfg)

        # stdio: informational by default, a failure when the caller says it must be off
        cfg = write_config({"fat": {"command": "npx", "args": ["-y", "some-mcp"]}})
        servers, _ = verify.load_servers(cfg)
        problems, notes = verify.check(servers)
        check("stdio is a note by default", problems == [] and len(notes) == 1, (problems, notes))
        problems, _ = verify.check(servers, ["fat"])
        check("stdio FAILS when required", len(problems) == 1 and "still stdio" in problems[0],
              problems)
        problems, _ = verify.check(servers, ["typo-name"])
        check("a required server missing from config FAILS",
              any("not in the config" in p for p in problems), problems)
        os.unlink(cfg)

        # dead daemon behind a live-looking config
        cfg = write_config({"ghost": {"type": "sse",
                                      "url": "http://127.0.0.1:%d/sse" % dead_port()}})
        servers, _ = verify.load_servers(cfg)
        problems, _ = verify.check(servers)
        check("dead daemon FAILS", len(problems) == 1 and "DEAD" in problems[0], problems)
        os.unlink(cfg)

        # zombie: the exact case a TCP-only checker declares healthy
        zport, zstop = silent_port()
        cfg = write_config({"zombie": {"type": "http",
                                       "url": "http://127.0.0.1:%d/mcp" % zport}})
        servers, _ = verify.load_servers(cfg)
        problems, _ = verify.check(servers)
        check("listening-but-mute daemon FAILS",
              len(problems) == 1 and "zombie" in problems[0], problems)
        zstop()
        os.unlink(cfg)

        # a remote server is not this machine's problem
        cfg = write_config({"cloud": {"type": "http", "url": "https://mcp.example.com/mcp"}})
        servers, _ = verify.load_servers(cfg)
        problems, notes = verify.check(servers)
        check("remote server is a note, not a failure",
              problems == [] and len(notes) == 1, (problems, notes))
        os.unlink(cfg)

        # malformed input must be reported, never crash
        cfg = write_config({"broken": {"type": "http", "url": "not-a-url"}})
        servers, _ = verify.load_servers(cfg)
        problems, _ = verify.check(servers)
        check("unusable url FAILS", len(problems) == 1, problems)
        os.unlink(cfg)

        cfg = write_config({"weird": "just-a-string"})
        servers, _ = verify.load_servers(cfg)
        problems, _ = verify.check(servers)
        check("malformed entry FAILS", len(problems) == 1, problems)
        os.unlink(cfg)

        try:
            verify.load_servers(os.path.join(tempfile.gettempdir(), "definitely-absent.json"))
            check("missing config raises", False, "no exception")
        except ValueError:
            check("missing config raises", True)
    finally:
        stop()


# -------------------------------------------------------------------- measure
FAKE = [
    # (pid, name, rss, cmdline)
    (1, "python.exe", 300 * 1024 ** 2, r"C:\mcp\telegram-mcp\.venv\python.exe C:\mcp\telegram-mcp\main.py"),
    (2, "python.exe", 300 * 1024 ** 2, r"C:\mcp\telegram-mcp\.venv\python.exe C:\mcp\telegram-mcp\main.py"),
    (3, "python.exe", 400 * 1024 ** 2, r"C:\mcp\telegram-mcp\.venv\python.exe C:\mcp\telegram-mcp\main.py"),
    (4, "node.exe", 200 * 1024 ** 2, r"node C:\npm\node_modules\n8n-mcp\dist\mcp\index.js"),
    (5, "cmd.exe", 8 * 1024 ** 2, r"cmd /c mcp_n8n_http.cmd"),
    (6, "claude.exe", 500 * 1024 ** 2, "claude.exe --allowedTools mcp__telegram__get_me --strict-mcp-config"),
    (7, "node.exe", 90 * 1024 ** 2, "node /opt/whatever/server.js --port 3000"),
    (8, "python.exe", 130 * 1024 ** 2, ""),          # unreadable command line
]


def test_measure():
    print("mcp_diet_measure")
    servers, wrappers, blind = measure.collect(FAKE, markers={}, owners={})
    check("three copies of one server are grouped",
          servers.get("telegram-mcp") and len(servers["telegram-mcp"]) == 3,
          sorted(servers))
    check("the client is NOT counted as a server",
          not any("claude" in k for k in servers), sorted(servers))
    check("no tool-name token leaks in as a server key",
          not any("__" in k for k in servers), sorted(servers))
    check("launcher wrapper is counted separately", len(wrappers) == 1, wrappers)
    check("non-mcp process ignored", all("whatever" not in k for k in servers), sorted(servers))
    check("unreadable command line is counted, not silently dropped", blind == 1, blind)

    rows = {r["server"]: r for r in measure.rows_for(servers)}
    tg = rows["telegram-mcp"]
    check("sum is the sum", tg["sum_mb"] == 1000.0, tg)
    check("redundant excludes the one copy you keep", tg["redundant_mb"] == 600.0, tg)

    # the port map must win over any command-line guess -- that is the whole point of it
    servers, _, blind = measure.collect(FAKE, markers={}, owners={8: "telegram"})
    check("a port-owned process is labelled by the config name",
          servers.get("telegram") and servers["telegram"][0][0] == 8, sorted(servers))
    check("a port-identified process is not also counted as blind", blind == 0, blind)

    # Electron/Chromium children carry the host app's whole flag list, and that list can
    # contain a word like "mcp" (found 2026-10-23 on a box with a desktop agent app open:
    # 40 GPU and renderer processes were reported as "40 copies" of one MCP server).
    chromium = [(20 + i, "App.exe", 10 ** 8,
                 "App.exe --type=%s --enable-features=McpWebSupport --mcp-bridge" % t)
                for i, t in enumerate(("gpu-process", "renderer", "utility", "crashpad-handler"))]
    servers, wrappers, _ = measure.collect(chromium, markers={}, owners={})
    check("Chromium child processes are not counted as MCP servers",
          not servers and not wrappers, {k: len(v) for k, v in servers.items()})

    # config markers name a server the heuristic would have called something else
    servers, _, _ = measure.collect(FAKE, markers={"index.js": "n8n"}, owners={})
    check("config marker overrides the guessed key", "n8n" in servers, sorted(servers))

    # An interpreter name must never become a marker: with "node" as a marker for server X,
    # every unrelated node process on the machine is counted as another copy of X and the
    # tool invents duplicates. Found by an external review panel, 2026-08-10.
    cfg = write_config({"weather": {"command": "node", "args": ["/opt/weather/server.js"]}})
    markers = measure.config_markers([cfg])
    check("interpreter name is not a marker", "node" not in markers, markers)
    check("generic script name is not a marker", "server.js" not in markers, markers)
    check("the install directory is the marker instead",
          markers.get("weather") == "weather", markers)
    unrelated = [(1, "node.exe", 10 ** 8, "node /opt/other-app/index.js"),
                 (2, "node.exe", 10 ** 8, "node /opt/weather/server.js")]
    servers, _, _ = measure.collect(unrelated, markers=markers, owners={})
    check("an unrelated node app is NOT counted as a copy",
          len(servers.get("weather", [])) == 1, {k: len(v) for k, v in servers.items()})
    os.unlink(cfg)

    for bare in ("node", "python3", "npx", "index.js", "main.py", "run", "sh"):
        check("marker rejected: %s" % bare, measure.specific_marker(bare) is None,
              measure.specific_marker(bare))
    check("a real package IS a marker",
          measure.specific_marker("mongodb-mcp-server") == "mongodb-mcp-server")
    check("a flag is never a marker", measure.specific_marker("--transport") is None)

    cfg = write_config({"tg": {"type": "sse", "url": "http://127.0.0.1:8765/sse"},
                        "cloud": {"type": "http", "url": "https://mcp.example.com/mcp"},
                        "fat": {"command": "npx", "args": ["-y", "mongodb-mcp-server"]}})
    ports = measure.config_ports([cfg])
    check("local daemon port is picked up", ports == {8765: "tg"}, ports)
    markers = measure.config_markers([cfg])
    check("stdio args become markers", markers.get("mongodb-mcp-server") == "fat", markers)
    check("http entries contribute no process markers",
          "tg" not in markers.values(), markers)
    os.unlink(cfg)

    servers, wrappers, blind = measure.collect([], markers={}, owners={})
    check("empty process list is handled", (servers, wrappers, blind) == ({}, [], 0))

    import subprocess
    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_diet_measure.py")
    help_res = subprocess.run([sys.executable, script_path, "--help"],
                              capture_output=True, text=True, timeout=15)
    check("--help exits 0 and prints usage for --json and --all",
          help_res.returncode == 0 and "--json" in help_res.stdout and "--all" in help_res.stdout
          and "No MCP server processes found" not in help_res.stdout,
          (help_res.returncode, help_res.stdout))
    bad_res = subprocess.run([sys.executable, script_path, "--jsn"],
                             capture_output=True, text=True, timeout=15)
    check("unknown flag exits 2 with unrecognized arguments error",
          bad_res.returncode == 2 and "unrecognized arguments" in bad_res.stderr,
          (bad_res.returncode, bad_res.stderr))


# ------------------------------------------------------------------- unused
NOW = datetime.datetime(2026, 6, 30, 12, 0, tzinfo=datetime.timezone.utc)


def event(tool, days_ago, kind="assistant"):
    when = NOW - datetime.timedelta(days=days_ago)
    return {"type": kind, "timestamp": when.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "message": {"role": kind, "content": [
                {"type": "text", "text": "synthetic"},
                {"type": "tool_use", "id": "t1", "name": tool, "input": {}}]}}


def write_transcripts(*files):
    """Each file is a list of event dicts (or raw strings) -> glob for the temp folder."""
    folder = tempfile.mkdtemp()
    for i, lines in enumerate(files):
        with open(os.path.join(folder, "s%d.jsonl" % i), "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write((line if isinstance(line, str) else json.dumps(line)) + "\n")
    return os.path.join(folder, "*.jsonl")


def run_unused(servers, transcripts, days=30):
    """-> (exit code, stdout text) of mcp_diet_unused.main on a throwaway config."""
    cfg = write_config(servers)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = unused.main(["--config", cfg, "--transcripts", transcripts,
                                "--days", str(days)], now=NOW)
    finally:
        os.unlink(cfg)
    return code, buf.getvalue()


def row(out, name):
    return [ln for ln in out.splitlines() if ln.startswith(name + " ")]


def test_unused():
    print("mcp_diet_unused")
    two = {"alpha": {"command": "x"}, "beta": {"command": "y"}}

    code, out = run_unused(two, write_transcripts([event("mcp__alpha__ping", 1)]))
    check("a server called once is used", code == 0 and "used" in row(out, "alpha")[0]
          and "UNUSED" not in row(out, "alpha")[0], out)
    check("a configured server with zero calls is reported unused",
          "UNUSED" in row(out, "beta")[0], out)
    check("the unused server gets its config line, the used one does not",
          'remove "mcpServers.beta"' in out and 'remove "mcpServers.alpha"' not in out, out)
    check("the report says how much it scanned", "1 transcript file(s), 1 event(s)" in out,
          out)

    code, out = run_unused(two, write_transcripts([event("mcp__alpha__ping", 45)]))
    check("a call outside the window counts as unused",
          code == 0 and "UNUSED" in row(out, "alpha")[0], out)
    check("the last-called date still shows the old call", "2026-05-16" in out, out)

    code, out = run_unused(two, write_transcripts([event("mcp__alpha__ping", 45)]), days=60)
    check("a wider window brings the old call back", "UNUSED" not in row(out, "alpha")[0],
          out)

    odd = {"my-server": {"command": "x"}, "my.server": {"command": "y"},
           "a b": {"command": "z"}}
    code, out = run_unused(odd, write_transcripts([event("mcp__my-server__t", 1),
                                                   event("mcp__my_server__t", 2),
                                                   event("mcp__a_b__t", 3)]))
    check("a hyphenated name is matched", "UNUSED" not in row(out, "my-server")[0], out)
    check("a dotted name is matched through the _ normalisation",
          "UNUSED" not in row(out, "my.server")[0], out)
    check("a name with a space is matched", "UNUSED" not in row(out, "a b")[0], out)

    code, out = run_unused({"a": {}, "a__b": {}},
                           write_transcripts([event("mcp__a__b__tool", 1)]))
    check("an ambiguous boundary counts every candidate as used, never recommends removing one",
          "UNUSED" not in row(out, "a")[0] and "UNUSED" not in row(out, "a__b")[0], out)
    check("the report says how many calls were ambiguous",
          "1 MCP call(s) could belong to more than one configured server" in out, out)

    code, out = run_unused({"a": {}, "a__b": {}, "c": {}},
                           write_transcripts([event("mcp__a__tool", 1)]))
    check("a call that fits one server only is not called ambiguous",
          "UNUSED" in row(out, "a__b")[0] and "could belong" not in out, out)

    code, out = run_unused(two, write_transcripts(
        [event("mcp__alphabet__ping", 1), event("Bash", 1)]))
    check("a longer name sharing the prefix is not a call",
          "UNUSED" in row(out, "alpha")[0], out)

    home = tempfile.mkdtemp()
    proj = os.path.join(home, ".claude", "projects", "p1")
    os.makedirs(os.path.join(proj, "sess1", "subagents"))
    for rel, tool in (("main.jsonl", "mcp__alpha__ping"),
                      (os.path.join("sess1", "subagents", "agent-9.jsonl"), "mcp__beta__run")):
        with open(os.path.join(proj, rel), "w", encoding="utf-8") as fh:
            fh.write(json.dumps(event(tool, 1)) + "\n")
    cfg = write_config(two)
    saved = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE")}
    os.environ["HOME"] = os.environ["USERPROFILE"] = home
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = unused.main(["--config", cfg], now=NOW)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        os.unlink(cfg)
    out = buf.getvalue()
    check("the default scan reads main and subagent transcripts",
          code == 0 and "2 transcript file(s)" in out and "UNUSED" not in out, out)

    code, out = run_unused(two, os.path.join(tempfile.mkdtemp(), "*.jsonl"))
    check("a missing transcript folder fails loudly", code == 1 and "no transcript" in out,
          (code, out))
    check("...and does not print a verdict table", "UNUSED" not in out, out)

    code, out = run_unused(two, write_transcripts([]))
    check("an empty transcript fails loudly", code == 1 and "UNUSED" not in out,
          (code, out))

    code, out = run_unused(two, write_transcripts(["not json", "[1, 2]"]))
    check("a transcript with nothing parseable fails loudly",
          code == 1 and "UNUSED" not in out, (code, out))

    code, out = run_unused(two, write_transcripts(["not json"],
                                                  [event("mcp__alpha__ping", 1)]))
    check("one bad file does not hide the good one",
          code == 0 and "UNUSED" not in row(out, "alpha")[0]
          and "1 line(s)" in out, (code, out))

    folder = os.path.dirname(write_transcripts([event("mcp__beta__run", 1)]))
    with open(os.path.join(folder, "s1.jsonl"), "wb") as fh:
        fh.write(json.dumps(event("mcp__alpha__ping", 1)).encode("utf-8") + b"\n\xff\xfe\n")
    code, out = run_unused(two, os.path.join(folder, "*.jsonl"))
    check("a transcript cut short by bad bytes makes zero-call servers unknown, not unused",
          "UNUSED" not in out and "UNKNOWN" in row(out, "alpha")[0] + row(out, "beta")[0],
          out)
    check("...no removal is recommended and the exit is 1",
          code == 1 and "remove" not in out and "INCOMPLETE" in out and "could not read" in out,
          (code, out))
    check("...a server that did have a counted call stays used",
          "used" in row(out, "beta")[0] and "UNKNOWN" not in row(out, "beta")[0], out)

    # A half-written last line that holds a call must not turn into "UNUSED".
    cut = json.dumps(event("mcp__alpha__ping", 1))[:-5]
    code, out = run_unused(two, write_transcripts([cut, event("mcp__beta__run", 1)]))
    check("a truncated line that held a call makes zero-call servers unknown",
          "UNUSED" not in out and "UNKNOWN" in row(out, "alpha")[0], out)
    check("...no removal is recommended and the exit is 1",
          code == 1 and "remove" not in out and "INCOMPLETE" in out, (code, out))
    check("...a server with a counted call stays used", "used" in row(out, "beta")[0], out)

    code, out = run_unused(two, write_transcripts(
        ['{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mc'],
        [event("mcp__beta__run", 1)]))
    check("a line cut inside the tool name makes zero-call servers unknown",
          "UNUSED" not in out and "UNKNOWN" in row(out, "alpha")[0] and code == 1, (code, out))

    code, out = run_unused(two, write_transcripts(["log noise, not json"],
                                                  [event("mcp__alpha__ping", 1)]))
    check("a skipped line that cannot hold a call does not block a verdict",
          code == 0 and "UNUSED" in row(out, "beta")[0] and "INCOMPLETE" not in out, (code, out))

    no_time = event("mcp__alpha__ping", 1)
    del no_time["timestamp"]
    code, out = run_unused(two, write_transcripts([no_time, event("mcp__beta__run", 1)]))
    check("a call with no timestamp makes that server unknown, not unused",
          "UNUSED" not in out and "UNKNOWN" in row(out, "alpha")[0], out)
    check("...no removal is recommended and the exit is 1",
          code == 1 and "remove" not in out and "INCOMPLETE" in out, (code, out))
    check("...a server with a counted call stays used", "used" in row(out, "beta")[0], out)

    code, out = run_unused(two, write_transcripts([no_time, event("mcp__alpha__ping", 1),
                                                   event("mcp__beta__run", 1)]))
    check("an untimed call does not matter once the server has a counted call",
          code == 0 and "UNKNOWN" not in out and "INCOMPLETE" not in out, (code, out))

    big = tempfile.mkdtemp()
    with open(os.path.join(big, "huge.jsonl"), "w", encoding="utf-8") as fh:
        line = json.dumps(event("Bash", 1)) + "\n"
        for _ in range(60000):
            fh.write(line)
    tracemalloc.start()
    run_unused(two, os.path.join(big, "*.jsonl"))
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    size = os.path.getsize(os.path.join(big, "huge.jsonl"))
    check("a large transcript is streamed, not loaded whole (%d MB file)" % (size >> 20),
          peak < size // 4, (peak, size))

    cfg = write_config(two)
    buf = io.StringIO()
    before = open(cfg, encoding="utf-8").read()
    with contextlib.redirect_stdout(buf):
        unused.main(["--config", cfg, "--transcripts", write_transcripts(
            [event("mcp__alpha__ping", 1)])], now=NOW)
    check("the config is never edited",
          open(cfg, encoding="utf-8").read() == before, before)
    os.unlink(cfg)

    code, out = run_unused({}, write_transcripts([event("Bash", 1)]))
    check("a config with no servers is handled", code == 0 and "0 of 0" in out, out)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = unused.main(["--config", os.path.join(tempfile.mkdtemp(), "nope.json"),
                            "--transcripts", write_transcripts([event("Bash", 1)])],
                           now=NOW)
    check("a missing config is exit 2, not a clean scan", code == 2, buf.getvalue())


if __name__ == "__main__":
    test_verify()
    test_measure()
    test_unused()
    print("\n%s" % ("ALL GREEN" if not FAILURES
                    else "%d FAILED: %s" % (len(FAILURES), ", ".join(FAILURES))))
    sys.exit(1 if FAILURES else 0)
