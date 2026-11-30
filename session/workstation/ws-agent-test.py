"""ws-agent-test: end-to-end test of ws-agent.

Socket checks (no model calls): token, replay, folders/project, terminals (pty, size, reattach,
bell, tmux, Run/term_paste, copy mode) and the SSH relay — "remote" hosts are this machine
(WS_AGENT_TEST_REMOTE=1). Then, unless --socket-only, a throwaway git repo where the test plays
the screen: file ops, a denied and an allowed Edit (Drop must leave the file untouched), a
denied shell command, interrupt, session list. Model: haiku (cheap).
Usage: ws-agent-test [--agent ws-agent] [--keep] [--socket-only]
"""
import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ok_count = fail_count = 0


def check(cond, label, detail=""):
    global ok_count, fail_count
    if cond:
        ok_count += 1
        print(f"✓ {label}")
    else:
        fail_count += 1
        print(f"✗ {label}" + (f"  ({detail})" if detail else ""))


class Screen:
    def __init__(self, proc):
        self.p = proc
        self.events: asyncio.Queue = asyncio.Queue()
        self.log = []

    async def read(self):
        while line := await self.p.stdout.readline():
            ev = json.loads(line)
            self.log.append(ev)
            await self.events.put(ev)
        await self.events.put({"ev": "exit", "code": await self.p.wait()})

    async def send(self, **c):
        self.p.stdin.write((json.dumps(c) + "\n").encode())
        await self.p.stdin.drain()

    async def wait(self, pred, timeout=120, on=None):
        """next event matching pred; `on(ev)` sees every event on the way"""
        async def go():
            while True:
                ev = await self.events.get()
                if on:
                    await on(ev)
                if pred(ev):
                    return ev
        return await asyncio.wait_for(go(), timeout)


async def turn(s, text, decide, timeout=180):
    """one prompt: answer every `ask` with decide(ev) → (allow, always); collect events"""
    asks, seen = [], []

    async def on(ev):
        seen.append(ev)
        if ev.get("ev") == "ask":
            asks.append(ev)
            allow = decide(ev)
            await s.send(op="decision", id=ev["id"], allow=allow)
    await s.send(op="prompt", text=text)
    await s.wait(lambda e: e.get("ev") == "status" and e.get("busy") is True, 30)
    end = await s.wait(lambda e: e.get("ev") == "status" and e.get("busy") is False, timeout, on)
    return asks, seen, end


