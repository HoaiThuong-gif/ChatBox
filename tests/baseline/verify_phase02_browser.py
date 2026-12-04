"""Optional Chromium smoke test over real loopback HTTP and an isolated profile."""

import argparse
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from time import monotonic, sleep
from urllib.request import urlopen
from uuid import uuid4

import websocket

from phase02_support import isolated_data


def until(probe, timeout=12):
    end = monotonic() + timeout
    while monotonic() < end:
        try:
            result = probe()
            if result:
                return result
        except (OSError, ValueError):
            pass
        sleep(0.15)
    raise TimeoutError("Browser smoke condition timed out")


class DevTools:
    def __init__(self, address):
        self.ws = websocket.create_connection(address, timeout=10, suppress_origin=True)
        self.sequence = 0

    def call(self, method, **params):
        self.sequence += 1
        self.ws.send(json.dumps({"id": self.sequence, "method": method, "params": params}))
        while True:
            response = json.loads(self.ws.recv())
            if response.get("id") == self.sequence:
                if "error" in response:
                    raise RuntimeError(method)
                return response["result"]

    def js(self, expression):
        response = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in response:
            raise RuntimeError("Browser script failed")
        return response["result"].get("value")

    def click(self, selector):
        x, y = self.js(f"""(() => {{
            const target = document.querySelector({json.dumps(selector)});
            target.scrollIntoView({{block: "nearest"}});
            const bounds = target.getBoundingClientRect();
            return [bounds.x + bounds.width / 2, bounds.y + bounds.height / 2];
        }})()""")
        self.call("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
        self.call("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)

    def key(self, key, *, modifiers=0, code="", virtual_key=0, text=""):
        options = {"key": key, "code": code, "windowsVirtualKeyCode": virtual_key, "modifiers": modifiers}
        self.call("Input.dispatchKeyEvent", type="keyDown", text=text, **options)
        self.call("Input.dispatchKeyEvent", type="keyUp", **options)

    def type_into(self, selector, value, *, replace=False):
        self.click(selector)
        if not self.js(f"document.activeElement === document.querySelector({json.dumps(selector)})"):
            return False
        if replace:
            self.key("a", modifiers=2, code="KeyA", virtual_key=65)
        for character in value:
            self.key(character, text=character)
        return self.js(f"document.querySelector({json.dumps(selector)}).value === {json.dumps(value)}")

    def active_id(self):
        return self.js("document.activeElement.id")


def fetch_json(url):
    with urlopen(url, timeout=2) as response:
        return json.load(response)


def child(args):
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def main(browser, output):
    records = []

    def record(name, wanted, observed):
        records.append({"name": name, "expected": wanted, "actual": observed,
                        "status": "PASS" if wanted == observed else "FAIL"})

    with isolated_data(CHATBOX_SECURE_COOKIE="0") as root:
        with socket.socket() as port_probe:
            port_probe.bind(("127.0.0.1", 0))
            http_port = port_probe.getsockname()[1]
        site = f"http://127.0.0.1:{http_port}"
        server = child([sys.executable, "-B", "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                        "--port", str(http_port)])
        chrome = None
        devtools = None
        stage = "local ASGI server"
        try:
            until(lambda: fetch_json(site + "/api/version"))
            profile = root / "browser-profile"
            stage = "Chromium DevTools port"
            chrome = child([str(browser), "--headless=new", "--disable-gpu", "--disable-background-networking",
                            "--no-first-run", "--remote-debugging-port=0", f"--user-data-dir={profile}",
                            "about:blank"])
            port = int(until(lambda: (profile / "DevToolsActivePort").read_text(encoding="utf-8")).splitlines()[0])
            pages = until(lambda: fetch_json(f"http://127.0.0.1:{port}/json/list"))
            devtools = DevTools(next(page["webSocketDebuggerUrl"] for page in pages if page["type"] == "page"))
            stage = "login view"
            devtools.call("Page.navigate", url=site)
            until(lambda: devtools.js('document.querySelector("#auth-view")?.hidden === false'))

            def wait_account(handle):
                until(lambda: devtools.js(f'document.querySelector("#account-name")?.textContent === {json.dumps(handle)}'))
                until(lambda: devtools.js('!document.querySelector(".workspace").hidden && '
                                         'document.querySelectorAll("#conversation-list button").length > 0'))

            def registration_fields():
                return devtools.js("""["auth-email", "auth-confirm"].map(id => {
                    const input = document.getElementById(id);
                    input.scrollIntoView({block: "nearest"});
                    const rect = input.getBoundingClientRect();
                    return {
                        disabled: input.disabled, readOnly: input.readOnly, hidden: input.closest("label").hidden,
                        required: input.required, pointerEvents: getComputedStyle(input).pointerEvents,
                        hit: document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2)?.id === id,
                    };
                })""")

            def register(handle, *, check_form=False):
                password = uuid4().hex
                devtools.click("#auth-switch")
                if check_form:
                    enabled = {"disabled": False, "readOnly": False, "hidden": False,
                               "required": True, "pointerEvents": "auto", "hit": True}
                    record("registration field state after click", [enabled] * 2, registration_fields())
                    devtools.click("#auth-name")
                    order = [devtools.active_id()]
                    for _ in range(3):
                        devtools.key("Tab", code="Tab", virtual_key=9)
                        order.append(devtools.active_id())
                    record("registration keyboard tab order",
                           ["auth-name", "auth-email", "auth-password", "auth-confirm"], order)
                    devtools.click("#auth-switch")
                    record("login hides and disables registration-only fields", True, devtools.js(
                        '["auth-email","auth-confirm"].every(id => {'
                        'const f=document.getElementById(id); return f.disabled && !f.required && f.closest("label").hidden;})'
                    ))
                    devtools.click("#auth-name")
                    devtools.key("Tab", code="Tab", virtual_key=9)
                    record("login Tab skips registration-only fields", "auth-password", devtools.active_id())
                    devtools.click("#auth-switch")
                    record("returning to registration restores editable fields", [enabled] * 2, registration_fields())
                for selector, value in {
                    "#auth-name": handle, "#auth-email": handle + "@example.test",
                    "#auth-password": password, "#auth-confirm": password + "x" if check_form else password,
                }.items():
                    record(f"{handle} can click and type in {selector}", True, devtools.type_into(selector, value))
                if any(row["status"] == "FAIL" for row in records):
                    return None
                if check_form:
                    devtools.click("#auth-submit")
                    with sqlite3.connect(root / "chatbox.sqlite3") as db:
                        created = db.execute("SELECT count(*) FROM users WHERE username=?", (handle,)).fetchone()[0]
                    record("password mismatch stays in registration and creates no account", [True, 0],
                           [devtools.js('document.querySelector("#auth-error").textContent.includes("không khớp") '
                                        '&& document.querySelector(".workspace").hidden'), created])
                    record("correcting confirm password with real keyboard", True,
                           devtools.type_into("#auth-confirm", password, replace=True))
                devtools.click("#auth-submit")
                wait_account(handle)
                record(f"{handle} registration succeeds through the UI", True, True)
                return password

            stage = "registration and initial account"
            password = register("browser-a", check_form=True)
            if password is None:
                raise RuntimeError("Registration regression detected")
            devtools.js('''(async () => {
                const result = await fetch("/api/conversations", {
                    method: "POST", headers: {"Content-Type": "application/json", "X-ChatBox-Request": "1"},
                    body: JSON.stringify({title: "Browser synthetic account A"})
                });
                return result.ok;
            })()''')
            devtools.call("Page.reload")
            stage = "reload after creating conversation"
            until(lambda: devtools.js('document.querySelector("#conversation-list")?.textContent.includes("Browser synthetic account A")'))
            record("browser reload restores account and history", True,
                   devtools.js('document.querySelector("#account-name").textContent === "browser-a"'))
            devtools.click("#logout")
            stage = "logout and account switch"
            until(lambda: devtools.js('document.querySelector("#auth-view")?.hidden === false'))
            record("registered account email and password accept keyboard input",
                   [True, True], [devtools.type_into("#auth-name", "browser-a@example.test"),
                                  devtools.type_into("#auth-password", password)])
            devtools.click("#auth-submit")
            wait_account("browser-a")
            record("separate login with the registered account succeeds", True, True)
            devtools.click("#logout")
            until(lambda: devtools.js('document.querySelector("#auth-view")?.hidden === false'))
            register("browser-b")
            record("browser account switch discards previous state", True,
                   devtools.js('!document.body.textContent.includes("Browser synthetic account A")'))
            record("browser stores no token in script-readable storage", True,
                   devtools.js('localStorage.length === 0 && sessionStorage.length === 0 && !document.cookie.includes("chatbox_session")'))
            stage = "expired browser session"
            with sqlite3.connect(root / "chatbox.sqlite3") as db:
                db.execute("""UPDATE sessions SET expires_at=unixepoch()-1
                    WHERE user_id=(SELECT id FROM users WHERE username=?)""", ("browser-b",))
            devtools.click("#new-conversation")
            until(lambda: devtools.js('document.querySelector("#auth-view")?.hidden === false'))
            record("browser returns to login after expiry", True,
                   devtools.js('document.querySelector(".workspace").hidden && !document.querySelector("#account-name").textContent'))
        except (TimeoutError, OSError, RuntimeError) as error:
            records.append({"name": "browser smoke completion", "expected": True, "actual": False,
                            "status": "BLOCKED" if stage in {"local ASGI server", "Chromium DevTools port"} else "FAIL",
                            "reason": type(error).__name__, "stage": stage})
        finally:
            if devtools:
                devtools.ws.close()
            if chrome:
                chrome.terminate()
                chrome.wait(timeout=10)
            server.terminate()
            server.wait(timeout=10)
    output.write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(records, flush=True)
    return all(row["status"] == "PASS" for row in records)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", type=Path, default=Path(os.environ.get("ProgramFiles", "C:/Program Files"))
                        / "Google/Chrome/Application/chrome.exe")
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    raise SystemExit(0 if main(options.browser, options.output) else 1)
