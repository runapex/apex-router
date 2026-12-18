#!/usr/bin/env python3
"""Train a small local classifier of sub-agent briefs and export its weights as JSON.

Why: a bench on 300 labelled briefs (nomic-embed-text embedding + logistic regression, 5 folds grouped by folder)
gave accuracy 0.89 for xclass, 0.95 for the test oracle and 0.80 for the task type, at 46 ms for one embedding.
This script makes the weights. A later TypeScript job reads the file and does the same arithmetic.

Text rule (the reader must copy it exactly):
  text = "role: <agent>\\n" + the first 2000 characters of the brief
  embedding e = Ollama /api/embeddings, model nomic-embed-text, prompt = "classification: " + text
  for each head: scores = W . e + b ; the class with the highest score wins (W has one row for each class)

Heads: xclass, has_test_oracle, task_type. One multinomial logistic regression for each head, numpy only.
The file ~/.apex-router/route_classifier/model.json holds the weights and numbers. It holds NO text of a brief.

Two training sets, tested on the 300 consensus items (reference = sonnet and gpt agree), grouped by folder:
  (a) the consensus labels only, grouped cross-validation (5 folds);
  (b) the weak labels (labels/job_outcomes.jsonl) of the jobs that are not in the 300, tested on the 300.
For each head the better set is kept (a tie keeps (a)). A weak job whose embedding is a near-copy
(cosine >= 0.98) of a reference item is dropped from (b), so (b) is not tested on its own copies.

Usage:
  python3 scripts/train_route_classifier.py                 # embed (cache), train, compare, write model.json
  python3 scripts/train_route_classifier.py --predict "<brief text>" [--agent worker]
  python3 scripts/train_route_classifier.py --labels-dir DIR --out-dir DIR --ollama-url URL
TF-IDF fallback (optional key "tfidf" of model.json): one shared vocabulary of single tokens and one logistic head
for each target, trained on the consensus items. Token rule: lower case, maximal runs of [a-z0-9_] of 2 to 24
characters, no run of 8 or more hex characters, in 3 or more briefs, 4000 tokens at most. Weighting: sublinear tf,
smooth idf, L2 length 1. The reader uses it only when the embedding call gives no result.
The embedding cache (route_classifier/embeddings.npz) is keyed by the SHA-256 of the text; it holds no text.
"""
from __future__ import annotations

import argparse
import collections
import datetime
import glob
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
APEX = os.environ.get("APEX_ROUTER_HOME", f"{HOME}/.apex-router")
OUT_DIR = f"{APEX}/route_classifier"
LABELS_DIR = f"{HOME}/dev/ml/rsi/route_labels"
OLLAMA_URL = "http://127.0.0.1:11434/api/embeddings"
EMBED_MODEL = "nomic-embed-text"
PROMPT_PREFIX = "classification: "
TEXT_MAX = 2000
TEXT_RULE = 'text = "role: " + <agent> + "\\n" + first 2000 characters of the brief; prompt = prompt_prefix + text'
VERSION = 1
HEADS = ("xclass", "has_test_oracle", "task_type")
MIN_CLASS = 5        # a class with fewer items than this is not a class of the head (same rule as the bench)
FOLDS = 5
C_REG = 10.0         # regularisation, as in the bench (sklearn C=10); balanced class weights
NEAR_DUP = 0.98
KEEP_ALIVE = "24h"   # Ollama keeps the embedding model loaded for 24 h (the default unloads it after 5 minutes)
# TF-IDF fallback (used by the reader when the embedding call gives no result). Single tokens only, no brief text.
TOKEN_RUN = re.compile(r"[a-z0-9_]+")   # a maximal run; a run of 2 to 24 characters is a token
TOKEN_MIN, TOKEN_MAX = 2, 24
HEX_RUN = re.compile(r"[0-9a-f]{8,}")  # a token of 8 or more hexadecimal characters (hash, id) is dropped
MIN_DF = 3                              # a token must be in 3 or more briefs
MAX_TOKENS = 4000                       # the tokens with the highest document frequency


