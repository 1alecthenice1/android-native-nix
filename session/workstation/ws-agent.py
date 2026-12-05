"""ws-agent: Claude Code for the Workstation screen (lineage-rango docs/workstation.md).

Runs in the unprivileged Nix app on Android (native /nix, android-native-nix) or on another
machine the phone relays to, drives the `claude` CLI through
Anthropic's Claude Agent SDK, and talks to a front end in JSON lines. The front end only
displays things and sends the user's words and decisions; every tool use that needs
approval is decided there (can_use_tool). Project files are read and written here,
inside the project directory only.

Transport: one JSON object per line over
  - stdin/stdout (default; tests, and the relay below over SSH), or
  - `--listen tcp:PORT` (127.0.0.1 only; the bridge's dev copy, an ordinary app SELinux
    keeps away from the Nix app's sockets) / `--listen unix:NAME` (abstract socket; the
    ROM bridge may connect there, sepolicy 0003) with `--token T`: the screen's first line
    must be {"op":"hello","token":T}. One screen at a time; on (re)connect the
    conversation so far is replayed, so closing/reopening the screen loses nothing. With
    no screen for 15 min (and Claude idle) the agent exits.
Projects: `--root` (default: home) bounds `project` switches; files stay inside the project.
Remote: {"op":"project","host":H,"path":…} turns this agent into a relay:
`ssh H ws-agent --project ~/<path>` (stdio protocol; how H is reached is the local ssh
config's business) and every op except `transcribe` goes there; events come back through
here, so the screen's replay still works. H must be in WS_AGENT_HOSTS (space-separated ssh
host aliases, default none); WS_AGENT_UI_HOSTS (default: all of them) are the ones the screen
offers (replay_done "hosts"). "host":"phone" = this machine.

  screen → agent                         agent → screen
  {"op":"prompt","text":…,               {"ev":"ready","project":…,"session":…}
   "attachments":[{"path":…,             {"ev":"delta","text":…}          streaming reply
   "selection":"…"}]}                    {"ev":"message","text":…}        finished text block
  {"op":"decision","id":…,"allow":b,     {"ev":"tool","id":…,"name":…,"summary":…}
   "always":b,"message":…}               {"ev":"tool_result","id":…,"error":b,"text":…}
  {"op":"interrupt"}                     {"ev":"ask","id":…,"tool":…,"summary":…,
  {"op":"ls","path":…}                     "input":{…},"diff":{path,before,after,unified}?}
  {"op":"read","path":…}                 {"ev":"status","busy":b,…}
  {"op":"write","path":…,"text":…,       {"ev":"listing"|"file"|"saved"|"sessions",…}
   "base_hash":…}                        {"ev":"error","op":…,"message":…}
  {"op":"sessions"} {"op":"resume","id":…}  {"ev":"you","text":…}           a prompt, for replay
  {"op":"project","path":…}              {"ev":"answered","id":…,"allow":b}
  {"op":"transcribe","audio":base64 WAV} {"ev":"transcript","text":…}    offline dictation
  {"op":"folders","path":…} (under root) {"ev":"folders","path":…,"entries":[…]}
  {"op":"quit"}

Terminals: the screen's terminal tabs are
pseudo-terminals owned by this agent, so the shell runs here (unprivileged) and the screen
only draws it. Data is base64 (raw bytes). Each terminal names its own host — "phone" = a
login shell in the project, a WS_AGENT_HOSTS entry = `ssh -t <host>` from here — never relayed
with the chat. Terminals outlive the screen (the last 256 KB of output is kept for
term_attach, then the size is nudged so full-screen programs repaint); the idle exit waits
while any is open. "tmux":NAME runs/attaches that session, "tmux":true picks a new name
(the screen opens every tab in tmux: shells survive agent restarts, remote tabs survive network
drops — Reconnect = term_open with the same host + name); term_close "kill":true also ends
the tmux session (also for an ended tab: host + tmux, no id). A bell (BEL outside OSC
strings, at most one per 10 s) → term_bell, for a notification while the screen is closed.
  {"op":"term_open","host":…,"cols":…,   {"ev":"term_opened","id":…,"host":…,"title":…}
   "rows":…,"tmux":…}                    {"ev":"term_output","id":…,"data":b64}
  {"op":"term_input","id":…,"data":b64,  {"ev":"term_snapshot","id":…,"data":b64}  on attach
   "leave_mode":b}   (typing after a scroll: tmux leaves copy mode first, else the keys are
                     copy-mode commands — "f" opened tmux's jump prompt, 2026-11-30)
  {"op":"term_resize","id":…,"cols","rows"} {"ev":"term_exit","id":…,"code":…}
  {"op":"term_attach","id":…,"cols","rows"} {"ev":"terms","terms":[{id,host,title}]}
  {"op":"term_close","id":…,"kill":b}    {"ev":"term_bell","id":…,"host":…,"title":…}
  {"op":"term_list"}   (replay_done also carries "terms"; term_exit also host + title)
  {"op":"term_paste","id":…,"text":…}   "Run" on a code block: typed, never entered — tmux
    paste-buffer -p (bracketed: the shell waits for Enter; works in copy mode, which it
    leaves), after the shell's prompt went quiet; several lines only with a shell in front
Prompt attachments may also be terminal text: {"terminal":TITLE,"text":…}.
"""
import argparse
import asyncio
import base64
import fcntl
import re
import signal
import struct
import subprocess
import termios
import shlex
import shutil
import tempfile
import difflib
import hashlib
import itertools
import json
import secrets
import hmac
import os
import sys
import time
from pathlib import Path

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient,
                              PermissionResultAllow, PermissionResultDeny, ResultMessage,
                              SystemMessage, TextBlock, ThinkingBlock, ToolResultBlock,
                              ToolUseBlock, UserMessage, list_sessions)
