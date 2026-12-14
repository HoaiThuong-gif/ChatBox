"""Two independent Chrome profiles against one isolated acceptance server."""

import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
from uuid import uuid4

from run_e2e import write_json
from phase02_support import CSRF
from verify_phase02_browser import child, fetch_json, until
from verify_phase03_browser import LibraryBrowser
from verify_phase10a_final import live_server


@contextmanager
def page(origin, index):
    profile = Path(os.environ["CHATBOX_DATA_DIR"]) / f"profile-{index}"
    chrome = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
    browser = child([str(chrome), "--headless=new", "--disable-gpu", "--disable-background-networking",
                     "--no-first-run", "--remote-debugging-port=0", f"--user-data-dir={profile}", "about:blank"])
    connection = None
    try:
        port = int(until(lambda: (profile / "DevToolsActivePort").read_text()).splitlines()[0])
        target = next(row for row in fetch_json(f"http://127.0.0.1:{port}/json/list") if row["type"] == "page")
        connection = LibraryBrowser(target["webSocketDebuggerUrl"])
        connection.ws.settimeout(150)
        connection.call("Page.enable")
        connection.call("Page.navigate", url=origin)
        until(lambda: connection.js('document.querySelector("#auth-view")?.hidden === false'))
        yield connection
    finally:
        if connection:
            connection.ws.close()
        browser.terminate()
        browser.wait(timeout=15)


def browser_owner(connection, index):
    identity = f"browser-accept-{index}-{uuid4().hex[:6]}"
    password = uuid4().hex
    credentials = json.dumps({"username": identity, "email": identity + "@example.test", "password": password})
    login = json.dumps({"identity": identity, "password": password})
    text = json.dumps(f"Máy chủ BR-42 có RAM {64 + index * 32} GB. Máy chủ BR-42 bảo hành 12 tháng.")
    return connection.js(f"""window.acceptRequest = async (route, method="GET", body=null) => {{
        const headers = {json.dumps(CSRF)};
        if (body && !(body instanceof FormData) && !(body instanceof URLSearchParams)) {{
            headers["Content-Type"]="application/json";
            body=JSON.stringify(body);
        }}
        const r=await fetch(route,{{method,headers,body}});
        if(!r.ok) throw new Error(await r.text());
        return r.status===204?null:r.json();
    }};
    (async()=>{{
        await acceptRequest("/api/auth/register","POST",{credentials});
        await acceptRequest("/api/auth/login","POST",{login});
        const file=new FormData();
        file.append("document",new Blob([{text}]),"Dữ liệu.md");
        const doc=await acceptRequest("/api/documents","POST",file);
        const cid=(await acceptRequest("/api/conversations","POST",{{title:"Browser isolated"}})).id;
        const topic={json.dumps("RAM" if index == 0 else "bảo hành")};
        const rule=await acceptRequest("/api/rules","POST",{{kind:"block_topic",original:"Chặn chủ đề "+topic,value:topic}});
        return {{doc,cid,rule}};
    }})()""")


def run(output):
    with live_server() as origin, ExitStack() as stack:
        pages = [stack.enter_context(page(origin, index)) for index in range(2)]
        owners = [browser_owner(connection, index) for index, connection in enumerate(pages)]
        results = []
        for index, connection in enumerate(pages):
            own, other = owners[index], owners[1 - index]
            until(lambda: connection.js('acceptRequest("/api/search/status").then(x=>x.mode==="hybrid")'), timeout=120)
            reply = connection.js(f"""(async()=>{{
                const url="/api/conversations/{own['cid']}/turns";
                const send=()=>acceptRequest(url,"POST",new URLSearchParams({{
                    question:"Máy chủ BR-42 có bao nhiêu RAM?",mode:"grounded"}}));
                const first=await send();
                const repeat=await send();
                return {{first,repeat,memory:await acceptRequest("/api/memory"),
                    history:await acceptRequest("/api/conversations/{own['cid']}"),
                    foreign: (await fetch("/api/conversations/{other['cid']}")).status,
                    rules: (await acceptRequest("/api/rules")).dynamic,
                    cache: (await acceptRequest("/api/developer/cache?kind=exact")).items}};
            }})()""")
            checks = {"memory": {r["id"] for r in reply["memory"]} == {own["doc"]["memory_id"]},
                      "history": len(reply["history"]["messages"]) >= 4 and reply["foreign"] == 404,
                      "rule": {r["id"] for r in reply["rules"]} == {own["rule"]["id"]},
                      "cache": all(c["conversation_id"] == own["cid"] for c in reply["cache"])}
            if index == 0:
                checks["answer"] = all(r["answer_origin"] == "system" and not r["sources"]
                                       and "64 GB" not in json.dumps(r, ensure_ascii=False)
                                       for r in (reply["first"], reply["repeat"]))
            else:
                checks["answer"] = all("96 GB" in r["answer"] and r["sources"]
                                       and all(s["document_id"] == own["doc"]["id"] for s in r["sources"])
                                       for r in (reply["first"], reply["repeat"]))
                checks["repeat"] = reply["repeat"]["cache_kind"] == "exact"
            results.append({"owner": index, "checks": checks, "response": reply,
                            "status": "PASS" if all(checks.values()) else "FAIL"})
        connection = pages[1]
        own = owners[1]
        doc_id, cid = own["doc"]["id"], own["cid"]
        replaced = connection.js(f"""(async()=>{{
            const f=new FormData();
            f.append("document",new Blob(["Máy chủ BR-42 có RAM 112 GB. Máy chủ BR-42 bảo hành 12 tháng."]),
                     "Dữ liệu.md");
            return acceptRequest("/api/documents/{doc_id}","PUT",f);
        }})()""")
        until(lambda: connection.js('acceptRequest("/api/search/status").then(x=>x.mode==="hybrid")'), timeout=120)
        updates = connection.js(f"""(async()=>{{
            const ask=()=>acceptRequest("/api/conversations/{cid}/turns","POST",new URLSearchParams({{
                 question:"Máy chủ BR-42 có bao nhiêu RAM?",mode:"grounded"}}));
            const revision=await ask();
            await acceptRequest("/api/documents/{doc_id}","DELETE");
            const deleted=await ask();
            return {{revision,deleted,memory:await acceptRequest("/api/memory")}};
        }})()""")
        checks = {"replacement": replaced["id"] == doc_id and replaced["revision"] == own["doc"]["revision"] + 1,
                  "updated_fact": "112 GB" in updates["revision"]["answer"] and "96 GB" not in updates["revision"]["answer"],
                  "updated_citation": bool(updates["revision"]["sources"]) and all(
                      s["document_id"] == doc_id and s["document_revision"] == replaced["revision"]
                      for s in updates["revision"]["sources"]),
                  "revision_invalidates_cache": updates["revision"]["cache_kind"] is None,
                  "deleted_refusal": updates["deleted"]["answer_origin"] == "insufficient"
                  and not updates["deleted"]["sources"] and "112 GB" not in updates["deleted"]["answer"]
                  and "96 GB" not in updates["deleted"]["answer"],
                  "deleted_memory": not updates["memory"]}
        results.append({"demo": "browser_replace_delete_chat", "checks": checks, "response": updates,
                        "status": "PASS" if all(checks.values()) else "FAIL"})
        write_json(output, results)
    return all(r["status"] == "PASS" for r in results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    raise SystemExit(0 if run(parser.parse_args().output) else 1)