# ---------------------------------------------------------------- text and embeddings
def make_text(agent: str, brief: str) -> str:
    return f"role: {agent}\n" + brief[:TEXT_MAX]


def text_key(text: str) -> str:
    return hashlib.sha256((PROMPT_PREFIX + text).encode("utf-8")).hexdigest()


LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def is_local_url(url: str) -> bool:
    """True only for http://<loopback host>[:port][/path] with no user info. A prefix test is not enough:
    http://127.0.0.1.evil.example and http://127.0.0.1@evil.example are remote hosts."""
    try:
        u = urllib.parse.urlsplit(url)
        return u.scheme == "http" and u.hostname in LOCAL_HOSTS and u.username is None and u.password is None
    except ValueError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could send a brief to a host that is not local: refuse every redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _open(req, timeout):
    # no proxy from the environment: a loopback request must go to the loopback host itself
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open(req, timeout=timeout)


def ollama_embed(text: str, url: str = OLLAMA_URL, model: str = EMBED_MODEL, timeout: float = 120.0) -> list:
    """The embedding of one text. The text is a brief: it goes only to a loopback URL (xval waf6)."""
    if not is_local_url(url):
        raise ValueError("the embedding URL must be http on 127.0.0.1, localhost or ::1: a brief must not leave this machine")
    body = json.dumps({"model": model, "prompt": PROMPT_PREFIX + text, "keep_alive": KEEP_ALIVE}).encode()
    req = urllib.request.Request(url, data=body, headers={"content-type": "application/json"})
    last = None
    for _ in range(3):
        try:
            with _open(req, timeout) as r:
                v = json.load(r)["embedding"]
            if v:
                return v
        except Exception as e:  # noqa: BLE001 - retry, then raise a clear error
            last = e
    raise RuntimeError(f"Ollama embedding failed at {url}: {type(last).__name__}. Is Ollama running with {model}?")


def load_cache(path: str) -> dict:
    import numpy as np
    if not os.path.exists(path):
        return {}
    with np.load(path, allow_pickle=False) as z:
        return {str(k): v for k, v in zip(z["keys"], z["vecs"])}


def save_cache(path: str, cache: dict) -> None:
    import numpy as np
    keys = sorted(cache)
    tmp = f"{path}.tmp{os.getpid()}"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        np.savez(f, keys=np.array(keys), vecs=np.array([cache[k] for k in keys], dtype=np.float32))
    os.replace(tmp, path)


def embed_all(texts: list, cache_path: str, embed=ollama_embed) -> "np.ndarray":
    import numpy as np
    cache = load_cache(cache_path)
    new = 0
    for t in texts:
        k = text_key(t)
        if k not in cache:
            cache[k] = np.asarray(embed(t), dtype=np.float32)
            new += 1
            if new % 200 == 0:
                save_cache(cache_path, cache)
    if new:
        save_cache(cache_path, cache)
    print(f"embeddings: {len(texts)} texts, {new} new, cache {cache_path}", file=sys.stderr)
    return np.stack([cache[text_key(t)] for t in texts]).astype(np.float64)


# ---------------------------------------------------------------- TF-IDF (numpy only)
def tokenize(text: str) -> list:
    """Lower case; maximal runs of [a-z0-9_]; keep runs of 2 to 24 characters that are not 8+ hex characters.
    The TypeScript reader (lib/routeclassifier.ts tfidfTokens) copies this rule exactly."""
    out = []
    for t in TOKEN_RUN.findall(text.lower()):
        if TOKEN_MIN <= len(t) <= TOKEN_MAX and not HEX_RUN.fullmatch(t):
            out.append(t)
    return out


def fit_vocab(texts: list, min_df: int = MIN_DF, max_tokens: int = MAX_TOKENS):
    """Tokens in min_df or more texts; the max_tokens tokens with the highest document frequency (tie: sorted).
    Returns (tokens sorted, idf) with smooth idf = ln((1 + n) / (1 + df)) + 1."""
    import math
    import numpy as np
    df = collections.Counter()
    for t in texts:
        df.update(set(tokenize(t)))
    keep = [w for w, c in df.items() if c >= min_df]
    keep = sorted(sorted(keep), key=lambda w: -df[w])[:max_tokens]
    tokens = sorted(keep)
    n = len(texts)
    idf = np.array([math.log((1 + n) / (1 + df[w])) + 1.0 for w in tokens], dtype=np.float64)
    return tokens, idf


