"""Open the real Inspector in Chromium against an isolated instance."""

import argparse
import json
import os
from pathlib import Path
import socket
import sys
from uuid import uuid4

from phase02_support import ROOT, isolated_data
from verify_phase02_browser import child, fetch_json, until
from verify_phase03_browser import LibraryBrowser


def main(executable, output):
    tests = []

    def check(name, expected, actual):
        tests.append({"name": name, "expected": expected, "actual": actual,
                      "status": "PASS" if expected == actual else "FAIL"})

    with isolated_data(CHATBOX_SECURE_COOKIE="0", CHATBOX_DEVELOPER_INSPECTOR="1") as root:
        fixture = root / "inspector-example.md"
        fixture.write_text("# Inspector browser\nSynthetic browser evidence.", encoding="utf-8")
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
            target = next(page for page in fetch_json(f"http://127.0.0.1:{devtools_port}/json/list") if page["type"] == "page")
            connection = LibraryBrowser(target["webSocketDebuggerUrl"])
            connection.dialog_messages = []
            connection.call("Page.enable")
            connection.call("Page.navigate", url=origin)
            until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))
            stage = "signup and upload"
            connection.click("#auth-switch")
            password = uuid4().hex
            for field, value in (("name", "inspect-browser"), ("email", "inspect-browser@example.test"),
                                 ("password", password), ("confirm", password)):
                if not connection.type_into(f"#auth-{field}", value):
                    raise RuntimeError("Could not type into registration")
            connection.click("#auth-submit")
            until(lambda: connection.js('!document.querySelector("#open-memory").disabled'))
            connection.click("#open-memory")
            until(lambda: connection.js('!document.querySelector("#developer-inspector").hidden'))
            connection.attach_file("#library-file", fixture)
            connection.click("#document-library-form button")
            until(lambda: connection.js('document.querySelector("#document-library").textContent.includes("inspector-example.md")'))
            stage = "overview and document data"
            connection.click("#developer-inspector summary")
            until(lambda: connection.js('document.querySelector("#developer-results").textContent.includes("memory_items")'))
            check("developer panel is in Memory and overview counts document", [True, True],
                  connection.js("""[document.querySelector("#developer-inspector").closest("#memory-view") !== null,
                    JSON.parse(document.querySelector("#developer-results pre").textContent).physical.documents === 1]"""))
            connection.click("#developer-dataset")
            connection.key("ArrowDown", code="ArrowDown", virtual_key=40)
            connection.key("Enter", code="Enter", virtual_key=13)
            until(lambda: connection.js('document.querySelector("#developer-results button")?.textContent.includes("inspector-example.md")'))
            connection.type_into("#developer-query", "inspector-example")
            connection.click("#developer-filter button")
            until(lambda: connection.js('document.querySelector("#developer-results button")?.textContent.includes("inspector-example.md")'))
            connection.click("#developer-results button")
            until(lambda: connection.js('document.querySelector("#developer-detail").textContent.includes("Synthetic browser evidence.")'))
            check("developer filters and opens actual extracted text without storage paths", True, connection.js(
                'JSON.parse(document.querySelector("#developer-detail").textContent).original_url.startsWith("/api/attachments/")'
            ))
            stage = "logout clears Inspector"
            connection.click("#logout")
            until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))
            check("logout clears inspector data", [True, ""],
                  connection.js('[document.querySelector("#developer-inspector").hidden,document.querySelector("#developer-detail").textContent]'))
        except (OSError, RuntimeError, TimeoutError) as error:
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
    parser.add_argument("--output", type=Path, default=ROOT / "PHASE_04_05_BROWSER_RESULTS.json")
    arguments = parser.parse_args()
    raise SystemExit(0 if main(arguments.browser, arguments.output) else 1)
