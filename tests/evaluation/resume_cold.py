"""Cold and warm general QA after natural model expiry. Never unload shared models."""
import sys
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4
import httpx
from final_benchmark import live_server, CSRF, account, conversation, host_snapshot, stamp, GENERAL, latest, write_json

def loaded():
    return httpx.get('http://127.0.0.1:11434/api/ps',timeout=5).json()['models']

if __name__=="__main__":
    out=Path(sys.argv[1])
    record={"started":stamp(),"initial_models":loaded(),"measurements":[]}
    write_json(out,record)
    start=monotonic()
    while loaded() and monotonic()-start<360:
        sleep(5)
    with live_server() as origin, httpx.Client(base_url=origin,headers=CSRF,timeout=150) as client:
        account(client,"cold-"+uuid4().hex[:10],uuid4().hex)
        for i in range(2):
            cid=conversation(client,"Cold comparison")
            row=dict(before=host_snapshot(),models=loaded(),at=stamp())
            start=monotonic()
            result=client.post(f"/api/conversations/{cid}/turns",data={"mode":"normal","question":GENERAL})
            row.update(seconds=monotonic()-start,http=result.status_code,response=result.json(),
                       after=host_snapshot(),after_models=loaded(),trace=latest(client,cid))
            record["measurements"].append(row)
            write_json(out,record)
            print(len(row["models"]),row["seconds"],row["response"].get("answer"),flush=True)