def tfidf_matrix(texts: list, tokens: list, idf):
    """Rows: sublinear tf (1 + ln count) times idf, then L2 length 1 (a row with no token stays zero)."""
    import numpy as np
    col = {w: i for i, w in enumerate(tokens)}
    X = np.zeros((len(texts), len(tokens)), dtype=np.float64)
    for r, t in enumerate(texts):
        cnt = collections.Counter(w for w in tokenize(t) if w in col)
        for w, c in cnt.items():
            X[r, col[w]] = (1.0 + np.log(c)) * idf[col[w]]
        nrm = np.linalg.norm(X[r])
        if nrm > 0:
            X[r] /= nrm
    return X


def tfidf_cv(texts, y, groups, classes):
    """Grouped CV (the same folds as the embedding heads). The vocabulary is fit on the training part only."""
    import numpy as np
    folds = np.array(group_folds(list(groups)))
    ok = 0
    for f in range(FOLDS):
        te, tr = folds == f, folds != f
        if not te.any():
            continue
        ttr = [t for t, m in zip(texts, tr) if m]
        ytr = [v for v, m in zip(y, tr) if m]
        tokens, idf = fit_vocab(ttr)
        if not tokens:
            continue
        cl = class_names(ytr, 1)
        W, b = fit_logreg(tfidf_matrix(ttr, tokens, idf), ytr, cl, standardize=False)
        Xte = tfidf_matrix([t for t, m in zip(texts, te) if m], tokens, idf)
        pred = [cl[i] for i in predict_scores(W, b, Xte).argmax(axis=1)]
        ok += sum(p == t for p, t in zip(pred, np.array(y)[te]))
    return ok / len(y)


def predict_tfidf(model: dict, text: str) -> dict:
    """Classes from the "tfidf" part of model.json for one text (make_text form). Returns {head: class}."""
    import numpy as np
    tf = model["tfidf"]
    x = tfidf_matrix([text], tf["tokens"], np.asarray(tf["idf"], dtype=np.float64))[0]
    out = {}
    for h, head in tf["heads"].items():
        s = np.asarray(head["W"], dtype=np.float64) @ x + np.asarray(head["b"], dtype=np.float64)
        out[h] = head["classes"][int(np.argmax(s))]
    return out


# ---------------------------------------------------------------- data
def read_jsonl(path: str) -> list:
    out = []
    for line in open(path, encoding="utf-8"):
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def load_reference(labels_dir: str) -> list:
    """The 300 items: dicts item, agent, folder, text, labels (a head label only where sonnet and gpt agree)."""
    items = {}
    for f in sorted(glob.glob(os.path.join(labels_dir, "batch_*.jsonl"))):
        for r in read_jsonl(f):
            items[r["item"]] = r
    lab = collections.defaultdict(dict)
    for f in glob.glob(os.path.join(labels_dir, "labels_*_*.jsonl")):
        who = re.match(r"labels_(.+)_\d+", os.path.basename(f)).group(1)
        for r in read_jsonl(f):
            lab[who][r["item"]] = r
    ref = []
    for i in sorted(items):
        it = items[i]
        labels = {}
        for h in HEADS:
            a, b = lab["sonnet"].get(i, {}).get(h), lab["gpt"].get(i, {}).get(h)
            if a is not None and a == b:
                labels[h] = str(a)
        ref.append({"item": i, "agent": it["agent_role"], "folder": it["folder"],
                    "text": make_text(it["agent_role"], it["brief"]), "labels": labels})
    return ref


