"""Chrome UI lifecycle, cache, rules and exact inspector evidence in a disposable server."""
import json
import os
from pathlib import Path
import sys
import traceback
from uuid import uuid4

from final_browser_owners import page, live_server, until, write_json


def run(c, rows, index):
    c.dialog_messages = []
    c.confirmation = True
    c.call("Emulation.setDeviceMetricsOverride", width=1500, height=980, deviceScaleFactor=1, mobile=False)
    def wait(js, timeout=30):
        return until(lambda: c.js(js), timeout=timeout)
    def click(selector):
        wait(f'!document.querySelector("{selector}")?.disabled && !!document.querySelector("{selector}")?.offsetWidth')
        c.click(selector)
    def enter(selector, value):
        c.js(f'document.querySelector("{selector}").value={json.dumps(value)}')
    def ready():
        wait('fetch("/api/search/status").then(r=>r.json()).then(d=>d.mode==="hybrid" && d.total_chunks>0 && d.total_chunks===d.indexed_chunks)',120)
        wait('fetch("/api/memory").then(r=>r.json()).then(items=>items.length && items.every(i=>i.metadata && i.index_status==="ready"))',120)
    def chat():
        click(".conversation-item")
        wait('!document.querySelector("#question").disabled && !document.querySelector("#chat-view").hidden')
        enter("#answer-mode","grounded")
    def ask(name, question):
        n = c.js('document.querySelectorAll(".message--assistant").length')
        enter("#question",question)
        click("#send-button")
        wait(f'document.querySelectorAll(".message--assistant").length>{n}',180)
        rows[name] = c.js("""(()=>{let a=[...document.querySelectorAll('.message--assistant')].at(-1);
            return {answer:a.querySelector('p').textContent, rendered:a.textContent,
            cache:a.querySelector('.answer-cache')?.textContent||null,
            citations:[...a.querySelectorAll('details.source:not(.evidence)')].map(s=>s.textContent)}})()""")
        print(index,name,rows[name]["answer"][:120],flush=True)

    handle = "flow-"+uuid4().hex[:10]
    pw = uuid4().hex
    click("#auth-switch")
    for field,value in [("name",handle),("email",handle+"@example.test"),("password",pw),("confirm",pw)]:
        enter("#auth-"+field,value)
    click("#auth-submit")
    click("#logout")
    wait('!document.querySelector("#auth-view").hidden')
    enter("#auth-name",handle)
    enter("#auth-password",pw)
    click("#auth-submit")
    wait('!!document.querySelector(".conversation-item")')
    click("#open-memory")
    path = Path(os.environ["CHATBOX_DATA_DIR"])/f"ui-{index}"/"Dữ liệu.md"
    path.parent.mkdir()
    ram = 64+32*index
    def content(value):
        return f"Máy chủ NL-741 có RAM {value} GB.\n\nMáy chủ NL-741 có bảo hành 17 tháng."
    path.write_text(content(ram),encoding="utf8")
    c.attach_file("#library-file",path)
    click("#document-library-form button")
    wait('document.querySelector("#document-library-status").textContent.includes("Đã tải")',90)
    ready()
    rows["library"] = c.js('document.querySelector("#document-library").textContent')
    rows["memory"] = c.js('document.querySelector("#memory-list").textContent')
    click("#developer-inspector summary")
    wait('document.querySelector("#developer-results pre")?.textContent.includes("memory_items")')
    def dataset(kind):
        enter("#developer-dataset",kind)
        c.js('document.querySelector("#developer-dataset").dispatchEvent(new Event("change"))')
        wait('!!document.querySelector("#developer-results button")')
        click("#developer-results button")
    dataset("documents")
    rows["document"] = wait('document.querySelector("#developer-detail").textContent.includes("NL-741") && document.querySelector("#developer-detail").textContent')
    chat()
    q = "Máy chủ NL-741 có bao nhiêu RAM?"
    ask("first",q)
    click("#open-memory")
    if not c.js('document.querySelector("#developer-inspector").open'):
        click("#developer-inspector summary")
    wait('!document.querySelector("#developer-dataset").disabled')
    dataset("turns")
    wait('!!document.querySelector(".evidence-trace-table tbody tr")')
    rows["ranking"] = c.js("""(()=>{let root=document.querySelector('#developer-detail');
        let backend=JSON.parse(root.querySelector(':scope > details > pre').textContent);
        let rows=[...root.querySelectorAll('.evidence-trace-table tbody tr')].map(tr=>{
            tr.querySelector('button').click();
            let scores=Object.fromEntries([...root.querySelectorAll('dt')].map(dt=>[dt.textContent,dt.nextElementSibling?.textContent]));
            return {cells:[...tr.cells].map(x=>[x.textContent,x.title]),scores}});
        return {backend,rows}})()""")
    chat()
    ask("repeat",q)
    ask("paraphrase","Cho biết "+q)
    click("#open-rules")
    wait('!document.querySelector("#rules-view").hidden')
    enter("#rule-topic","RAM" if not index else "bảo hành")
    click("#rule-save")
    wait('document.querySelector("#dynamic-rules").textContent.includes("Đang bật")')
    rows["active"] = c.js('document.querySelector("#dynamic-rules").textContent')
    chat()
    ask("protected",q)
    ask("warranty","Thời gian bảo hành của NL-741 là bao lâu?")
    ask("partial","Cho biết RAM và thời gian bảo hành của NL-741.")
    rows["history"] = c.js('document.querySelector("#messages").textContent')
    click("#open-rules")
    click("#dynamic-rules .actions button:nth-child(2)")
    wait('document.querySelector("#dynamic-rules").textContent.includes("Đã tắt")')
    chat()
    ask("disabled",q)
    click("#open-memory")
    wait('!document.querySelector("#memory-view").hidden && !document.querySelector("#open-memory").disabled && !!document.querySelector("#document-library input[type=file]")')
    rows["before_replace"] = c.js('document.querySelector("#document-library").textContent')
    path.write_text(content(ram+8),encoding="utf8")
    c.attach_file("#document-library input[type=file]",path)
    rows["confirmations"] = list(c.dialog_messages)
    wait('document.querySelector("#document-library").textContent.includes("Bản 2")',90)
    ready()
    chat()
    ask("updated",q)
    click("#open-memory")
    wait('!document.querySelector("#memory-view").hidden && !document.querySelector("#open-memory").disabled')
    click("#document-library li button:last-child")
    wait('document.querySelector("#document-library-status").textContent.includes("Đã xóa")')
    chat()
    ask("deleted",q)
    rows["complete"]=True
    old, new = f"{ram} GB", f"{ram+8} GB"
    rows["checks"] = {
        "owner": old in rows["first"]["answer"] and bool(rows["first"]["citations"]),
        "exact": "Exact cache" in (rows["repeat"]["cache"] or ""),
        "semantic": "Semantic cache" in (rows["paraphrase"]["cache"] or ""),
        "protected": (old in rows["protected"]["answer"]) == bool(index),
        "warranty": ("17 tháng" in rows["warranty"]["answer"]) == (index == 0),
        "partial": (old if index else "17 tháng") in rows["partial"]["answer"]
                   and ("17 tháng" if index else old) not in rows["partial"]["rendered"],
        "disabled": old in rows["disabled"]["answer"] and not rows["disabled"]["cache"],
        "updated": new in rows["updated"]["answer"] and old not in rows["updated"]["rendered"]
                   and any("Bản 2" in src for src in rows["updated"]["citations"]),
        "deleted": not rows["deleted"]["citations"] and not rows["deleted"]["cache"]
                   and all(value not in rows["deleted"]["rendered"] for value in (old,new))
                   and "Không đủ" in rows["deleted"]["answer"],
    }


if __name__ == "__main__":
    from contextlib import ExitStack
    result = []
    with live_server() as origin, ExitStack() as stack:
        for idx in range(2):
            connection = stack.enter_context(page(origin, idx))
            row = {}
            result.append(row)
            try:
                run(connection,row,idx)
            except Exception:
                row["error"]=traceback.format_exc()
                print(row["error"],flush=True)
                row["view"]=connection.js("document.body.innerText.slice(-1600)")
            write_json(Path(sys.argv[1]),result)
    raise SystemExit(0 if all(row.get("complete") and all(row["checks"].values()) for row in result) else 1)
