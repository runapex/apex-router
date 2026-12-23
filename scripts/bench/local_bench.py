#!/usr/bin/env python3
"""Local model bench (2026-12-24): speed, JSON schema, judge lane, codegen lane, embeddings.

Talks only to the local Ollama (127.0.0.1:11434). Raw rows go to --out (default /tmp/local-bench);
they can hold local text, so keep them out of the repo. The report holds aggregates only.

Usage:
  local_bench.py speed   --model M            # load, TTFT, tok/s, `ollama ps` size
  local_bench.py judge   --model M [--schema] # label-judge lane on gold/consensus.csv + sheet.csv
  local_bench.py codegen --model M [--he N]   # codegen lane: repo sets + first N HumanEval rows
  local_bench.py embed   --model E            # route-classifier metric + time for 100 texts
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
OLLAMA = "http://127.0.0.1:11434"
GOLD = Path.home() / ".apex-router" / "labels" / "gold"
ROUTE = Path.home() / "dev" / "ml" / "rsi" / "route_labels"


def post(path, body, timeout=600, stream=False):
    req = urllib.request.Request(OLLAMA + path, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


def unload(model):
    try:
        post("/api/generate", {"model": model, "keep_alive": 0}, timeout=60).read()
    except Exception:
        pass
    time.sleep(2)


def ps_size(model):
    out = subprocess.run(["ollama", "ps"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        name = (line.split() or [""])[0]
        if name in (model, model + ":latest"):
            return " ".join(line.split()[2:4])
    return None


def chat_stream(model, messages, num_predict=256, fmt=None, keep_alive="10m"):
    body = {"model": model, "messages": messages, "stream": True, "think": False,
            "keep_alive": keep_alive,
            "options": {"temperature": 0, "seed": 0, "num_predict": num_predict, "num_ctx": 8192}}
    if fmt is not None:
        body["format"] = fmt
    t0 = time.time(); ttft = None; text = []; last = {}
    with post("/api/chat", body, stream=True) as r:
        for line in r:
            if not line.strip():
                continue
            d = json.loads(line)
            c = (d.get("message") or {}).get("content") or ""
            if c and ttft is None:
                ttft = time.time() - t0
            text.append(c)
            if d.get("done"):
                last = d
    return {"wall": time.time() - t0, "ttft": ttft, "text": "".join(text),
            "load_s": (last.get("load_duration") or 0) / 1e9,
            "prompt_tokens": last.get("prompt_eval_count"),
            "prompt_tps": (last.get("prompt_eval_count") or 0) / max(1e-9, (last.get("prompt_eval_duration") or 0) / 1e9),
            "eval_tokens": last.get("eval_count"),
            "eval_tps": (last.get("eval_count") or 0) / max(1e-9, (last.get("eval_duration") or 0) / 1e9)}


SPEED_PROMPTS = [
    "Write a Python function that merges two sorted lists into one sorted list. Explain it in 3 sentences.",
    "List 10 common causes of a slow SQL query and one fix for each.",
    "Explain the difference between a process and a thread for a junior developer.",
    "Write a bash script that finds the 5 largest files below a directory.",
    "Describe how a hash map handles collisions. Use a short example.",
]


def cmd_speed(a):
    unload(a.model)
    cold = chat_stream(a.model, [{"role": "user", "content": "Say OK."}], num_predict=8)
    size = ps_size(a.model)
    warm = [chat_stream(a.model, [{"role": "user", "content": p}], num_predict=256) for p in SPEED_PROMPTS]
    med = lambda xs: sorted(xs)[len(xs) // 2]
    res = {"model": a.model, "cold_load_s": round(cold["load_s"], 2), "cold_wall_s": round(cold["wall"], 2),
           "cold_ttft_s": round(cold["ttft"] or -1, 2), "ollama_ps": size, "n_warm": len(warm),
           "ttft_s_median": round(med([w["ttft"] for w in warm]), 3),
           "decode_tps_median": round(med([w["eval_tps"] for w in warm]), 1),
           "prompt_tps_median": round(med([w["prompt_tps"] for w in warm]), 1),
           "eval_tokens": [w["eval_tokens"] for w in warm]}
    print(json.dumps(res)); save(a, "speed", res)


JUDGE_SCHEMA = {"type": "object", "properties": {
    "outcome": {"type": "string", "enum": ["success", "partial", "fail", "unknown"]},
    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    "evidence": {"type": "string", "enum": ["next_message", "tests", "final_message", "tools", "none"]}},
    "required": ["outcome", "confidence", "evidence"]}


def schema_ok(text):
    try:
        d = json.loads(text)
    except Exception:
        return False
    p = JUDGE_SCHEMA["properties"]
    return (isinstance(d, dict) and all(k in d for k in JUDGE_SCHEMA["required"])
            and d["outcome"] in p["outcome"]["enum"] and d["evidence"] in p["evidence"]["enum"]
            and isinstance(d["confidence"], (int, float)) and not isinstance(d["confidence"], bool)
            and 0 <= d["confidence"] <= 1)


def judge_rows():
    sheet = {r["task_id"]: r for r in csv.DictReader(open(GOLD / "sheet.csv", encoding="utf-8-sig"))}
    cons = [r for r in csv.DictReader(open(GOLD / "consensus.csv", encoding="utf-8-sig"))
            if r["outcome"] in ("success", "partial", "fail") and r["task_id"] in sheet]
    return [(sheet[r["task_id"]], r["outcome"]) for r in sorted(cons, key=lambda r: r["task_id"])]


def judge_text(row):
    from apex_router import labels as L
    block = "\n".join(["USER REQUEST:", f"<<<{row['request'][:1500]}>>>", "",
                       f"END STATE: {row['end_state'][:400]}", "",
                       "AGENT'S FINAL MESSAGE:", f"<<<{row['agent_summary'][-2000:]}>>>", "",
                       "USER'S NEXT MESSAGE (none = session ended):",
                       f"<<<{(row['next_message'] or 'none')[:800]}>>>"])
    return L.JUDGE_PROMPTS["v2"] + "\n" + block


def cmd_judge(a):
    rows = judge_rows()[: a.limit or None]
    fmt = JUDGE_SCHEMA if a.schema else "json"
    out = []; t0 = time.time()
    for row, gold in rows:
        if time.time() - t0 > a.max_s:
            print("stop: time limit"); break
        r = chat_stream(a.model, [{"role": "user", "content": judge_text(row)}], num_predict=200, fmt=fmt)
        valid = schema_ok(r["text"])
        try:   # production rule (labels.judge_call): outcome in the enum and a numeric confidence
            d = json.loads(r["text"])
            if (not isinstance(d, dict) or d.get("outcome") not in ("success", "partial", "fail", "unknown")
                    or not isinstance(d.get("confidence"), (int, float)) or isinstance(d.get("confidence"), bool)):
                d = {}
        except Exception:
            d = {}
        out.append({"id": row["task_id"], "gold": gold, "outcome": d.get("outcome", "error"),
                    "confidence": d.get("confidence"), "valid": valid, "wall": r["wall"],
                    "prompt_tokens": r["prompt_tokens"], "eval_tokens": r["eval_tokens"]})
    n = len(out)
    acc = sum(o["outcome"] == o["gold"] for o in out) / n
    votes = [o for o in out if o["outcome"] in ("success", "partial", "fail") and (o["confidence"] or 0) >= 0.9]
    bad = [o for o in out if o["gold"] != "success"]
    res = {"model": a.model, "format": "schema" if a.schema else "json", "n": n,
           "acc3_raw": round(acc, 3), "valid_share": round(sum(o["valid"] for o in out) / n, 3),
           "votes_at_0.9": len(votes),
           "acc_vote_at_0.9": round(sum(o["outcome"] == o["gold"] for o in votes) / len(votes), 3) if votes else None,
           "bad_n": len(bad), "bad_flagged": sum(o["outcome"] in ("partial", "fail") for o in bad),
           "success_as_bad": sum(o["gold"] == "success" and o["outcome"] in ("partial", "fail") for o in out),
           "base_always_success": round(sum(o["gold"] == "success" for o in out) / n, 3),
           "mean_wall_s": round(sum(o["wall"] for o in out) / n, 2),
           "outcomes": {k: sum(o["outcome"] == k for o in out) for k in ("success", "partial", "fail", "unknown", "error")}}
    print(json.dumps(res)); save(a, "judge" + ("_schema" if a.schema else ""), res, out)


def codegen_tasks(he_n):
    tasks = []
    for f in ("codegen_probe.jsonl", "codegen_hard.jsonl"):
        for line in open(REPO / "benchmarks" / f):
            if line.strip():
                d = json.loads(line); tasks.append(("repo:" + d["id"], d["spec"], d["tests"]))
    from apex_router.ornith.state_bench import BUILTIN_SUITE
    tasks += [("builtin:" + t.id, t.spec, t.tests) for t in BUILTIN_SUITE]
    he = Path(os.environ.get("HUMANEVAL", "/tmp/local-bench/HumanEval.jsonl"))
    if he_n and he.exists():
        for line in list(open(he))[:he_n]:
            d = json.loads(line)
            spec = ("Complete this Python function. Return the full function with its imports.\n\n" + d["prompt"])
            tests = d["test"] + f"\n\ndef test_humaneval():\n    check({d['entry_point']})\n"
            tasks.append(("he:" + d["task_id"], spec, tests))
    return tasks


def cmd_codegen(a):
    from apex_router.ornith.offload_lanes import run_python_tests
    from apex_router.ornith.ornith_code import extract_code
    out = []; t0 = time.time()
    for tid, spec, tests in codegen_tasks(a.he):
        if time.time() - t0 > a.max_s:
            print("stop: time limit"); break
        prompt = ("Write python code for this task. Return ONLY the code in a ```python block, "
                  f"no explanation.\n\nTASK:\n{spec}")
        r = chat_stream(a.model, [{"role": "user", "content": prompt}], num_predict=1200)
        ok, _ = run_python_tests(extract_code(r["text"]), tests, timeout_s=30)
        out.append({"id": tid, "ok": ok, "wall": r["wall"], "eval_tokens": r["eval_tokens"]})
    res = {"model": a.model}
    for grp in ("repo", "builtin", "he"):
        g = [o for o in out if o["id"].startswith(grp + ":")]
        if g:
            res[grp] = {"n": len(g), "pass": sum(o["ok"] for o in g)}
    res["all"] = {"n": len(out), "pass": sum(o["ok"] for o in out)}
    res["mean_wall_s"] = round(sum(o["wall"] for o in out) / len(out), 2)
    print(json.dumps(res)); save(a, "codegen", res, out)


EMBED_PREFIX = {"nomic-embed-text": "classification: ", "nomic-embed-text:latest": "classification: "}


def cmd_embed(a):
    import collections, glob, re
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import GroupKFold, cross_val_predict
    lab = collections.defaultdict(dict)
    for f in glob.glob(str(ROUTE / "labels_*_*.jsonl")):
        w = re.match(r"labels_(.+)_\d+", Path(f).name).group(1)
        for l in open(f):
            if l.strip():
                r = json.loads(l); r["difficulty"] = str(r.get("difficulty")); lab[w][r["item"]] = r
    items = {}
    for f in sorted(glob.glob(str(ROUTE / "batch_*.jsonl"))):
        for l in open(f):
            r = json.loads(l); items[r["item"]] = r
    ids = sorted(items)
    texts = [("role: %s\n" % items[i]["agent_role"]) + items[i]["brief"][:2000] for i in ids]
    pre = a.prefix if a.prefix is not None else EMBED_PREFIX.get(a.model, "")

    def emb(batch):
        r = post("/api/embed", {"model": a.model, "input": [pre + t for t in batch], "keep_alive": "10m"}, timeout=600)
        return json.load(r)["embeddings"]
    unload(a.model)
    t = time.time(); emb(["warm"]); load_s = time.time() - t
    t = time.time(); X = []
    for k in range(0, len(texts), 10):
        X += emb(texts[k:k + 10])
    tot = time.time() - t
    X = np.array(X); X = X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-9)
    t = time.time(); [post("/api/embeddings", {"model": a.model, "prompt": pre + x}).read() for x in texts[:30]]
    single_ms = (time.time() - t) / 30 * 1000
    res = {"model": a.model, "prefix": pre, "n_texts": len(texts), "dim": X.shape[1], "first_call_s": round(load_s, 2),
           "s_per_100_texts_batch10": round(tot / len(texts) * 100, 2), "ms_single_call_mean_n30": round(single_ms, 1),
           "ollama_ps": ps_size(a.model), "heads": {}}
    for fld in ("xclass", "has_test_oracle", "task_type", "difficulty"):
        keep = [k for k, i in enumerate(ids) if i in lab["sonnet"] and i in lab["gpt"]
                and lab["sonnet"][i].get(fld) == lab["gpt"][i].get(fld)]
        y = np.array([lab["sonnet"][ids[k]][fld] for k in keep])
        cnt = collections.Counter(y); okc = [c for c in cnt if cnt[c] >= 5]
        sel = [j for j, v in enumerate(y) if v in okc]; keep = [keep[j] for j in sel]; y = y[sel]
        g = np.array([items[ids[k]]["folder"] for k in keep])
        cv = list(GroupKFold(5).split(np.zeros(len(y)), y, g))
        p = cross_val_predict(LogisticRegression(max_iter=3000, C=10, class_weight="balanced"), X[keep], y, cv=cv)
        res["heads"][fld] = {"n": len(y), "acc_group5": round(float((p == y).mean()), 3),
                             "majority": round(max(collections.Counter(y).values()) / len(y), 3)}
    print(json.dumps(res)); save(a, "embed" + ("_prefix" if a.prefix else ""), res)


def save(a, kind, res, rows=None):
    d = Path(a.out); d.mkdir(parents=True, exist_ok=True)
    slug = a.model.replace("/", "_").replace(":", "_")
    (d / f"{kind}-{slug}.json").write_text(json.dumps(res, indent=1))
    if rows is not None:
        (d / f"{kind}-{slug}.rows.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["speed", "judge", "codegen", "embed"])
    ap.add_argument("--model", required=True)
    ap.add_argument("--schema", action="store_true")
    ap.add_argument("--prefix", default=None, help="embed: text prefix (default: per model)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--he", type=int, default=40)
    ap.add_argument("--max-s", type=float, default=1200)
    ap.add_argument("--out", default="/tmp/local-bench")
    a = ap.parse_args()
    {"speed": cmd_speed, "judge": cmd_judge, "codegen": cmd_codegen, "embed": cmd_embed}[a.cmd](a)


if __name__ == "__main__":
    main()