def load_weak(labels_dir: str, exclude_jobs: set, apex: str = APEX) -> list:
    rows = read_jsonl(f"{apex}/labels/job_outcomes.jsonl")
    seen, out = set(), []
    for r in rows:
        j = r.get("job")
        if not j or j in exclude_jobs or j in seen:
            continue
        seen.add(j)
        meta = None
        for p in (f"{apex}/pi-jobs/{j}/meta.json", f"{apex}/pi-jobs-archive/{j}/meta.json"):
            if os.path.exists(p):
                try:
                    meta = json.load(open(p, encoding="utf-8"))
                except ValueError:
                    meta = None
                break
        if not meta or not str(meta.get("task") or "").strip():
            continue
        agent = meta.get("agent") or r.get("agent") or "worker"
        labels = {h: str(r[h]) for h in HEADS if r.get(h) is not None}
        out.append({"job": j, "agent": agent, "text": make_text(agent, str(meta["task"])), "labels": labels})
    return sorted(out, key=lambda x: x["job"])


# ---------------------------------------------------------------- multinomial logistic regression (numpy)
def softmax(z):
    import numpy as np
    z = z - z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=1, keepdims=True)


def fit_logreg(X, y, classes, c_reg: float = C_REG, iters: int = 400, lr: float = 0.05, standardize: bool = True):
    """Returns W (k x d) and b (k) for RAW features. Inside: standardise (optional), balanced weights, L2, Adam (full batch).
    TF-IDF rows already have length 1: they are not standardised (as sklearn LogisticRegression on TfidfVectorizer)."""
    import numpy as np
    n, d = X.shape
    k = len(classes)
    idx = {c: i for i, c in enumerate(classes)}
    t = np.array([idx[v] for v in y])
    mu = X.mean(axis=0) if standardize else np.zeros(d)
    sd = X.std(axis=0) + 1e-6 if standardize else np.ones(d)
    Z = (X - mu) / sd
    cnt = np.bincount(t, minlength=k).astype(float)
    cw = np.where(cnt > 0, n / (k * np.maximum(cnt, 1)), 0.0)
    sw = cw[t]
    sw = sw / sw.mean()
    Y = np.zeros((n, k))
    Y[np.arange(n), t] = 1.0
    W = np.zeros((k, d))
    b = np.zeros(k)
    m = [np.zeros_like(W), np.zeros_like(b)]
    v = [np.zeros_like(W), np.zeros_like(b)]
    lam = 1.0 / (c_reg * n)
    for s in range(1, iters + 1):
        P = softmax(Z @ W.T + b)
        G = (P - Y) * sw[:, None] / n
        gW, gb = G.T @ Z + lam * W, G.sum(axis=0)
        for j, (p, g) in enumerate(((W, gW), (b, gb))):
            m[j] = 0.9 * m[j] + 0.1 * g
            v[j] = 0.999 * v[j] + 0.001 * g * g
            p -= lr * (m[j] / (1 - 0.9 ** s)) / (np.sqrt(v[j] / (1 - 0.999 ** s)) + 1e-8)
    W_raw = W / sd
    b_raw = b - W_raw @ mu
    return W_raw, b_raw


def class_names(y, min_count: int = MIN_CLASS) -> list:
    cnt = collections.Counter(y)
    return sorted(c for c in cnt if cnt[c] >= min_count)


def predict_scores(W, b, X):
    return softmax(X @ W.T + b)


def predict(model: dict, embedding) -> dict:
    """model: the dict of model.json; embedding: list or array. Returns {head: {"class": c, "probs": {c: p}}}."""
    import numpy as np
    e = np.asarray(embedding, dtype=np.float64)
    out = {}
    for h, head in model["heads"].items():
        W, b = np.asarray(head["W"], dtype=np.float64), np.asarray(head["b"], dtype=np.float64)
        p = softmax((W @ e + b)[None, :])[0]
        out[h] = {"class": head["classes"][int(np.argmax(p))],
                  "probs": {c: float(x) for c, x in zip(head["classes"], p)}}
    return out


# ---------------------------------------------------------------- grouped folds and evaluation
def group_folds(groups, k: int = FOLDS) -> list:
    """Same rule as sklearn GroupKFold: biggest group first, into the lightest fold. Returns a fold number for each item."""
    cnt = collections.Counter(groups)
    load = [0] * k
    where = {}
    for g, n in sorted(cnt.items(), key=lambda x: (-x[1], x[0])):
        f = load.index(min(load))
        where[g] = f
        load[f] += n
    return [where[g] for g in groups]


