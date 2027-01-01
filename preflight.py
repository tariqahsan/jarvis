"""Checks the live system end to end. "Done" means this passes.

Usage:  python preflight.py [http://127.0.0.1:4700]      (the server must be running)

Makes one model call. Plays no sound. Its test note is removed again at the end.
"""
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from build import ROOT, read_graph

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:4700").rstrip("/")
MODEL_TIMEOUT = 900
CODE = "4817"
NOTE = f"Preflight test zebra cupboard code is {CODE}"
QUESTION = "What is the zebra cupboard code in the preflight test?"
BROWSERS = [Path(os.environ.get(var, "")) / tail
            for tail in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe")
            for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]

results = []


def check(name, test):
    """Run one check; test returns a detail line, or raises with the reason it failed."""
    started = time.perf_counter()
    try:
        detail, passed = test(), True
    except Exception as error:
        detail, passed = str(error) or type(error).__name__, False
    results.append(passed)
    print(f"{'✓' if passed else '✗'} {name} ({time.perf_counter() - started:.1f}s)"
          + (f": {detail}" if detail else ""), flush=True)
    return passed


def need(condition, problem):
    if not condition:
        raise AssertionError(problem)


def http(path, body=None, method=None, timeout=20, base=BASE, headers=()):
    """Return (status, text). An error status is a result here, not an exception."""
    request = urllib.request.Request(
        base + path, None if body is None else json.dumps(body).encode("utf-8"),
        {"Content-Type": "application/json", **dict(headers)}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except urllib.error.URLError as error:
        raise ConnectionError(f"no answer from {base} ({error.reason})") from None


def call(path, body, method=None, timeout=20):
    status, text = http(path, body, method, timeout)
    try:
        data = json.loads(text)
    except ValueError:
        data = {}
    need(status == 200, data.get("error") or f"HTTP {status}; restart server.py if it is an old version")
    return data


# ---------------------------------------------------------------- a tiny browser driver

class Tab:
    """Just enough of Chrome's debugging protocol, over a standard-library WebSocket."""

    def __init__(self, url):
        parts = urllib.parse.urlsplit(url)
        self.sock = socket.create_connection((parts.hostname, parts.port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {parts.path} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        self.stream = self.sock.makefile("rb")
        need(b"101" in self.stream.readline(), "the browser refused the connection")
        while self.stream.readline().strip():
            pass
        self.count = 0

    def _receive(self):
        message = b""
        while True:
            first, second = self.stream.read(2)
            size = second & 127
            if size == 126:
                size = struct.unpack(">H", self.stream.read(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", self.stream.read(8))[0]
            data = self.stream.read(size)
            if first & 15 in (0, 1):
                message += data
                if first & 128:
                    return json.loads(message)

    def send(self, method, **params):
        self.count += 1
        data = json.dumps({"id": self.count, "method": method, "params": params}).encode()
        mask = os.urandom(4)
        size = bytes([128 | len(data)]) if len(data) < 126 else bytes([254]) + struct.pack(">H", len(data))
        self.sock.sendall(b"\x81" + size + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))
        while True:
            reply = self._receive()
            if reply.get("id") == self.count:
                return reply.get("result", {})

    def run(self, script):
        result = self.send("Runtime.evaluate", expression=script, awaitPromise=True, returnByValue=True)
        need("exceptionDetails" not in result, "the page raised an error: " + str(
            result.get("exceptionDetails", {}).get("exception", {}).get("description", ""))[:200])
        return result.get("result", {}).get("value")


def lines_spoken(tab, query):
    """Load the page, click, have it speak, and count what reaches the speech engine."""
    tab.send("Page.navigate", url=f"{BASE}/{query}")
    deadline = time.time() + 30
    while time.time() < deadline:
        time.sleep(0.5)
        if tab.run(f"location.search === {json.dumps(query)} && document.readyState === 'complete' "
                   "&& typeof speak === 'function'"):
            break
    else:
        raise AssertionError("the page did not load")
    return tab.run("""(async () => {
        let lines = 0;
        speechSynthesis.speak = () => { lines++; };   // counted, never played
        document.body.click();                        // the greeting
        await new Promise(r => setTimeout(r, 2500));
        speak("Preflight.");                          // an answer
        await new Promise(r => setTimeout(r, 2500));
        return lines;
    })()""")


def muted_tab_is_silent():
    browser = next((path for path in BROWSERS if path.is_file()), None)
    need(browser, "Chrome or Edge was not found")
    profile = tempfile.mkdtemp(prefix="jarvis-preflight-")
    process = subprocess.Popen(
        [str(browser), "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
         "--no-first-run", "--no-default-browser-check", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    tab = None
    try:
        port_file, deadline = Path(profile) / "DevToolsActivePort", time.time() + 30
        while not (port_file.exists() and port_file.read_text().strip()):
            need(time.time() < deadline, "the browser did not start")
            time.sleep(0.3)
        port = port_file.read_text().split()[0]
        pages = json.loads(http("/json", base=f"http://127.0.0.1:{port}")[1])
        tab = Tab(next(p for p in pages if p["type"] == "page")["webSocketDebuggerUrl"])
        muted, normal = lines_spoken(tab, "?mute=1"), lines_spoken(tab, "")
        need(muted == 0, f"{muted} lines were spoken in the muted tab")
        # Without this, a page whose voice is simply broken would pass as silent.
        need(normal > 0, "the normal tab was silent too, so this proves nothing: no local voice?")
        return f"0 lines spoken, against {normal} in a normal tab"
    finally:
        try:
            if tab:
                tab.send("Browser.close")
        except Exception:
            pass
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
        shutil.rmtree(profile, ignore_errors=True)


# ---------------------------------------------------------------- the checks

def main():
    sys.stdout.reconfigure(encoding="utf-8")
    brains = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))["brains"]
    state = {}

    def server_up():
        status, text = http("/")
        need(status == 200 and "<title>Jarvis</title>" in text, f"HTTP {status}, not the Jarvis page")
        return BASE

    def graph_has_nodes():
        _, text = http("/graph-data.js")
        nodes = json.loads(text[text.index("{"):text.rindex("}") + 1])["nodes"]
        need(nodes, "zero nodes; run: python build.py")
        need([n["id"] for n in nodes] == list(range(len(nodes))), "node ids do not match their positions")
        state["before"] = len(nodes)
        return f"{len(nodes)} nodes"

    def models(base_url, entries):
        def test():
            status, text = http("/models", base=base_url.replace("//localhost", "//127.0.0.1"))
            need(status == 200, f"HTTP {status}")
            have = {m["id"] for m in json.loads(text).get("data") or []}
            missing = sorted({e["model"] for e in entries} - have - {h.removesuffix(":latest") for h in have})
            need(not missing, "missing; run: " + " ; ".join(f"ollama pull {m}" for m in missing))
            return ", ".join(sorted({e["model"] for e in entries}))
        return test

    def config_hidden():
        for path in ("/config.json", "/../config.json", "/%2e%2e/config.json", "/..%5cconfig.json", "/viewer/../../config.json"):
            status, text = http(path)
            need("api_key" not in text and "boot_brain" not in text, f"{path} exposes it")
            need(status != 200 or "<title>Jarvis</title>" in text, f"{path} returned HTTP 200")

    def remember_writes():
        data = call("/remember", {"text": NOTE})
        state["note"] = data["node"]
        file = ROOT / data["node"]["path"]
        need(file.is_file() and CODE in file.read_text(encoding="utf-8"), f"no real file at {file}")
        need(read_graph()["nodes"][data["node"]["id"]]["path"] == data["node"]["path"], "not in graph-data.js")
        return data["node"]["path"]

    def chat_answers():
        print("  … asking the brain one question, allow up to a minute", flush=True)
        status, text = http("/chat", {"question": QUESTION}, timeout=MODEL_TIMEOUT)
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        data = state["chat"] = events[-1] if events else {}
        need(status == 200 and not data.get("error"), data.get("error") or f"HTTP {status}")
        need("answer" in data and len(events) > 1, "the reply was not streamed; restart server.py if it is an old version")
        need(" ".join(e["sentence"] for e in events[:-1]) == data["answer"], "the sentences spoken do not add up to the answer")
        need(data.get("answer"), "empty answer")
        need(isinstance(data.get("nodes"), list), "no nodes array")
        need(data.get("brain") in brains, f"unknown brain {data.get('brain')!r}")
        need(data.get("model") == brains[data["brain"]]["model"], f"unexpected model {data.get('model')!r}")
        return f"{data['brain']} / {data['model']}: {data['answer']}"

    def chat_retrieves():
        need("note" in state and "chat" in state, "skipped, an earlier step failed")
        need(state["note"]["id"] in state["chat"]["nodes"], f"note {state['note']['id']} not in {state['chat']['nodes']}")
        need(CODE in state["chat"]["answer"], "the note was found, but the answer does not contain its fact")

    def note_removed():
        need("note" in state, "skipped, no note was written")
        path = state["note"]["path"]
        left = call("/remember", {"path": path}, "DELETE", MODEL_TIMEOUT)["notes"]
        need(not (ROOT / path).exists(), f"the file is still there: {path}")
        need(all(n["path"] != path for n in read_graph()["nodes"]), "still in graph-data.js")
        need(http("/remember", {"path": path}, "DELETE")[0] == 404, "still in the live index")
        return f"back to {left} notes"

    if check("server is up", server_up):
        check("graph has nodes", graph_has_nodes)
    local = {}
    for entry in brains.values():
        if urllib.parse.urlsplit(entry["base_url"]).hostname in ("localhost", "127.0.0.1", "::1"):
            local.setdefault(entry["base_url"].rstrip("/"), []).append(entry)
    for base_url, entries in local.items():
        check("Ollama has every local model on the shelf", models(base_url, entries))
    if results[0]:
        check("config.json is not reachable from the browser", config_hidden)
        check("?mute=1 tab is silent", muted_tab_is_silent)
        try:
            check("/remember writes a real file", remember_writes)
            check("/chat answers, naming its brain and model", chat_answers)
            check("/chat retrieves the new note immediately", chat_retrieves)
        finally:
            check("test note is removed everywhere", note_removed)

    print(f"{sum(results)} pass, {len(results) - sum(results)} fail")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