async def socket_checks(agent_cmd: str, d: Path):
    """--listen tcp: token, replay, folders/project — no model calls"""
    import secrets
    import socket as so
    print("== socket transport (no model calls)")
    with so.socket() as t:
        t.bind(("127.0.0.1", 0))
        port = t.getsockname()[1]
    token = secrets.token_hex(32)
    (d / "sub").mkdir()
    import os
    proc = await asyncio.create_subprocess_exec(
        agent_cmd, "--project", str(d), "--root", str(d), "--model", "haiku",
        "--listen", f"tcp:{port}", "--token", token,
        env={**os.environ, "WS_AGENT_TEST_REMOTE": "1", "WS_AGENT_HOSTS": "box other", "WS_AGENT_UI_HOSTS": "box"})

    async def connect(tok):
        for _ in range(100):
            try:
                r, w = await asyncio.open_connection("127.0.0.1", port, limit=16 * 1024 * 1024)
                break
            except OSError:
                await asyncio.sleep(0.2)
        w.write((json.dumps({"op": "hello", "token": tok}) + "\n").encode())
        await w.drain()
        return r, w

    async def until(r, kind, timeout=60):
        async def go():
            while line := await r.readline():
                ev = json.loads(line)
                if ev.get("ev") == kind:
                    return ev
            return {"ev": "closed"}
        return await asyncio.wait_for(go(), timeout)
    try:
        r, w = await connect("wrong" * 10)
        line = await asyncio.wait_for(r.readline(), 10)
        check(line == b"", "wrong token: connection closed, nothing sent")
        w.close()
        r, w = await connect(token)
        ev = await until(r, "replay_done")
        check(ev.get("ev") == "replay_done" and ev.get("project") == str(d), "right token: replay", ev)
        check(ev.get("hosts") == ["box"], "replay_done names the hosts the screen may offer", ev.get("hosts"))
        w.write(b'{"op":"folders","path":"."}\n')
        ev = await until(r, "folders", 10)
        check(ev.get("entries") == ["sub"], "folders under the root", ev)
        w.write(b'{"op":"folders","path":".."}\n')
        ev = await until(r, "error", 10)
        check("outside" in ev.get("message", ""), "folders outside the root refused", ev)
        w.write(b'{"op":"project","path":"sub"}\n')
        ev = await until(r, "ready", 60)
        check(ev.get("project") == str(d / "sub"), "switched project", ev)
        w.close()
        r, w = await connect(token)       # reconnect: the new conversation's 'ready' is replayed
        evs = []
        async def collect():
            while line := await r.readline():
                e = json.loads(line)
                evs.append(e)
                if e.get("ev") == "replay_done":
                    return
        await asyncio.wait_for(collect(), 10)
        check(any(e.get("ev") == "ready" and e.get("project") == str(d / "sub") for e in evs),
              "reconnect replays the conversation", [e.get("ev") for e in evs])
        # terminals: a pty owned by the agent, outliving the screen
        import base64

        def b64(t):
            return base64.b64encode(t.encode()).decode()

        async def term_until(r, tid, needle, timeout=20, kinds=("term_output",)):
            buf = ""
            async def go():
                nonlocal buf
                while line := await r.readline():
                    e = json.loads(line)
                    if e.get("ev") in kinds and e.get("id") == tid:
                        buf += base64.b64decode(e["data"]).decode(errors="replace")
                        if needle in buf:
                            return True
                return False
            try:
                return await asyncio.wait_for(go(), timeout)
            except asyncio.TimeoutError:
                return False

        def tsend(**c):
            w.write((json.dumps(c) + "\n").encode())
        tsend(op="term_open", host="phone", cols=80, rows=24)
        ev = await until(r, "term_opened", 10)
        tid = ev.get("id")
        check(bool(tid) and ev.get("host") == "phone", "terminal opened", ev)
        tsend(op="term_input", id=tid, data=b64("echo ws-$((6*7)); pwd\n"))
        check(await term_until(r, tid, "ws-42"), "terminal runs commands")
        tsend(op="term_input", id=tid, data=b64("stty size\n"))
        check(await term_until(r, tid, "24 80"), "terminal has the screen's size")
        tsend(op="term_resize", id=tid, cols=100, rows=30)
        tsend(op="term_input", id=tid, data=b64("stty size\n"))
        check(await term_until(r, tid, "30 100"), "resize reaches the shell")
        w.close()
        r, w = await connect(token)        # the screen goes away and comes back
        ev = await until(r, "replay_done", 10)
        check([t.get("id") for t in ev.get("terms", [])] == [tid], "terminal survives the screen", ev)
        tsend(op="term_attach", id=tid, cols=90, rows=20)
        check(await term_until(r, tid, "ws-42", kinds=("term_snapshot",)), "attach redraws earlier output")
        tsend(op="term_input", id=tid, data=b64("exit\n"))
        ev = await until(r, "term_exit", 15)
        check(ev.get("id") == tid, "exit ends the terminal", ev)
        tsend(op="term_list")
        ev = await until(r, "terms", 10)
        check(ev.get("terms") == [], "ended terminal is gone", ev)
        tsend(op="term_open", host="box", cols=80, rows=24)
        ev = await until(r, "term_opened", 10)
        rid = ev.get("id")
        tsend(op="term_input", id=rid, data=b64("echo remote-$((2+3))\n"))
        check(ev.get("host") == "box" and await term_until(r, rid, "remote-5"), "terminal on another machine (ssh)", ev)
        tsend(op="term_close", id=rid)
        ev = await until(r, "term_exit", 15)
        check(ev.get("id") == rid, "close hangs up the terminal", ev)
        # bell: a title (OSC … BEL, every prompt) is no bell; a plain BEL is
        tsend(op="term_open", host="phone", cols=80, rows=24)
        ev = await until(r, "term_opened", 10)
        bid = ev.get("id")
        async def bell_within(t):
            try:
                await asyncio.wait_for(until(r, "term_bell", t), t)
                return True
            except asyncio.TimeoutError:
                return False
        tsend(op="term_input", id=bid, data=b64("printf '\\033]0;a title\\007'\n"))
        check(not await bell_within(2), "a window title is not a bell")
        tsend(op="term_input", id=bid, data=b64("printf '\\007'\n"))
        check(await bell_within(5), "a bell is reported (term_bell)")
        tsend(op="term_close", id=bid)
        await until(r, "term_exit", 15)
        # tmux: a generated session name; close with kill ends the session
        if shutil.which("tmux"):
            tsend(op="term_open", host="phone", tmux=True, cols=80, rows=24)
            ev = await until(r, "term_opened", 10)
            xid, name = ev.get("id"), ev.get("tmux", "")
            check(name.startswith("ws-"), "tmux tab gets a session name", ev)
            tsend(op="term_input", id=xid, data=b64("echo in-tmux-$((1+1))\n"))
            check(await term_until(r, xid, "in-tmux-2"), "shell runs inside tmux")
            # Run (term_paste): typed, not run until Enter — also from copy mode, also several lines
            m1, m2 = d / "m1", d / "m2"
            subprocess.run(["tmux", "copy-mode", "-t", "=" + name])
            tsend(op="term_paste", id=xid, text=f"touch {m1}\n")
            await asyncio.sleep(2.5)
            not_yet = not m1.exists()
            tsend(op="term_input", id=xid, data=b64("\r"))
            await asyncio.sleep(1.5)
            check(not_yet and m1.exists(), "Run types the command (from copy mode), Enter runs it",
                  {"before": not not_yet, "after": m1.exists()})
            tsend(op="term_paste", id=xid, text=f"true\ntouch {m2}")
            await asyncio.sleep(2.5)
            not_yet = not m2.exists()
            tsend(op="term_input", id=xid, data=b64("\r"))
            await asyncio.sleep(1.5)
            check(not_yet and m2.exists(), "Run with several lines waits for Enter (bracketed paste)",
                  {"before": not not_yet, "after": m2.exists()})
            # typing after a scroll: leave_mode takes the pane out of copy mode first
            subprocess.run(["tmux", "copy-mode", "-t", "=" + name + ":"])
            tsend(op="term_input", id=xid, leave_mode=True, data=b64("echo left-mode-$((2*4))\r"))
            check(await term_until(r, xid, "left-mode-8"), "typing after a scroll leaves tmux copy mode")
            alive = subprocess.run(["tmux", "has-session", "-t", "=" + name]).returncode == 0
            tsend(op="term_close", id=xid, kill=True)
            ev = await until(r, "term_exit", 15)
            gone = subprocess.run(["tmux", "has-session", "-t", "=" + name], stderr=subprocess.DEVNULL).returncode != 0
            check(alive and gone and ev.get("tmux") == name, "close with kill ends the tmux session",
                  {"alive": alive, "gone": gone, "ev": ev})
        else:
            print("  (tmux checks skipped: no tmux)")
        tsend(op="term_open", host="evil")
        ev = await until(r, "error", 10)
        check("unknown host" in ev.get("message", ""), "terminal on an unknown host refused", ev)
        tsend(op="term_open", host="phone", tmux="a b; rm -rf ~")
        ev = await until(r, "error", 10)
        check("bad tmux" in ev.get("message", ""), "bad tmux session name refused", ev)
        # remote relay (WS_AGENT_TEST_REMOTE=1: "remote" = ws-agent on this machine via sh)
        rel = str(d.relative_to(Path.home())) if Path.home() in d.parents else None
        if rel:
            w.write((json.dumps({"op": "folders", "host": "box", "path": rel}) + "\n").encode())
            ev = await until(r, "folders", 30)
            check(ev.get("host") == "box" and "sub" in ev.get("entries", []), "folders on another machine (relay)", ev)
            w.write((json.dumps({"op": "project", "host": "box", "path": rel + "/sub"}) + "\n").encode())
            ev = await until(r, "ready", 90)
            check(ev.get("host") == "box" and ev.get("project", "").endswith("/sub"), "project on another machine (relay)", ev)
            (d / "sub" / "remote.txt").write_text("from box\n")
            w.write(b'{"op":"read","path":"remote.txt"}\n')
            ev = await until(r, "file", 30)
            check(ev.get("text") == "from box\n" and ev.get("host") == "box", "file op relayed", ev)
            w.write(b'{"op":"project","host":"evil","path":"."}\n')
            ev = await until(r, "error", 10)
            check("unknown host" in ev.get("message", ""), "unknown host refused", ev)
            w.write(b'{"op":"folders","host":"box","path":"../.."}\n')
            ev = await until(r, "error", 10)
            check("inside the home" in ev.get("message", ""), "remote path escape refused", ev)
            w.write(b'{"op":"project","host":"phone","path":"."}\n')
            ev = await until(r, "ready", 60)
            check(ev.get("host") == "phone", "back to the phone", ev)
        else:
            print("  (relay checks skipped: test dir not under home)")
        w.write(b'{"op":"quit"}\n')
        await w.drain()
        await asyncio.wait_for(proc.wait(), 30)
        check(proc.returncode == 0, "quit ends the agent", proc.returncode)
    except asyncio.TimeoutError:
        check(False, "socket transport timed out")
    finally:
        if proc.returncode is None:
            proc.kill()


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", default="ws-agent")
    ap.add_argument("--keep", action="store_true", help="keep the test repo")
    ap.add_argument("--socket-only", action="store_true", help="only the transport checks (no model calls)")
    a = ap.parse_args()
    d = Path(tempfile.mkdtemp(prefix="ws-agent-test-"))
    (d / "hello.txt").write_text("hello world\n")
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    (Path.home() / ".cache").mkdir(exist_ok=True)
    sock_dir = Path(tempfile.mkdtemp(prefix="ws-agent-sock-", dir=Path.home() / ".cache"))
    try:
        await socket_checks(a.agent, sock_dir)
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)
    if a.socket_only:
        print(f"\n{ok_count} passed, {fail_count} failed")
        sys.exit(1 if fail_count else 0)
    proc = await asyncio.create_subprocess_exec(
        a.agent, "--project", str(d), "--model", "haiku",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024)
    s = Screen(proc)
    reader = asyncio.create_task(s.read())
    try:
        ev = await s.wait(lambda e: e.get("ev") in ("ready", "error", "exit"), 60)
        check(ev.get("ev") == "ready", "agent ready", ev)

        print("== files (no model calls)")
        await s.send(op="ls", path=".")
        ev = await s.wait(lambda e: e.get("ev") in ("listing", "error"), 10)
        check([x["name"] for x in ev.get("entries", [])] == ["hello.txt"], "ls hides .git", ev)
        await s.send(op="read", path="hello.txt")
        f = await s.wait(lambda e: e.get("ev") in ("file", "error"), 10)
        check(f.get("text") == "hello world\n", "read", f)
        await s.send(op="write", path="hello.txt", text="hello world\n", base_hash=f["hash"])
        ev = await s.wait(lambda e: e.get("ev") in ("saved", "error", "conflict"), 10)
        check(ev.get("ev") == "saved", "write with the right base hash", ev)
        await s.send(op="write", path="hello.txt", text="clobber\n", base_hash="stale")
        ev = await s.wait(lambda e: e.get("ev") in ("saved", "error", "conflict"), 10)
        check(ev.get("ev") == "conflict" and (d / "hello.txt").read_text() == "hello world\n",
              "write with a stale hash → conflict, file kept", ev)
        for bad in ("../outside.txt", "/etc/passwd"):
            await s.send(op="read", path=bad)
            ev = await s.wait(lambda e: e.get("ev") in ("file", "error"), 10)
            check(ev.get("ev") == "error" and "outside the project" in ev.get("message", ""),
                  f"read {bad} refused", ev)

        print("== Drop: denied edit leaves the file untouched")
        edit = "Use the Edit tool to change the word 'world' to 'Nix' in hello.txt. Do nothing else."
        asks, seen, end = await turn(s, edit, lambda ev: False)
        ea = [x for x in asks if x["tool"] in ("Edit", "Write", "MultiEdit")]
        check(bool(ea), "Claude asked before editing", [x["tool"] for x in asks])
        if ea:
            dd = ea[0].get("diff") or {}
            check("Nix" in (dd.get("after") or "") and "+hello Nix" in dd.get("unified", ""),
                  "ask carries the diff (before/after + unified)", dd)
        check((d / "hello.txt").read_text() == "hello world\n", "file unchanged after Drop")
        check(any(e.get("ev") == "delta" for e in seen), "reply streamed (delta events)")

        print("== Keep: allowed edit is applied")
        asks, seen, end = await turn(s, edit, lambda ev: True)
        check((d / "hello.txt").read_text() == "hello Nix\n", "file changed after Keep",
              repr((d / "hello.txt").read_text()))

        print("== denied shell command does not run")
        asks, seen, end = await turn(
            s, "Run exactly this shell command with the Bash tool: echo hi > made.txt", lambda ev: False)
        check(any(x["tool"] == "Bash" for x in asks), "asked before running Bash", [x["tool"] for x in asks])
        check(not (d / "made.txt").exists(), "made.txt not created")

        print("== interrupt")
        await s.send(op="prompt", text="Write the numbers from 1 to 400, one per line, no code, no tools.")
        await s.wait(lambda e: e.get("ev") == "delta", 60)
        await s.send(op="interrupt")
        ev = await s.wait(lambda e: e.get("ev") == "status" and e.get("busy") is False, 30)
        check(True, f"stopped after interrupt (result: {ev.get('result')})")

        print("== sessions")
        await s.send(op="sessions")
        ev = await s.wait(lambda e: e.get("ev") in ("sessions", "error"), 15)
        check(len(ev.get("sessions", [])) >= 1, "session listed", ev)
        costs = [e.get("cost_usd") or 0 for e in s.log if e.get("ev") == "status"]
        print(f"   model cost reported: ${sum(costs):.4f}")
    except asyncio.TimeoutError:
        check(False, "timed out waiting for the agent", s.log[-3:])
    finally:
        try:
            await s.send(op="quit")
        except ConnectionError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), 20)
        except asyncio.TimeoutError:
            proc.kill()
        reader.cancel()
        errs = [e for e in s.log if e.get("ev") == "error"
                and "outside the project" not in e.get("message", "")]   # those are tested above
        if errs:
            print("agent errors:", *errs, sep="\n  ")
        if a.keep:
            print("test repo:", d)
        else:
            shutil.rmtree(d, ignore_errors=True)
    print(f"\n{ok_count} passed, {fail_count} failed")
    sys.exit(1 if fail_count else 0)


if __name__ == "__main__":
    asyncio.run(main())