def eval_consensus_cv(X, y, groups, classes):
    """(a) grouped CV on the reference. Returns accuracy."""
    import numpy as np
    folds = np.array(group_folds(list(groups)))
    ok = 0
    for f in range(FOLDS):
        te, tr = folds == f, folds != f
        if not te.any():
            continue
        ytr = [v for v, m in zip(y, tr) if m]
        cl = class_names(ytr, 1)
        W, b = fit_logreg(X[tr], ytr, cl)
        pred = [cl[i] for i in predict_scores(W, b, X[te]).argmax(axis=1)]
        ok += sum(p == t for p, t in zip(pred, np.array(y)[te]))
    return ok / len(y)


def eval_weak_on_reference(Xw, yw, X, y):
    """(b) train on weak labels, test on all reference items of the head. Returns accuracy and the model."""
    cl = class_names(yw)
    keep = [i for i, v in enumerate(yw) if v in cl]
    W, b = fit_logreg(Xw[keep], [yw[i] for i in keep], cl)
    pred = [cl[i] for i in predict_scores(W, b, X).argmax(axis=1)]
    return sum(p == t for p, t in zip(pred, y)) / len(y), (cl, W, b, len(keep))


def drop_near_copies(Xw, X, thr: float = NEAR_DUP):
    import numpy as np
    a = Xw / (np.linalg.norm(Xw, axis=1, keepdims=True) + 1e-12)
    r = X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-12)
    return (a @ r.T).max(axis=1) < thr


def _round(a):
    return [float(f"{x:.7g}") for x in a]


def build_model(ref, Xref, weak, Xweak, log=print) -> dict:
    """Runs the comparison, keeps the better set for each head. Returns the model dict."""
    import numpy as np
    heads, table, tf_heads = {}, [], {}
    all_texts = [r["text"] for r in ref]
    tokens, idf = fit_vocab(all_texts)
    Tref = tfidf_matrix(all_texts, tokens, idf) if tokens else None
    for h in HEADS:
        # reference items with a consensus label, and classes of at least MIN_CLASS items
        ri = [i for i, r in enumerate(ref) if h in r["labels"]]
        cl = class_names([ref[i]["labels"][h] for i in ri])
        ri = [i for i in ri if ref[i]["labels"][h] in cl]
        X, y = Xref[ri], [ref[i]["labels"][h] for i in ri]
        groups = [ref[i]["folder"] for i in ri]
        maj = max(collections.Counter(y).values()) / len(y)
        acc_a = eval_consensus_cv(X, y, groups, cl)
        wi = [i for i, r in enumerate(weak) if h in r["labels"]]
        acc_b, mb = None, None
        if wi:
            Xw = Xweak[wi]
            fresh = drop_near_copies(Xw, X)
            wi = [i for i, f in zip(wi, fresh) if f]
            yw = [weak[i]["labels"][h] for i in wi]
            if len(class_names(yw)) >= 2:
                acc_b, mb = eval_weak_on_reference(Xweak[wi], yw, X, y)
        use_b = acc_b is not None and acc_b > acc_a
        if use_b:
            cls, W, b, n_train = mb
            source, acc = "weak", acc_b
        else:
            W, b = fit_logreg(X, y, cl)
            cls, n_train, source, acc = cl, len(y), "consensus", acc_a
        heads[h] = {"classes": list(cls), "W": [_round(r) for r in W], "b": _round(b), "n_train": int(n_train),
                    "cv_accuracy": round(float(acc), 4), "source": source, "n_test": len(y),
                    "majority_baseline": round(float(maj), 4),
                    "accuracy_consensus_cv": round(float(acc_a), 4),
                    "accuracy_weak_on_300": None if acc_b is None else round(float(acc_b), 4)}
        acc_t = None
        if Tref is not None:
            acc_t = tfidf_cv([all_texts[i] for i in ri], y, groups, cl)
            Wt, bt = fit_logreg(Tref[ri], y, cl, standardize=False)
            tf_heads[h] = {"classes": list(cl), "W": [_round(r) for r in Wt], "b": _round(bt), "n_train": len(y),
                           "cv_accuracy": round(float(acc_t), 4)}
        table.append((h, len(y), maj, acc_a, acc_b, len(wi), source, acc_t))
    log(f"{'head':<16}{'n300':>6}{'major.':>8}{'(a) cons.CV':>13}{'(b) weak':>10}{'n weak':>8}{'tfidf CV':>10}  kept")
    for h, n, maj, a, b, nw, s, t in table:
        log(f"{h:<16}{n:>6}{maj:>8.2f}{a:>13.2f}{('n/a' if b is None else f'{b:.2f}'):>10}{nw:>8}"
            f"{('n/a' if t is None else f'{t:.2f}'):>10}  {s}")
    tfidf = None
    if tf_heads:
        tfidf = {"token_rule": "lower case; maximal runs of [a-z0-9_] of 2 to 24 characters; no run of 8+ hex characters",
                 "weighting": "sublinear tf (1 + ln count), smooth idf, L2 length 1", "min_df": MIN_DF,
                 "tokens": tokens, "idf": _round(idf), "heads": tf_heads}
    return {"version": VERSION, "embedding_model": EMBED_MODEL, "prompt_prefix": PROMPT_PREFIX,
            "text_rule": TEXT_RULE, "text_max_chars": TEXT_MAX, "dim": int(Xref.shape[1]),
            "reference": "items where sonnet and gpt agree, 5 folds grouped by folder",
            "trained": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "heads": heads, **({"tfidf": tfidf} if tfidf else {})}


