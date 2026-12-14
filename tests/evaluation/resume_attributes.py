"""Independent negative attribute and order controls, live selected vs unscoped QA."""
import sys
from pathlib import Path
from uuid import uuid4
from resume_diagnostic import account, conversation, isolated_client, observe, upload, wait_ready, write_json
from app.services.evidence_facts import requested_fact_attributes, identifier_keys, attributes_for


def test(client, name, body, question, selected, expected=None):
    account(client, "scope-"+uuid4().hex[:10],uuid4().hex)
    docs=[upload(client,filename,text.encode()) for filename,text in body]
    ready=wait_ready(client)
    rows=[]
    for i in range(3):
        row=dict(question=question,selected=selected,expected=expected,
                 typed=sorted(requested_fact_attributes(question)),attributes=sorted(attributes_for(question)),
                 identifiers=sorted(identifier_keys(question)))
        cid=conversation(client,name)
        turn=observe(client,cid,row,docs[selected]["id"] if selected is not None else None)
        response=turn["response"]
        answer=response.get("answer","")
        sources=response.get("sources",[])
        fresh=turn["http"]==200 and not response.get("cache_kind")
        if expected=="conflict":
            correct=all(code in answer for code in ("AL-613","AL-815")) and len({s["document_id"] for s in sources})==2 and any(
                f["status"]=="conflict" for f in (response.get("evidence") or {}).get("findings",[]))
        elif expected:
            correct=expected in answer and bool(sources) and all(s["document_id"]==docs[selected]["id"]
                         and expected in (s.get("quote") or "") for s in sources)
        else:
            correct=response.get("answer_origin")=="insufficient" and not sources
        row.update(turn=turn,fresh=fresh,passed=fresh and correct)
        rows.append(row)
    return dict(documents=body,ready=ready,rows=rows)


if __name__=="__main__":
    output=Path(sys.argv[1])
    if output.exists():
        raise ValueError("Use a fresh result")
    receipt="Trạm Lam Sơn có mã biên nhận AL-613."
    records=[("bien-nhan.md",receipt+" Trạm Lam Sơn có mã hồ sơ HS-371.")]
    conflict=[("bien-nhan.md",receipt),("other.md",receipt.replace("613","815"))]
    q="Mã thiết bị tại Trạm Lam Sơn là gì?"
    code="Mã biên nhận Trạm Lam Sơn là gì?"
    out={}
    with isolated_client() as client:
        for name,args in {
            "selected":(records,q,0), "grounded":(records,q,None),
            "neutral_filename":([("data.md",records[0][1])],q,0),
            "new_entity":([("data.md","Trạm Bách Tùng có mã biên nhận QN-932. Trạm Bách Tùng có mã hồ sơ HL-475.")],
                          "Mã thiết bị tại Trạm Bách Tùng là gì?",0),
            "both":(conflict,code,None,"conflict"),"reverse":(conflict[::-1],code,None,"conflict"),
            "selected_first":(conflict,code,0,"AL-613"),"selected_second":(conflict,code,1,"AL-815")}.items():
            out[name]=test(client,name,*args)
            print(name,[r["passed"] for r in out[name]["rows"]],flush=True)
            write_json(output,out)
