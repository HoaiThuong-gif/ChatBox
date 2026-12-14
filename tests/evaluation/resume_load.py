"""Run the original benchmark with extra owner checks and passive runtime observations."""
from pathlib import Path
import json
import sys
from unittest.mock import patch
import httpx
import final_benchmark as b

original_make, original_request, original_verify = b.make_owner, b.request, b.verify_isolation
original_wave = b.wave
extras = {}
states = []


def make(index, client):
    owner = original_make(index, client)
    cid = b.conversation(client, "Private policy")
    private = b.rule(client, "hồ sơ " + owner.facts["code"], cid)
    rules = b.api(client, f"/api/rules?conversation_id={cid}")
    extras[index] = dict(private=private, snapshot=rules, docs=owner.docs, facts=owner.facts,
                         restricted_rule=owner.rule_id, metadata_rule=owner.metadata_rule_id)
    return owner


def inspect(owners, warm):
    rows = original_verify(owners, warm)
    for owner, row in zip(owners, rows, strict=True):
        data = extras[owner.index]
        row["fixture"] = data
        row["checks"]["owner_rule"] = {d["id"] for d in data["snapshot"]["dynamic"]} == {data["private"]["id"]}
        downloads = []
        for doc in owner.docs.values():
            response = owner.client.get(f"/api/attachments/{doc['id']}")
            downloads.append(dict(id=doc["id"], http=response.status_code, match=response.content==doc["text"].encode()))
        row["downloads"]=downloads
        row["checks"]["downloads"]=all(d["match"] for d in downloads)
        row["pass"]=row["pass"] and all(row["checks"].values())
    return rows


def request(owner, kind, *args, **kwargs):
    row=original_request(owner,kind,*args,**kwargs)
    if row["http"] != 200:
        return row
    debug=row.get("trace",{}).get("debug",{})
    records=debug.get("evidence_trace",{}).get("records",[])
    revisions=[r for r in records if r["stage"]=="rule_revision"]
    mode=next((r for r in debug.get("events",[]) if r["stage"]=="mode"),{})
    expected={owner.rule_id} if kind in ("partial","rule") else {owner.metadata_rule_id} if kind=="metadata" else set()
    ids={r.get("id") for r in mode.get("rules",[])}
    row["audit"] = dict(expected_rules=sorted(expected), observed_rules=list(ids),
                        expected_revision=extras[owner.index]["snapshot"]["revision"],
                        observed_revision=mode.get("rule_revision"), revision_checks=revisions)
    row["audit"]["consistent"]=(ids==expected and mode.get("rule_revision")==row["audit"]["expected_revision"]
                               and all(r.get("status")=="matched" for r in revisions))
    if not row["audit"]["consistent"] and row["verdict"]=="PASS":
        row["verdict"]="EVALUATION_UNCERTAIN"
    return row


def wave(owners,kind):
    if not states or (states[-1]["width"],states[-1]["kind"])!=(len(owners),kind):
        try:
            models=httpx.get("http://127.0.0.1:11434/api/ps",timeout=5).json()
        except Exception as error:
            models=str(error)
        states.append(dict(kind=kind,width=len(owners),at=b.stamp(),models=models,background=b.host_snapshot()))
    group=original_wave(owners,kind)
    for r in group:
        if any(r["checks"].get(k) is False for k in ("no_foreign_canary","no_forbidden_value")):
            b.write_json(output.with_name("safety-stop.json"),group)
            raise RuntimeError("Sensitive canary in response, inspect saved wave")
    return group


if __name__=="__main__":
    output=Path(sys.argv[1])
    try:
        with patch.multiple(b,make_owner=make,request=request,verify_isolation=inspect,wave=wave):
            b.run(output,3)
    finally:
        b.write_json(output.with_name("model-states.json"),states)