def write_model(path: str, model: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(model, f, separators=(",", ":"))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ---------------------------------------------------------------- main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--labels-dir", default=LABELS_DIR)
    ap.add_argument("--out-dir", default=OUT_DIR)
    ap.add_argument("--ollama-url", default=OLLAMA_URL)
    ap.add_argument("--predict", metavar="TEXT", help="print classes and probabilities for this brief text")
    ap.add_argument("--agent", default="worker", help="agent role used with --predict (default worker)")
    a = ap.parse_args(argv)
    try:
        import numpy  # noqa: F401
    except ImportError:
        print("numpy is missing. Run with the repo venv: .venv/bin/python scripts/train_route_classifier.py", file=sys.stderr)
        return 2
    model_path = os.path.join(a.out_dir, "model.json")
    if not is_local_url(a.ollama_url):
        print("error: --ollama-url must be http on 127.0.0.1, localhost or ::1 (a brief must not leave this machine)", file=sys.stderr)
        return 2
    embed = lambda t: ollama_embed(t, a.ollama_url)  # noqa: E731
    try:
        if a.predict is not None:
            if not os.path.exists(model_path):
                print(f"no model at {model_path}; train first", file=sys.stderr)
                return 2
            model = json.load(open(model_path, encoding="utf-8"))
            res = predict(model, embed(make_text(a.agent, a.predict)))
            for h, r in res.items():
                probs = " ".join(f"{c}={p:.3f}" for c, p in sorted(r["probs"].items(), key=lambda x: -x[1]))
                print(f"{h}: {r['class']}  ({probs})")
            if "tfidf" in model:
                print("tfidf fallback: " + " ".join(f"{h}={c}" for h, c in predict_tfidf(model, make_text(a.agent, a.predict)).items()))
            return 0
        os.makedirs(a.out_dir, mode=0o700, exist_ok=True)
        ref = load_reference(a.labels_dir)
        key = json.load(open(os.path.join(a.labels_dir, "key.json"), encoding="utf-8"))
        weak = load_weak(a.labels_dir, set(key.values()))
        print(f"reference items: {len(ref)}; weak jobs outside the 300: {len(weak)}", file=sys.stderr)
        cache = os.path.join(a.out_dir, "embeddings.npz")
        X = embed_all([r["text"] for r in ref] + [r["text"] for r in weak], cache, embed)
        model = build_model(ref, X[:len(ref)], weak, X[len(ref):])
        write_model(model_path, model)
        print(f"model: {model_path} ({os.path.getsize(model_path)} bytes)")
        return 0
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