from claude_agent_sdk.types import StreamEvent

MAX_FILE = 2 * 1024 * 1024     # editor reads/writes up to 2 MB
MAX_DIFF_SIDE = 200 * 1024     # before/after sent with an `ask`; larger → unified diff only
MAX_TERMS = 8
TERM_RING = 256 * 1024         # output kept per terminal for a reconnecting screen
TERM_BACKLOG = 1024 * 1024     # pause reading a terminal while this much waits for the screen


def _controlling_tty():         # child side of Terminal: the pty becomes its controlling tty
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _winsize(cols: int, rows: int) -> bytes:
    clamp = lambda v, d: max(1, min(1000, int(v or d)))
    return struct.pack("HHHH", clamp(rows, 24), clamp(cols, 80), 0, 0)


class Terminal:
    """one pseudo-terminal: a shell (or ssh) whose output goes to the screen as term_output"""

    def __init__(self, agent, tid: str, host: str, title: str, argv: list[str], cwd: str, cols, rows,
                 tmux: str | None = None):
        self.agent, self.id, self.host, self.title, self.tmux = agent, tid, host, title, tmux
        self.in_osc = self.esc = False      # bell detection: BEL also ends OSC strings (titles)
        self.last_output = 0.0
        self.last_bell = 0.0
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, _winsize(cols, rows))
        env = {k: v for k, v in os.environ.items() if k != "WS_AGENT_TOKEN"}
        env.update(TERM="xterm-256color", COLORTERM="truecolor")
        try:
            self.proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, cwd=cwd,
                                         env=env, start_new_session=True,
                                         preexec_fn=_controlling_tty, close_fds=True)
        except Exception:
            os.close(master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(master, False)
        self.fd: int | None = master
        self.ring = bytearray()
        self.wbuf = bytearray()
        self.loop = asyncio.get_running_loop()
        self.loop.add_reader(master, self.on_read)

    def info(self):
        d = {"id": self.id, "host": self.host, "title": self.title}
        if self.tmux:
            d["tmux"] = self.tmux
        return d

    def bell_in(self, data: bytes) -> bool:
        """a real bell: BEL that doesn't terminate an OSC string (ESC ] … BEL sets titles at
        every prompt)"""
        rang = False
        for b in data:
            if self.esc:
                self.esc = False
                if b == 0x5D:                 # ESC ]  → OSC
                    self.in_osc = True
                    continue
                if b == 0x5C and self.in_osc:  # ESC \  → string terminator
                    self.in_osc = False
                    continue
            if b == 0x1B:
                self.esc = True
            elif b == 0x07:
                if self.in_osc:
                    self.in_osc = False
                else:
                    rang = True
        return rang

    def on_read(self):
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        except OSError:              # EIO: every slave end closed (the shell exited)
            data = b""
        if not data:
            return self.ended()
        self.ring += data
        del self.ring[:-TERM_RING]
        self.last_output = time.monotonic()
        self.agent.emit({"ev": "term_output", "id": self.id, "data": base64.b64encode(data).decode()})
        if self.bell_in(data) and time.monotonic() - self.last_bell > 10:
            self.last_bell = time.monotonic()
            self.agent.emit({"ev": "term_bell", **self.info()})
        if self.agent.backlog() > TERM_BACKLOG:       # the screen is behind: stop reading for now
            self.loop.remove_reader(self.fd)
            asyncio.ensure_future(self.resume())

    async def resume(self):
        try:
            await self.agent.drained()
        except Exception:
            pass
        if self.fd is not None:
            self.loop.add_reader(self.fd, self.on_read)

    def write(self, data: bytes):
        if self.fd is None:
            raise ValueError(f"terminal {self.id} has ended")
        if len(self.wbuf) + len(data) > TERM_BACKLOG:
            raise ValueError("terminal input backlog full")
        self.wbuf += data
        self.flush_input()

    def flush_input(self):
        while self.wbuf and self.fd is not None:
            try:
                n = os.write(self.fd, self.wbuf)
            except BlockingIOError:
                self.loop.add_writer(self.fd, self.flush_input)
                return
            except OSError:
                self.wbuf.clear()
                break
            del self.wbuf[:n]
        if self.fd is not None:
            self.loop.remove_writer(self.fd)

    def resize(self, cols, rows):    # the kernel sends SIGWINCH to the foreground job
        if self.fd is not None:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, _winsize(cols, rows))

    def hangup(self):
        try:
            os.killpg(self.proc.pid, signal.SIGHUP)
        except (ProcessLookupError, PermissionError):
            pass

    def ended(self):
        fd, self.fd = self.fd, None
        if fd is None:
            return
        self.loop.remove_reader(fd)
        self.loop.remove_writer(fd)
        os.close(fd)
        asyncio.ensure_future(self.reap())

    async def reap(self):
        try:
            code = await asyncio.wait_for(self.loop.run_in_executor(None, self.proc.wait), 5)
        except asyncio.TimeoutError:     # something still holds the pty's process group
            self.proc.kill()
            code = await self.loop.run_in_executor(None, self.proc.wait)
        self.agent.terms.pop(self.id, None)
        self.agent.emit({"ev": "term_exit", **self.info(), "code": code})


