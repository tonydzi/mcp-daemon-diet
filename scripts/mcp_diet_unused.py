# -*- coding: utf-8 -*-
"""mcp_diet_unused.py -- which configured MCP servers were never called lately?

    python mcp_diet_unused.py                         # config autodetect, last 30 days
    python mcp_diet_unused.py --days 14
    python mcp_diet_unused.py --config path.json --transcripts "path/to/*.jsonl"
    (--transcripts can be repeated; it replaces the default globs)

WHY THIS EXISTS
  One shared daemon saves memory, processes, sockets and locks. It does not save tokens:
  the token cost of an MCP server is its tool list, which the client sends to the model on
  every session whatever the transport. The only thing that cuts tokens is not loading
  servers you never use. This script finds them by READING THE FACT (tool calls in your
  session transcripts), not by guessing which ones you "might need".

HOW
  1. Servers: the names in the client config (load_servers() from mcp_diet_verify.py).
  2. Calls: every transcript line is a JSON event. An assistant event carries
     message.content blocks; {"type": "tool_use", "name": "mcp__<server>__<tool>"} is a
     call. A client replaces every character outside letters, digits, "_" and "-" in the
     server name with "_" when it builds the tool name, so the configured name is
     normalised the same way before matching ("my.server" -> "my_server").
     When two configured names share a prefix ("a" and "a__b") the tool name cannot say
     which one was called, so every candidate counts as called: the script prefers a missed
     removal to recommending that you remove a server that is in use.
  3. Window: only events whose `timestamp` is within the last --days count as calls. The
     last-called date ignores the window, so you can see HOW stale an unused server is.

  The report says how many transcript files and events were scanned and which files could
  not be read. A scan of nothing would call every server unused, so it is an error. So is
  a scan that could not read every file in full: a server with no counted call is then
  UNKNOWN, not UNUSED, and no removal is recommended. Files are streamed line by line.
  The same holds when a skipped line could have held a tool call (it is not valid JSON but
  mentions "mcp_" or "tool_use", or ends inside a tool name, as a transcript still being
  written does), and for a server whose only matching calls had no readable timestamp.
  Skipped lines that look like neither (blank-ish noise, log text) are only counted.

  Only the top-level "mcpServers" of the config is read, so per-project servers kept in
  ~/.claude.json are not listed. The default transcripts are Claude Code sessions, so with
  a Claude Desktop config "unused" does not describe use in Desktop chats.

WHAT TO CHANGE
  For Claude Code, `disabledMcpServers` (a list of server names, kept per project in
  ~/.claude.json) turns a server off for one project; removing "mcpServers.<name>" turns it
  off everywhere. This script prints both options and never edits anything.

EXIT  0 = the scan ran (even if servers are unused) | 1 = no transcript found, none
      could be parsed, a transcript could not be read in full, or a server is UNKNOWN
      (see above) | 2 = no usable client config | 4 = this script crashed.
Test: _test_mcp_diet.py
"""
import argparse
import datetime
import glob
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcp_diet_verify as verify            # noqa: E402

# Main sessions, and the subagent transcripts Claude Code keeps one level deeper
# (~/.claude/projects/<project>/<sessionId>/subagents/agent-<id>.jsonl). Skipping the
# second would call a server that only subagents use "unused".
DEFAULT_TRANSCRIPTS = [
    os.path.join("~", ".claude", "projects", "*", "*.jsonl"),
    os.path.join("~", ".claude", "projects", "*", "*", "subagents", "*.jsonl"),
]


def normalise(name):
    """The server-name part of a tool name: anything but letters, digits, _ and - -> _."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def parse_time(value):
    """ISO-8601 string -> aware UTC datetime, or None when it is missing or unreadable."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when.astimezone(datetime.timezone.utc)


def match_servers(tool_name, by_norm):
    """'mcp__<server>__<tool>' -> every normalised server key that can have produced it.

    A tool name cannot say where the server part ends: with both "a" and "a__b" configured,
    "mcp__a__b__tool" is a call to "a__b" or to "a" with a tool named "b__tool". All
    candidates are returned and the caller counts each one as called, so an ambiguous call
    can never make a used server look unused. [] when it is not an MCP call of any of them.
    """
    if not isinstance(tool_name, str) or not tool_name.startswith("mcp__"):
        return []
    rest = tool_name[len("mcp__"):]
    return [norm for norm in by_norm if rest.startswith(norm + "__")]


_CUT_NAME = re.compile(r'"name"\s*:\s*"(?:m|mc|mcp|mcp_)?$')


def may_hide_call(line):
    """True when a line that could not be used might have held an MCP tool call.

    A transcript still being written ends in a half line. It matters when it mentions
    "mcp_" or "tool_use", or when it stops inside the start of a tool name.
    """
    return "mcp_" in line or "tool_use" in line or bool(_CUT_NAME.search(line.rstrip()))


