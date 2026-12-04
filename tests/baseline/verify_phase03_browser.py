"""Exercise the document library with Chromium, an ephemeral profile and real files."""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from uuid import uuid4

from phase02_support import ROOT, isolated_data
from verify_phase02_browser import DevTools, child, fetch_json, until
from verify_phase03 import V1, V2


class LibraryBrowser(DevTools):
    confirmation = None
    dialog_messages = None

    def call(self, method, **params):
        self.sequence += 1
        request_id = self.sequence
        self.ws.send(json.dumps({"id": request_id, "method": method, "params": params}))
        while True:
            response = json.loads(self.ws.recv())
            if response.get("method") == "Page.javascriptDialogOpening":
                self.dialog_messages.append(response["params"]["message"])
                self.sequence += 1
                self.ws.send(json.dumps({"id": self.sequence, "method": "Page.handleJavaScriptDialog",
                                         "params": {"accept": self.confirmation is True}}))
            if response.get("id") == request_id:
                if "error" in response:
                    raise RuntimeError(method)
                return response["result"]

    def attach_file(self, selector, path):
        root = self.call("DOM.getDocument")["root"]["nodeId"]
        node = self.call("DOM.querySelector", nodeId=root, selector=selector)["nodeId"]
        self.call("DOM.setFileInputFiles", nodeId=node, files=[str(path)])


def main(executable, output):
    tests = []

    def check(name, expected, actual):
        tests.append({"name": name, "expected": expected, "actual": actual,
                      "status": "PASS" if expected == actual else "FAIL"})

    with isolated_data(CHATBOX_SECURE_COOKIE="0") as root:
        paths = []
        for folder, name, data in (("v1", "hoc-bong.md", V1), ("v2", "hoc-bong.md", V2),
                                   ("invalid", "invalid.pdf", b"not a PDF")):
            path = root / folder / name
            path.parent.mkdir()
            path.write_bytes(data)
            paths.append(path)
        first, second, invalid = paths
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        server = child([sys.executable, "-B", "-m", "uvicorn", "app.main:app",
                        "--host", "127.0.0.1", "--port", str(port)])
        browser = connection = None
        stage = "startup"
        try:
            until(lambda: fetch_json(origin + "/api/version"))
            profile = root / "browser"
            browser = child([str(executable), "--headless=new", "--disable-gpu", "--disable-background-networking",
                             "--no-first-run", "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"])
            devtools_port = int(until(lambda: (profile / "DevToolsActivePort").read_text(encoding="utf-8")).splitlines()[0])
            page = next(page for page in fetch_json(f"http://127.0.0.1:{devtools_port}/json/list") if page["type"] == "page")
            connection = LibraryBrowser(page["webSocketDebuggerUrl"])
            connection.dialog_messages = []
            connection.call("Page.enable")
            connection.call("Page.navigate", url=origin)
            until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))

            def register(username):
                password = uuid4().hex
                connection.click("#auth-switch")
                for field, value in (("name", username), ("email", username + "@example.test"),
                                     ("password", password), ("confirm", password)):
                    if not connection.type_into(f"#auth-{field}", value):
                        raise RuntimeError(f"Could not type into {field}")
                connection.click("#auth-submit")
                until(lambda: connection.js('!document.querySelector("#open-memory").disabled'))
                return password

            def library_contains(text):
                return connection.js(f'document.querySelector("#document-library").textContent.includes({json.dumps(text)})')

            def library_status(text):
                return connection.js(f'document.querySelector("#document-library-status").textContent.includes({json.dumps(text)})')

            def select_upload(path):
                connection.attach_file("#library-file", path)
                connection.click("#document-library-form button")

            stage = "registration"
            password = register("library-a")
            check("registration", "library-a", connection.js('document.querySelector("#account-name").textContent'))
            connection.click("#open-memory")
            until(lambda: connection.js('!document.querySelector("#document-library-form button").disabled'))
            stage = "upload and duplicate"
            select_upload(first)
            until(lambda: library_status("Đã tải"))
            check("upload shows current revision", True, library_contains("Bản 1"))
            select_upload(first)
            until(lambda: library_status("Nội dung đã có"))
            check("duplicate leaves one document", 1, connection.js('document.querySelector("#document-library").children.length'))
            stage = "same-name replacement"
            select_upload(second)
            until(lambda: connection.js('Boolean(document.querySelector("#document-name-conflict select"))'))
            check("name conflict does not automatically select a document", "",
                  connection.js('document.querySelector("#document-name-conflict select").value'))
            connection.click("#document-name-conflict select")
            connection.key("ArrowDown", code="ArrowDown", virtual_key=40)
            connection.key("Enter", code="Enter", virtual_key=13)
            connection.confirmation = True
            connection.click("#document-name-conflict button")
            until(lambda: library_status("lên bản 2"), timeout=60)
            check("replacement shows revision 2 and refreshes Memory", [True, True], [
                library_contains("Bản 2"), connection.js('document.querySelector("#memory-detail").textContent.includes("Bản 2")'),
            ])
            stage = "failed replacement"
            connection.attach_file("#document-library input[type=file]", invalid)
            until(lambda: connection.js('!document.querySelector("#document-library button").disabled'))
            until(lambda: connection.js('!document.querySelector("#document-library-status").textContent.includes("Đang")'))
            check("invalid PDF reports failure and keeps known revision", [True, True],
                  [library_status("PDF"), library_contains("Bản 2")])
            stage = "delete confirmation"
            connection.confirmation = False
            connection.click("#document-library li button:last-child")
            check("cancelling deletion retains existing document", True, library_contains("Bản 2"))
            connection.confirmation = True
            connection.click("#document-library li button:last-child")
            until(lambda: library_status("Đã xóa"))
            check("confirmed deletion clears library and Memory", [False, True], [
                library_contains("hoc-bong.md"), connection.js('document.querySelector("#memory-list").textContent.includes("chưa có")'),
            ])
            check("destructive confirmation wording", True, any(
                "đồng thời xóa kiến thức" in text for text in connection.dialog_messages
            ))
            stage = "auth regression and account switch"
            connection.click("#logout")
            until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))
            connection.type_into("#auth-name", "library-a")
            connection.type_into("#auth-password", password)
            connection.click("#auth-submit")
            until(lambda: connection.js('document.querySelector("#account-name")?.textContent === "library-a"'))
            connection.click("#logout")
            until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))
            register("library-b")
            connection.click("#open-memory")
            until(lambda: connection.js('!document.querySelector("#memory-view").hidden'))
            check("logout, sign in and different account", ["library-b", False], [
                connection.js('document.querySelector("#account-name").textContent'), library_contains("hoc-bong.md"),
            ])
        except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired) as error:
            tests.append({"name": stage, "expected": "completed", "actual": type(error).__name__,
                          "status": "BLOCKED" if stage == "startup" else "FAIL"})
        finally:
            if connection:
                connection.ws.close()
            if browser:
                browser.terminate()
                browser.wait(timeout=10)
            server.terminate()
            server.wait(timeout=10)
    output.write_text(json.dumps(tests, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(tests, flush=True)
    return all(test["status"] == "PASS" for test in tests)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", type=Path, default=Path(os.environ.get("ProgramFiles", "C:/Program Files"))
                        / "Google/Chrome/Application/chrome.exe")
    parser.add_argument("--output", type=Path, default=ROOT / "PHASE_03_BROWSER_RESULTS.json")
    arguments = parser.parse_args()
    raise SystemExit(0 if main(arguments.browser, arguments.output) else 1)
