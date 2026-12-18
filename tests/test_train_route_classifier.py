"""scripts/train_route_classifier.py: training, model file format, predict, no text in the file. No network, no Ollama."""
import importlib.util
import json
import os
import stat
from pathlib import Path

import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "train_route_classifier.py"
DIM = 12
SECRET = "zqx-secret-brief-words"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("train_route_classifier", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _data(n_per=12, seed=3):
    """Made-up data: each xclass is a cluster, the other two heads follow the cluster in a fixed way."""
    rng = np.random.default_rng(seed)
    centers = {"X0": 0, "X1": 1, "X2": 2}
    other = {"X0": ("no", "explore"), "X1": ("yes", "debug"), "X2": ("yes", "generate")}
    ref, X = [], []
    for c, k in centers.items():
        for i in range(n_per):
            v = rng.normal(0, 0.3, DIM)
            v[k * 3:(k + 1) * 3] += 3.0
            X.append(v)
            ref.append({"item": f"{c}-{i}", "agent": "worker", "folder": f"f{i % 6}", "text": f"{SECRET} {c} {i}",
                        "labels": {"xclass": c, "has_test_oracle": other[c][0], "task_type": other[c][1]}})
    return ref, np.array(X)


def test_group_folds_keep_a_folder_in_one_fold(mod):
    groups = [f"g{i % 7}" for i in range(40)]
    folds = mod.group_folds(groups)
    assert len(set(folds)) == mod.FOLDS
    seen = {}
    for g, f in zip(groups, folds):
        assert seen.setdefault(g, f) == f


def test_fit_and_predict_give_the_trained_class(mod):
    ref, X = _data()
    y = [r["labels"]["xclass"] for r in ref]
    cl = mod.class_names(y)
    W, b = mod.fit_logreg(X, y, cl)
    assert W.shape == (3, DIM) and b.shape == (3,)
    pred = [cl[i] for i in mod.predict_scores(W, b, X).argmax(axis=1)]
    assert pred == y


def test_model_file_format_and_no_text(mod, tmp_path):
    ref, X = _data()
    weak = [dict(r, job=f"j{i}") for i, r in enumerate(ref)]
    weak = [{k: v for k, v in r.items() if k != "item"} for r in weak]
    rng = np.random.default_rng(9)
    Xw = X + rng.normal(0, 0.2, X.shape)
    logs = []
    model = mod.build_model(ref, X, weak, Xw, log=logs.append)
    path = tmp_path / "rc" / "model.json"
    mod.write_model(str(path), model)

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    raw = path.read_text()
    assert SECRET not in raw
    m = json.loads(raw)
    for key in ("version", "embedding_model", "prompt_prefix", "text_rule", "heads"):
        assert key in m
    assert m["embedding_model"] == "nomic-embed-text" and m["prompt_prefix"] == "classification: "
    assert set(m["heads"]) == {"xclass", "has_test_oracle", "task_type"}
    for h in m["heads"].values():
        k = len(h["classes"])
        assert len(h["W"]) == k and all(len(r) == DIM for r in h["W"]) and len(h["b"]) == k
        assert h["n_train"] > 0 and 0.0 <= h["cv_accuracy"] <= 1.0
        assert h["source"] in ("consensus", "weak")
    assert m["heads"]["xclass"]["classes"] == ["X0", "X1", "X2"]
    assert any("xclass" in line for line in logs)  # the table is printed


def test_predict_function_from_the_file(mod, tmp_path):
    ref, X = _data()
    model = mod.build_model(ref, X, [], np.zeros((0, DIM)), log=lambda *_: None)
    path = tmp_path / "model.json"
    mod.write_model(str(path), model)
    m = json.loads(path.read_text())
    out = mod.predict(m, X[ref.index(next(r for r in ref if r["labels"]["xclass"] == "X1"))])
    assert out["xclass"]["class"] == "X1"
    assert out["has_test_oracle"]["class"] == "yes"
    assert out["task_type"]["class"] == "debug"
    assert abs(sum(out["xclass"]["probs"].values()) - 1.0) < 1e-9
    # the same arithmetic as the TypeScript side: argmax of W.e + b
    h = m["heads"]["xclass"]
    e = X[0]
    s = np.asarray(h["W"]) @ e + np.asarray(h["b"])
    assert h["classes"][int(s.argmax())] == mod.predict(m, e)["xclass"]["class"]


def test_cache_holds_no_text_and_skips_known_texts(mod, tmp_path):
    calls = []

    def fake(t):
        calls.append(t)
        return [float(len(t)), 1.0, 2.0]

    path = str(tmp_path / "emb.npz")
    texts = [f"{SECRET} a", f"{SECRET} b"]
    A = mod.embed_all(texts, path, fake)
    B = mod.embed_all(texts, path, fake)
    assert len(calls) == 2 and np.allclose(A, B)
    assert SECRET.encode() not in Path(path).read_bytes()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_text_rule(mod):
    t = mod.make_text("scout", "x" * 5000)
    assert t.startswith("role: scout\n") and len(t) == len("role: scout\n") + 2000


# --- xval waf6 (2026-12-17): a brief must not leave this machine ---

@pytest.mark.parametrize("url,ok", [
    ("http://127.0.0.1:11434/api/embeddings", True), ("http://localhost:11434/api/embeddings", True), ("http://[::1]:11434/x", True),
    ("https://external.example/api/embeddings", False), ("http://127.0.0.1.evil.example/api", False), ("http://127.0.0.1@evil.example/api", False),
    ("http://user:pw@127.0.0.1:11434/api", False), ("https://127.0.0.1:11434/api", False), ("http://10.0.0.5:11434/api", False), ("", False),
])
def test_embedding_url_must_be_loopback(mod, monkeypatch, url, ok):
    assert mod.is_local_url(url) is ok
    sent = []

    class _Reply:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, *a):
            return b'{"embedding": [0.5, 0.25]}'

    monkeypatch.setattr(mod, "_open", lambda req, timeout: (sent.append(req.full_url), _Reply())[1])
    if ok:
        assert mod.ollama_embed("PRIVATE BRIEF", url) == [0.5, 0.25]
        assert sent == [url]
    else:
        with pytest.raises(ValueError):
            mod.ollama_embed("PRIVATE BRIEF", url)
        assert sent == []


def test_main_refuses_a_remote_embedding_url(mod, monkeypatch, capsys, tmp_path):  # noqa: ARG001
    called = []
    monkeypatch.setattr(mod, "_open", lambda *a, **k: called.append(a))
    assert mod.main(["--ollama-url", "https://external.example/api/embeddings", "--labels-dir", str(tmp_path), "--out-dir", str(tmp_path),
                     "--predict", "PRIVATE BRIEF"]) == 2
    assert called == [] and "PRIVATE BRIEF" not in capsys.readouterr().err


def test_embedding_request_asks_for_keep_alive_24h(mod, monkeypatch):
    bodies = []

    class _Reply:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, *a):
            return b'{"embedding": [0.5]}'

    monkeypatch.setattr(mod, "_open", lambda req, timeout: (bodies.append(json.loads(req.data)), _Reply())[1])
    assert mod.ollama_embed("a text", "http://127.0.0.1:11434/api/embeddings") == [0.5]
    assert bodies[0]["keep_alive"] == "24h" and bodies[0]["model"] == "nomic-embed-text"