# module level: a generator inside a class body can't see the class's other names
_REMOTE_HOSTS = tuple(os.environ.get("WS_AGENT_HOSTS", "").split())
_UI_HOSTS = tuple(h for h in os.environ.get("WS_AGENT_UI_HOSTS", " ".join(_REMOTE_HOSTS)).split()
                  if h in _REMOTE_HOSTS)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Agent:
    REPLAY = {"ready", "you", "message", "tool", "tool_result", "ask", "answered", "status", "error"}

    def __init__(self, project: Path, claude: str, model: str | None, out, root: Path | None = None):
        self.project = project.resolve()
        self.root = (root or Path.home()).resolve()
        self.history: list[dict] = []   # replayed to a (re)connecting screen
        self.host = "phone"              # or a REMOTE_HOSTS entry while relaying
        self.remote: asyncio.subprocess.Process | None = None
        self.remote_pump: asyncio.Task | None = None
        self.last_seen = time.monotonic()
        self.claude = claude
        self.model = model
        self.out = out
        self.client: ClaudeSDKClient | None = None
        self.pump: asyncio.Task | None = None
        self.pending: dict[str, asyncio.Future] = {}
        self.ids = itertools.count(1)
        self.session: str | None = None
        self.busy = False
        self.terms: dict[str, Terminal] = {}
        self.term_ids = itertools.count(1)

    # ---- output -------------------------------------------------------------------
    def send(self, **ev):
        if ev.get("ev") in self.REPLAY:
            self.history.append(ev)
            del self.history[:-3000]
        self.emit(ev)

    def send_reply(self, **ev):
        self.emit(ev)

    def emit(self, ev):
        if self.out is None:          # no screen connected: kept in history only
            return
        try:
            self.out.write(json.dumps(ev, ensure_ascii=False) + "\n")
            self.out.flush()
        except (OSError, ValueError):
            self.out = None

    def backlog(self) -> int:         # bytes waiting for the screen (socket transport only)
        try:
            return self.out.w.transport.get_write_buffer_size()
        except AttributeError:
            return 0

    async def drained(self):
        if isinstance(self.out, SockWriter):
            await self.out.w.drain()

    # ---- paths: everything stays inside the project ---------------------------------
    def inside(self, rel: str) -> Path:
        p = (self.project / rel).resolve()
        if p != self.project and self.project not in p.parents:
            raise ValueError(f"outside the project: {rel}")
        return p

    def rel(self, p: str | Path) -> str:
        try:
            return str(Path(p).resolve().relative_to(self.project))
        except ValueError:
            return str(p)

    # ---- Claude ----------------------------------------------------------------------
    async def start(self, resume: str | None = None, project: Path | None = None):
        await self.stop_client()
        if project is not None:
            self.project = project
        self.history.clear()          # a new conversation; resume replays nothing old
        opts = ClaudeAgentOptions(
            cwd=str(self.project),
            cli_path=self.claude,
            can_use_tool=self.can_use_tool,
            include_partial_messages=True,
            system_prompt={"type": "preset", "preset": "claude_code"},
            setting_sources=["user", "project", "local"],   # CLAUDE.md, permission rules
            permission_mode="default",                       # never bypass: the screen decides
            resume=resume,
            model=self.model,
        )
        self.client = ClaudeSDKClient(options=opts)
        await self.client.connect()
        self.session = resume
        self.pump = asyncio.create_task(self.pump_messages())
        self.send(ev="ready", project=str(self.project), session=self.session, host="phone")

    async def stop_client(self):
        for f in self.pending.values():
            if not f.done():
                f.set_result({"allow": False, "message": "session ended"})
        self.pending.clear()
        if self.pump:
            self.pump.cancel()
            self.pump = None
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None

    def describe(self, tool: str, inp: dict) -> str:
        if tool == "Bash":
            return inp.get("command", "")
        for k in ("file_path", "notebook_path", "path", "pattern", "url", "query", "description"):
            if k in inp:
                v = inp[k]
                return self.rel(v) if k.endswith("path") else str(v)
        return json.dumps(inp, ensure_ascii=False)[:200]

    def diff_for(self, tool: str, inp: dict):
        """before/after of a proposed edit, so the screen can show a real diff."""
        path = inp.get("file_path")
        if tool not in ("Edit", "MultiEdit", "Write") or not path:
            return None
        p = Path(path)
        try:
            before = p.read_text() if p.exists() else ""
        except (OSError, UnicodeDecodeError):
            return None
        after = before
        if tool == "Write":
            after = inp.get("content", "")
        else:
            edits = inp.get("edits") if tool == "MultiEdit" else [inp]
            for e in edits or []:
                old, new = e.get("old_string", ""), e.get("new_string", "")
                after = after.replace(old, new) if e.get("replace_all") else after.replace(old, new, 1)
        unified = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                               "a/" + self.rel(p), "b/" + self.rel(p)))
        d = {"path": self.rel(p), "unified": unified, "new_file": not p.exists()}
        if len(before) <= MAX_DIFF_SIDE and len(after) <= MAX_DIFF_SIDE:
            d.update(before=before, after=after)
        return d

    async def can_use_tool(self, tool: str, inp: dict, ctx):
        rid = f"a{next(self.ids)}"
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        self.send(ev="ask", id=rid, tool=tool, summary=self.describe(tool, inp), input=inp,
                  diff=self.diff_for(tool, inp), can_always=bool(ctx.suggestions),
                  tool_use_id=ctx.tool_use_id)   # the screen hides that tool's plain card
        d = await fut
        self.pending.pop(rid, None)
        if d.get("allow"):
            # "always": the CLI's own suggestion (e.g. a Bash rule), saved where it says
            return PermissionResultAllow(updated_permissions=ctx.suggestions if d.get("always") else None)
        return PermissionResultDeny(message=d.get("message") or "The user declined this.")

    async def pump_messages(self):
        try:
            async for m in self.client.receive_messages():
                if isinstance(m, StreamEvent):
                    e = m.event
                    if e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                        self.send(ev="delta", text=e["delta"]["text"])
                elif isinstance(m, AssistantMessage):
                    for b in m.content:
                        if isinstance(b, TextBlock):
                            self.send(ev="message", text=b.text)
                        elif isinstance(b, ToolUseBlock):
                            self.send(ev="tool", id=b.id, name=b.name, summary=self.describe(b.name, b.input))
                        elif isinstance(b, ThinkingBlock):
                            self.send(ev="thinking")
                elif isinstance(m, UserMessage) and isinstance(m.content, list):
                    for b in m.content:
                        if isinstance(b, ToolResultBlock):
                            c = b.content
                            text = c if isinstance(c, str) else "\n".join(
                                x.get("text", "") for x in (c or []) if isinstance(x, dict))
                            self.send(ev="tool_result", id=b.tool_use_id, error=bool(b.is_error),
                                      text=(text or "")[:4000])
                elif isinstance(m, SystemMessage) and m.subtype == "init":
                    self.session = m.data.get("session_id", self.session)
                    self.send(ev="status", busy=self.busy, session=self.session, model=m.data.get("model"))
                elif isinstance(m, ResultMessage):
                    self.busy = False
                    self.session = m.session_id
                    self.send(ev="status", busy=False, session=m.session_id, result=m.subtype,
                              error=m.is_error, turns=m.num_turns, cost_usd=m.total_cost_usd,
                              duration_ms=m.duration_ms)
        except asyncio.CancelledError:
            raise
        except Exception as e:      # the CLI died: tell the screen, it can resume
            self.busy = False
            self.send(ev="error", op="claude", message=f"{type(e).__name__}: {e}")

    # ---- commands from the screen ---------------------------------------------------
    # ---- remote: relay to ws-agent on another machine over SSH ----------------------------
    # other machines the screen may open projects/terminals on (ssh host aliases); the screen
    # shows UI_HOSTS (replay_done "hosts") — the app itself names no machine
    REMOTE_HOSTS = _REMOTE_HOSTS
    UI_HOSTS = _UI_HOSTS

    @staticmethod
    def remote_cmd(host: str, command: str) -> list[str]:
        if os.environ.get("WS_AGENT_TEST_REMOTE") == "1":      # tests: "remote" = this machine
            return ["sh", "-c", command]
        return ["ssh", "-T", "-o", "ServerAliveInterval=30", host, command]

    @staticmethod
    def safe_rel(path: str) -> str:
        p = Path(path or ".")
        if p.is_absolute() or ".." in p.parts:
            raise ValueError(f"path must stay inside the home folder: {path}")
        return str(p)

    async def start_remote(self, host: str, path: str):
        if host not in self.REMOTE_HOSTS:
            raise ValueError(f"unknown host {host!r}")
        rel = self.safe_rel(path)
        await self.stop_client()
        await self.stop_remote()
        self.history.clear()
        self.host = host
        cmd = f"exec ws-agent --project ~/{shlex.quote(rel)}" + (f" --model {shlex.quote(self.model)}" if self.model else "")
        self.remote = await asyncio.create_subprocess_exec(
            *self.remote_cmd(host, cmd), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024)
        self.remote_pump = asyncio.create_task(self.pump_remote(self.remote, host))

    async def pump_remote(self, proc, host):
        async for line in proc.stdout:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev["host"] = host
            if ev.get("ev") == "status":
                self.busy = bool(ev.get("busy"))
            if ev.get("ev") == "ready":
                self.project = Path(ev.get("project", "")) if ev.get("project") else self.project
            if ev.get("ev") in self.REPLAY:
                self.send(**ev)
            else:
                self.send_reply(**ev)
        err = (await proc.stderr.read()).decode(errors="replace").strip().splitlines()
        if self.remote is proc:          # not a deliberate switch: tell the screen
            self.busy = False
            self.send(ev="error", op="remote", host=host,
                      message=f"connection to {host} ended" + (f": {err[-1]}" if err else ""))
            self.remote = None

    async def stop_remote(self):
        proc, self.remote = self.remote, None
        if proc:
            try:
                proc.stdin.write(b'{"op":"quit"}\n')
                await proc.stdin.drain()
                await asyncio.wait_for(proc.wait(), 10)
            except (OSError, asyncio.TimeoutError):
                proc.kill()
        if self.remote_pump:
            self.remote_pump.cancel()
            self.remote_pump = None
        self.host = "phone"

    async def to_remote(self, c: dict):
        self.remote.stdin.write((json.dumps(c) + "\n").encode())
        await self.remote.stdin.drain()

    async def remote_folders(self, host: str, path: str):
        if host not in self.REMOTE_HOSTS:
            raise ValueError(f"unknown host {host!r}")
        rel = self.safe_rel(path)
        cmd = (f"cd ~ && find {shlex.quote(rel)} -mindepth 1 -maxdepth 1 -type d "
               f"-not -name '.*' -printf '%f\\n' | sort")
        pr = await asyncio.create_subprocess_exec(*self.remote_cmd(host, cmd),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(pr.communicate(), 60)
        if pr.returncode != 0:
            raise ValueError(f"{host}: " + (err.decode(errors="replace").strip().splitlines() or ["unreachable"])[-1])
        self.send_reply(ev="folders", host=host, path=rel,
                        entries=[x for x in out.decode(errors="replace").splitlines() if x])

    # ---- terminals ----------------------------------------------------------------
    TMUX_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")

    def tmux_name(self, tmux) -> str | None:
        if tmux is True:
            return f"ws-{secrets.token_hex(3)}"
        if tmux in (None, False, ""):
            return None
        if not self.TMUX_NAME.fullmatch(str(tmux)):
            raise ValueError(f"bad tmux session name {tmux!r}")
        return str(tmux)

    def term_argv(self, host: str, tmux: str | None) -> tuple[list[str], str, str]:
        """(argv, cwd, title) for a new terminal"""
        if tmux is not None and not self.TMUX_NAME.fullmatch(str(tmux)):
            raise ValueError(f"bad tmux session name {tmux!r}")
        attach = ["tmux", "new-session", "-A", "-s", tmux] if tmux else []
        if host == "phone":
            shell = os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"
            if attach and not shutil.which("tmux"):
                raise ValueError("tmux isn't installed here")
            cwd = str(self.project) if not self.remote and self.project.is_dir() else str(Path.home())
            return attach or [shell, "-l"], cwd, f"tmux {tmux}" if tmux else Path(shell).name
        if host not in self.REMOTE_HOSTS:
            raise ValueError(f"unknown host {host!r}")
        title = f"{host} · tmux {tmux}" if tmux else host
        if os.environ.get("WS_AGENT_TEST_REMOTE") == "1":      # tests: "remote" = this machine
            return ["sh"], str(Path.home()), title
        return (["ssh", "-t", "-o", "ServerAliveInterval=30", host] + [shlex.quote(a) for a in attach],
                str(Path.home()), title)

    def term(self, c: dict) -> Terminal:
        t = self.terms.get(c.get("id"))
        if not t:
            raise ValueError(f"no terminal {c.get('id')!r}")
        return t

    def term_list(self):
        return [t.info() for t in self.terms.values()]

    async def term_op(self, op: str, c: dict):
        if op == "term_open":
            if len(self.terms) >= MAX_TERMS:
                raise ValueError(f"at most {MAX_TERMS} terminals")
            host = c.get("host") or "phone"
            tmux = self.tmux_name(c.get("tmux"))
            argv, cwd, title = self.term_argv(host, tmux)
            tid = f"t{next(self.term_ids)}"
            self.terms[tid] = Terminal(self, tid, host, title, argv, cwd, c.get("cols"), c.get("rows"), tmux)
            self.send_reply(ev="term_opened", **self.terms[tid].info())
        elif op == "term_input":
            t = self.term(c)
            data = base64.b64decode(c.get("data", ""), validate=True)
            if c.get("leave_mode") and t.tmux:
                await self.leave_copy_mode(t)
            t.write(data)
        elif op == "term_resize":
            self.term(c).resize(c.get("cols"), c.get("rows"))
        elif op == "term_attach":       # a (re)connected screen: size, then what was on screen
            t = self.term(c)
            t.resize(c.get("cols"), c.get("rows"))
            self.send_reply(ev="term_snapshot", id=t.id, data=base64.b64encode(bytes(t.ring)).decode())
            # the replayed bytes may start mid-screen and an unchanged size sends no SIGWINCH:
            # one row less, then back, so full-screen programs (nvim, tmux) repaint
            cols, rows = c.get("cols"), c.get("rows")
            if cols and rows and int(rows) > 2:      # only with the screen's real size
                t.resize(cols, int(rows) - 1)
                await asyncio.sleep(0.2)
                t.resize(cols, rows)
        elif op == "term_close":
            t = self.terms.get(c.get("id"))
            host = t.host if t else (c.get("host") or "phone")
            tmux = t.tmux if t else c.get("tmux")
            if c.get("kill") and tmux:      # close for good: end the tmux session too
                await self.kill_tmux(host, self.tmux_name(tmux))
            if t:
                t.hangup()
            elif not (c.get("kill") and tmux):
                raise ValueError(f"no terminal {c.get('id')!r}")
        elif op == "term_list":
            self.send_reply(ev="terms", terms=self.term_list())
        elif op == "term_paste":
            await self.term_paste(self.term(c), str(c.get("text", "")))
        else:
            raise ValueError(f"unknown op {op!r}")

    PASTE_SCRIPT = r"""
n="=$1:"; multi=$2      # pane target: session (exact), its current window + pane
[ "$(tmux display -p -t "$n" '#{pane_in_mode}')" = 1 ] && tmux send-keys -t "$n" -X cancel
if [ "$multi" = 1 ]; then
  cmd=$(tmux display -p -t "$n" '#{pane_current_command}')
  case "$cmd" in bash|zsh|fish|sh|dash|ksh|mksh) ;; *) echo "not at a shell prompt ($cmd)" >&2; exit 3 ;; esac
fi
tmux load-buffer -b ws-run - && tmux paste-buffer -p -d -b ws-run -t "$n"
"""

    async def term_paste(self, t: "Terminal", text: str):
        # printable text only: nothing that acts as Enter or starts an escape sequence
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text.replace("\r\n", "\n")).rstrip("\n")
        if not text:
            return
        if len(text.encode()) > 64 * 1024:
            raise ValueError("too much text to paste")
        if not t.tmux:
            raise ValueError("Run needs a tmux tab (open a new one)")
        # a fresh tab: wait for the shell's prompt (output, then 0.5 s quiet), at most 15 s
        until = time.monotonic() + 15
        while time.monotonic() < until and (not t.ring or time.monotonic() - t.last_output < 0.5):
            await asyncio.sleep(0.1)
        argv = ["sh", "-c", self.PASTE_SCRIPT, "ws-paste", t.tmux, "1" if "\n" in text else "0"]
        if t.host != "phone":
            argv = self.remote_cmd(t.host, " ".join(shlex.quote(a) for a in argv))
        pr = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(pr.communicate(text.encode()), 30)
        if pr.returncode != 0:
            raise ValueError("paste: " + (err.decode(errors="replace").strip().splitlines() or ["failed"])[-1])

    async def leave_copy_mode(self, t: "Terminal"):
        target = f"={t.tmux}:"
        argv = ["tmux", "if-shell", "-F", "-t", target, "#{pane_in_mode}", f"send-keys -t {target} -X cancel"]
        if t.host != "phone":
            argv = self.remote_cmd(t.host, " ".join(shlex.quote(a) for a in argv))
        try:
            pr = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.DEVNULL,
                                                      stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(pr.wait(), 10)
        except (OSError, asyncio.TimeoutError):
            pass

    async def kill_tmux(self, host: str, name: str):
        argv = ["tmux", "kill-session", "-t", f"={name}"]
        if host != "phone":
            if host not in self.REMOTE_HOSTS:
                raise ValueError(f"unknown host {host!r}")
            argv = self.remote_cmd(host, " ".join(shlex.quote(a) for a in argv))
        try:
            pr = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.DEVNULL,
                                                      stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(pr.wait(), 30)
        except (OSError, asyncio.TimeoutError):
            pass                         # the session is gone already, or the host unreachable

    def stop_terms(self):
        for t in list(self.terms.values()):
            t.hangup()

    async def handle(self, c: dict):
        op = c.get("op")
        host = c.get("host")
        if str(op).startswith("term_"):    # terminals name their own host; never relayed
            return await self.term_op(op, c)
        # routing: project/folders name their host; transcribe is always local (phone mic);
        # everything else goes where the current project is
        if op == "project" and host and host != "phone":
            return await self.start_remote(host, c.get("path", "."))
        if op == "project" and host == "phone" and self.remote:
            await self.stop_remote()
        if op == "folders" and host and host != "phone":
            return await self.remote_folders(host, c.get("path", "."))
        if self.remote and op not in ("transcribe", "folders", "project"):
            if op == "prompt":
                self.busy = True
            return await self.to_remote(c)

        if op == "prompt":
            text = c.get("text", "")
            for a in c.get("attachments") or []:
                if a.get("terminal") is not None:     # selected terminal output
                    text += f"\n\n(Output from the user's terminal {str(a['terminal'])[:60]}:)\n```\n{str(a.get('text', ''))[:100000]}\n```"
                    continue
                path = self.rel(self.inside(a["path"]))
                where = "open in the editor" if a.get("open") else "attached"
                if a.get("selection"):
                    text += f"\n\n(The user has {path} {where}; selected lines:)\n```\n{a['selection']}\n```"
                else:
                    text += f"\n\n(The user has {path} {where}.)"
            self.send(ev="you", text=c.get("text", ""),
                      attachments=[a.get("path") or f"terminal {a.get('terminal')}" for a in c.get("attachments") or []])
            self.busy = True
            self.send(ev="status", busy=True, session=self.session)
            await self.client.query(text)
        elif op == "decision":
            f = self.pending.get(c.get("id"))
            if not f or f.done():
                raise ValueError(f"no open question {c.get('id')}")
            f.set_result(c)
            self.send(ev="answered", id=c["id"], allow=bool(c.get("allow")))
        elif op == "interrupt":
            await self.client.interrupt()
        elif op == "ls":
            p = self.inside(c.get("path", "."))
            items = sorted(p.iterdir(), key=lambda q: (not q.is_dir(), q.name.lower()))
            self.send(ev="listing", path=self.rel(p), entries=[
                {"name": q.name, "dir": q.is_dir()} for q in items if q.name != ".git"])
        elif op == "read":
            p = self.inside(c["path"])
            if p.stat().st_size > MAX_FILE:
                raise ValueError("file too large for the editor")
            text = p.read_text()
            self.send(ev="file", path=self.rel(p), text=text, hash=sha(text))
        elif op == "write":
            p = self.inside(c["path"])
            text = c["text"]
            if len(text.encode()) > MAX_FILE:
                raise ValueError("file too large")
            cur = p.read_text() if p.exists() else None
            if cur is not None and c.get("base_hash") != sha(cur):
                # changed since the editor loaded it (e.g. Claude edited it): don't overwrite
                self.send(ev="conflict", path=self.rel(p), text=cur, hash=sha(cur))
                return
            tmp = p.with_name(f".{p.name}.ws-agent-tmp")
            tmp.write_text(text)
            os.replace(tmp, p)
            self.send(ev="saved", path=self.rel(p), hash=sha(text))
        elif op == "sessions":
            self.send(ev="sessions", sessions=[
                {"id": s.session_id, "title": s.summary, "modified_ms": s.last_modified}
                for s in list_sessions(directory=str(self.project), limit=30)])
        elif op == "resume":
            await self.start(resume=c["id"])
        elif op == "transcribe":    # the screen's mic button: WAV (base64) → text, offline (whisper)
            if not shutil.which("dictate"):
                # any command that takes a 16 kHz WAV and prints its text (e.g. whisper.cpp)
                raise ValueError("no offline dictation here (needs `dictate --quiet FILE.wav` → text on PATH)")
            audio = base64.b64decode(c["audio"], validate=True)
            if len(audio) > 8 * 1024 * 1024:
                raise ValueError("recording too long")
            with tempfile.TemporaryDirectory() as td:
                wav = Path(td) / "mic.wav"
                wav.write_bytes(audio)
                pr = await asyncio.create_subprocess_exec("dictate", "--quiet", str(wav),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                out, err = await pr.communicate()
            if pr.returncode != 0:
                raise ValueError("dictate: " + (err or out).decode(errors="replace").strip()[-200:])
            self.send_reply(ev="transcript", text=" ".join(out.decode(errors="replace").split()))
        elif op == "folders":       # project picker: directories under the root
            p = (self.root / c.get("path", ".")).resolve()
            if p != self.root and self.root not in p.parents:
                raise ValueError(f"outside {self.root}")
            self.send_reply(ev="folders", host="phone", path=str(p.relative_to(self.root)) if p != self.root else ".",
                            entries=sorted(q.name for q in p.iterdir()
                                           if q.is_dir() and not q.name.startswith(".")))
        elif op == "project":
            p = (self.root / c["path"]).resolve()
            if p != self.root and self.root not in p.parents or not p.is_dir():
                raise ValueError(f"not a folder under {self.root}: {c['path']}")
            await self.start(project=p)
        else:
            raise ValueError(f"unknown op {op!r}")


async def serve_lines(agent: Agent, reader: asyncio.StreamReader, until_quit: asyncio.Event):
    """read commands from one connection until it closes; each command is its own task, so
    a decision isn't stuck behind a running prompt"""
    tasks = set()
    while line := await reader.readline():
        agent.last_seen = time.monotonic()
        if not line.strip():
            continue
        try:
            c = json.loads(line)
        except json.JSONDecodeError as e:
            agent.send_reply(ev="error", op=None, message=f"bad JSON: {e}")
            continue
        if c.get("op") == "quit":
            until_quit.set()
            return

        async def run(c=c):
            try:
                await agent.handle(c)
            except Exception as e:
                agent.send_reply(ev="error", op=c.get("op"), message=f"{type(e).__name__}: {e}")
        t = asyncio.create_task(run())
        tasks.add(t)
        t.add_done_callback(tasks.discard)


class SockWriter:
    """file-like adapter so Agent.emit can write to a StreamWriter"""
    def __init__(self, w: asyncio.StreamWriter):
        self.w = w

    def write(self, s: str):
        if self.w.is_closing():
            raise OSError("closed")
        self.w.write(s.encode())

    def flush(self):
        pass


async def listen(agent: Agent, spec: str, token: str, quit_ev: asyncio.Event):
    current: list[asyncio.StreamWriter] = []

    async def on_conn(r: asyncio.StreamReader, w: asyncio.StreamWriter):
        try:
            first = await asyncio.wait_for(r.readline(), 10)
            hello = json.loads(first or b"{}")
            if hello.get("op") != "hello" or not hmac.compare_digest(str(hello.get("token", "")), token):
                w.close()
                return
        except (asyncio.TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
            w.close()
            return
        for old in current:            # one screen at a time: the newest wins
            old.close()
        current[:] = [w]
        agent.out = SockWriter(w)
        agent.last_seen = time.monotonic()
        agent.emit({"ev": "replay", "count": len(agent.history)})
        for ev in list(agent.history):
            agent.emit(ev)
        agent.emit({"ev": "replay_done", "busy": agent.busy, "project": str(agent.project),
                    "root": str(agent.root), "host": agent.host, "terms": agent.term_list(),
                    "stale": stale(), "hosts": list(agent.UI_HOSTS)})
        try:
            await serve_lines(agent, r, quit_ev)
        except ConnectionError:          # the screen went away mid-stream: a normal disconnect
            pass
        finally:
            if current == [w]:
                agent.out = None
                current.clear()
            w.close()

    kind, _, addr = spec.partition(":")
    if kind == "tcp":
        server = await asyncio.start_server(on_conn, "127.0.0.1", int(addr), limit=16 * 1024 * 1024)
    elif kind == "unix":
        server = await asyncio.start_unix_server(on_conn, "\0" + addr, limit=16 * 1024 * 1024)
    else:
        raise SystemExit(f"--listen: tcp:PORT or unix:NAME, not {spec!r}")
    async with server:
        while not quit_ev.is_set():
            try:
                await asyncio.wait_for(quit_ev.wait(), 30)
            except asyncio.TimeoutError:
                idle = time.monotonic() - agent.last_seen
                if agent.out is None and not agent.busy and not agent.terms and idle > 15 * 60:
                    break


def _wrapper_path() -> str:
    w = shutil.which("ws-agent")
    return os.path.realpath(w) if w else ""


# the launcher installed when this agent started: a later update that changes only its
# environment (2026-12-05: WS_AGENT_UI_HOSTS gained proto) keeps ws-agent.py the same file,
# so comparing the script alone missed it and the 6-hour-old agent kept the old host list
_STARTED_WRAPPER = _wrapper_path()


def stale() -> bool:
    """an update (home-manager switch / rebuild) installed a different ws-agent than this
    running one — new code, new Python, or a new environment in the launcher: a long-lived
    agent (terminals keep it alive) would otherwise keep running the old one and fail
    requests a newer screen makes. The screen offers a restart."""
    try:
        wrapper = shutil.which("ws-agent")
        if not wrapper:
            return False
        if os.path.abspath(__file__) not in Path(wrapper).read_text(errors="replace"):
            return True
        return bool(_STARTED_WRAPPER) and _wrapper_path() != _STARTED_WRAPPER
    except OSError:
        return False


def usable_project(a) -> Path:
    """a missing project folder (e.g. a path saved from another machine, where the agent used
    to die) → start in the root instead"""
    p = Path(a.project).expanduser()
    if p.is_dir():
        return p
    root = Path(a.root).expanduser() if a.root else Path.home()
    print(f"ws-agent: project {p} doesn't exist here, using {root}", file=sys.stderr)
    return root


async def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", default=".")
    ap.add_argument("--root", default=None, help="folder that bounds project switches (default: home)")
    ap.add_argument("--claude", default=os.environ.get("WS_AGENT_CLAUDE", "claude"))
    # default: Claude Code's own choice; WS_AGENT_MODEL / --model pins one (explicitly, so a
    # different "model" in ~/.claude/settings.json used by other front ends doesn't apply here)
    ap.add_argument("--model", default=os.environ.get("WS_AGENT_MODEL") or None)
    ap.add_argument("--resume", default=None)
    ap.add_argument("--listen", default=None, help="tcp:PORT (127.0.0.1) or unix:NAME (abstract)")
    ap.add_argument("--token", default=os.environ.get("WS_AGENT_TOKEN"))
    a = ap.parse_args()
    if a.listen and not (a.token and len(a.token) >= 32):
        raise SystemExit("--listen needs --token (at least 32 characters)")
    quit_ev = asyncio.Event()
    if a.listen:
        agent = Agent(usable_project(a), a.claude, a.model, None, Path(a.root) if a.root else None)
        try:
            await agent.start(resume=a.resume)
            await listen(agent, a.listen, a.token, quit_ev)
        finally:
            agent.stop_terms()
            await agent.stop_client()
            await agent.stop_remote()
        return
    agent = Agent(usable_project(a), a.claude, a.model, sys.stdout, Path(a.root) if a.root else None)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    try:
        await agent.start(resume=a.resume)
        await serve_lines(agent, reader, quit_ev)
    finally:
        agent.stop_terms()
        await agent.stop_client()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