def scan(paths, servers, now, days):
    """Count MCP tool calls per configured server.

    -> dict(files, events, bad_lines, suspect_lines, unreadable [(path, reason)], untimed,
            untimed_servers {name}, ambiguous, calls {name: n in window},
            last {name: datetime of newest call, any age})
    """
    by_norm = {}
    for name in servers:
        by_norm.setdefault(normalise(name), []).append(name)
    cutoff = now - datetime.timedelta(days=days)
    res = {"files": 0, "events": 0, "bad_lines": 0, "suspect_lines": 0, "unreadable": [],
           "untimed": 0, "untimed_servers": set(), "ambiguous": 0,
           "calls": dict.fromkeys(servers, 0), "last": {}}
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                # Stream: memory depends on one event, not on the whole transcript.
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        res["bad_lines"] += 1
                        res["suspect_lines"] += may_hide_call(line)
                        continue
                    if not isinstance(event, dict):
                        res["bad_lines"] += 1
                        res["suspect_lines"] += may_hide_call(line)
                        continue
                    res["events"] += 1
                    message = event.get("message")
                    content = message.get("content") if isinstance(message, dict) else None
                    if not isinstance(content, list):
                        continue
                    when = parse_time(event.get("timestamp"))
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") != "tool_use":
                            continue
                        names = [name for norm in match_servers(block.get("name"), by_norm)
                                 for name in by_norm[norm]]
                        if not names:
                            continue
                        if when is None:
                            res["untimed"] += 1
                            res["untimed_servers"].update(names)
                            continue
                        if len(names) > 1 and when >= cutoff:
                            res["ambiguous"] += 1
                        for name in names:
                            if name not in res["last"] or when > res["last"][name]:
                                res["last"][name] = when
                            if when >= cutoff:
                                res["calls"][name] += 1
                res["files"] += 1
        except (OSError, UnicodeDecodeError) as exc:
            # Calls before the bad spot were counted; the rest of the file was not seen.
            res["unreadable"].append((path, str(exc)))
    return res


def main(argv=None, now=None):
    ap = argparse.ArgumentParser(description="list MCP servers with no recent tool calls")
    ap.add_argument("--config", help="path to a client config (default: autodetect)")
    ap.add_argument("--transcripts", action="append", metavar="GLOB",
                    help="glob of .jsonl session transcripts, repeatable (default: %s)"
                    % " and ".join(DEFAULT_TRANSCRIPTS))
    ap.add_argument("--days", type=int, default=30, help="window in days (default 30)")
    args = ap.parse_args(argv)
    if args.days < 1:
        ap.error("--days must be at least 1")
    now = now or datetime.datetime.now(datetime.timezone.utc)

    try:
        servers, cfg_path = verify.load_servers(args.config)
    except ValueError as exc:
        print("FAIL: %s" % exc)
        return 2
    globs = args.transcripts or DEFAULT_TRANSCRIPTS
    paths = sorted({p for g in globs for p in glob.glob(os.path.expanduser(g))})
    if not paths:
        print("FAIL: no transcript files match %s -- wrong glob? Nothing was scanned, so "
              "no server can be called unused." % " or ".join(globs))
        return 1
    res = scan(paths, servers, now, args.days)
    print("config: %s (%d server(s))" % (cfg_path, len(servers)))
    print("scanned: %d transcript file(s), %d event(s), last %d day(s)"
          % (res["files"], res["events"], args.days))
    for path, reason in res["unreadable"]:
        print("  could not read %s: %s" % (path, reason))
    if res["bad_lines"]:
        print("  skipped %d line(s) that were not a JSON object" % res["bad_lines"])
    if res["suspect_lines"]:
        print("  %d of the skipped line(s) could have held an MCP call (cut off or "
              "unreadable)" % res["suspect_lines"])
    if res["untimed"]:
        print("  ignored %d MCP call(s) with no readable timestamp (%s)"
              % (res["untimed"], ", ".join(sorted(res["untimed_servers"]))))
    if res["ambiguous"]:
        print("  %d MCP call(s) could belong to more than one configured server (the name "
              "does not say where the server part ends); every candidate is counted as used"
              % res["ambiguous"])
    if res["events"] == 0:
        print("FAIL: no events could be parsed from %d file(s). Nothing was scanned, so "
              "no server can be called unused." % len(paths))
        return 1

    width = max([len("server")] + [len(n) for n in servers])
    print("%-*s  %6s  %-10s  %s" % (width, "server", "calls", "last call", "verdict"))
    # A transcript that could not be read in full, or a skipped line that may have held a
    # call, can hide a call to any server. A call with no timestamp hides one for that server.
    # A server with no counted call is then "unknown", not unused, and nothing is
    # recommended for removal.
    incomplete = bool(res["unreadable"] or res["suspect_lines"])
    unused = []
    unknown = []
    for name in sorted(servers):
        n = res["calls"][name]
        last = res["last"].get(name)
        if n:
            verdict = "used"
        elif incomplete or name in res["untimed_servers"]:
            verdict = "UNKNOWN"
            unknown.append(name)
        else:
            verdict = "UNUSED"
            unused.append(name)
        print("%-*s  %6d  %-10s  %s" % (width, name, n,
                                        last.strftime("%Y-%m-%d") if last else "never",
                                        verdict))
    if res["unreadable"] or unknown:
        print("INCOMPLETE: %d server(s) with no counted call may still be in use (%d file(s) "
              "could not be read in full, %d skipped line(s) may have held a call, %d call(s) "
              "had no timestamp). No removal is recommended for them; fix the input above and "
              "run again." % (len(unknown), len(res["unreadable"]), res["suspect_lines"],
                              res["untimed"]))
        return 1
    for name in unused:
        print('  %s: remove "mcpServers.%s" or add "%s" to disabledMcpServers for this '
              'project (this script edits nothing)' % (cfg_path, name, name))
    print("%d of %d server(s) unused in the last %d day(s)"
          % (len(unused), len(servers), args.days))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:        # crash-guard: own death must not read as "scanned"
        print("CRASH: %r" % (exc,))
        sys.exit(4)
