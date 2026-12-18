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


# --- TF-IDF fallback (optional key "tfidf" of model.json) ---

def test_tokenize_rule(mod):
    t = mod.tokenize("Fix THE bug_x in a.py; id deadbeef01 and abcdef1 x " + "y" * 25 + " " + "z" * 24)
    assert t == ["fix", "the", "bug_x", "in", "py", "id", "and", "abcdef1", "z" * 24]
    assert mod.tokenize("0123456789abcdef 01234567 0123456 ab-cd") == ["0123456", "ab", "cd"]


def test_vocab_min_df_max_tokens_and_idf(mod):
    texts = ["aa bb cc", "aa bb", "aa bb dd", "aa ee"]
    tokens, idf = mod.fit_vocab(texts)
    assert tokens == ["aa", "bb"]  # cc, dd and ee are in fewer than 3 texts
    assert np.allclose(idf, [np.log(5 / 5) + 1, np.log(5 / 4) + 1])
    tokens, _ = mod.fit_vocab(texts, min_df=1, max_tokens=2)
    assert tokens == ["aa", "bb"]  # the highest document frequency first


def test_tfidf_rows_have_length_one_and_sublinear_tf(mod):
    tokens, idf = ["aa", "bb"], np.array([1.0, 2.0])
    X = mod.tfidf_matrix(["aa aa aa bb", "zz", "aa"], tokens, idf)
    assert np.allclose(np.linalg.norm(X[0]), 1.0) and np.allclose(X[1], 0.0) and np.allclose(X[2], [1.0, 0.0])
    a, b = 1 + np.log(3), 2.0
    assert np.allclose(X[0], np.array([a, b]) / np.hypot(a, b))


def _texts_data():
    ref, X = _data()
    words = {"X0": "survey explore", "X1": "repair failing", "X2": "generate build"}
    for i, r in enumerate(ref):
        c = r["labels"]["xclass"]
        r["text"] = f"role: worker\n{SECRET} {words[c]} step{i % 4} only{i}once"
    return ref, X


def test_build_model_writes_a_tfidf_part_with_no_rare_token(mod, tmp_path):
    ref, X = _texts_data()
    logs = []
    model = mod.build_model(ref, X, [], np.zeros((0, DIM)), log=logs.append)
    path = tmp_path / "model.json"
    mod.write_model(str(path), model)
    m = json.loads(path.read_text())
    tf = m["tfidf"]
    assert len(tf["tokens"]) == len(tf["idf"]) <= mod.MAX_TOKENS
    assert tf["tokens"] == sorted(set(tf["tokens"]))
    texts = [r["text"] for r in ref]
    for w in tf["tokens"]:
        assert sum(w in mod.tokenize(t) for t in texts) >= mod.MIN_DF
        assert not mod.HEX_RUN.fullmatch(w) and 2 <= len(w) <= 24
    assert not any(w.startswith("only") for w in tf["tokens"]), "a token of one brief is not kept"
    assert set(tf["heads"]) == {"xclass", "has_test_oracle", "task_type"}
    for h in tf["heads"].values():
        assert len(h["W"]) == len(h["classes"]) == len(h["b"]) and all(len(r) == len(tf["tokens"]) for r in h["W"])
        assert 0.0 <= h["cv_accuracy"] <= 1.0
    assert tf["heads"]["xclass"]["cv_accuracy"] == 1.0
    assert "tfidf CV" in logs[0] and SECRET not in path.read_text()
    assert mod.predict_tfidf(m, "role: worker\nplease repair the failing thing") == {
        "xclass": "X1", "has_test_oracle": "yes", "task_type": "debug"}
    assert mod.predict_tfidf(m, "role: worker\nsurvey and explore")["xclass"] == "X0"


def test_logreg_without_standardisation_keeps_raw_weights(mod):
    X = np.array([[1.0, 0.0], [0.0, 1.0]] * 6)
    y = ["a", "b"] * 6
    W, b = mod.fit_logreg(X, y, ["a", "b"], standardize=False)
    assert [["a", "b"][i] for i in mod.predict_scores(W, b, X).argmax(axis=1)] == y


def test_tfidf_parity_with_the_typescript_reader(mod):
    """The same made-up model and texts as integrations/pi/tests/routeclassifier.test.ts: both sides give these classes."""
    fx = json.loads((SCRIPT.parent.parent / "integrations" / "pi" / "tests" / "fixtures" / "tfidf_parity.json").read_text())
    n = fx["model"]["text_max_chars"]
    assert len(fx["cases"]) >= 5
    for c in fx["cases"]:
        assert mod.predict_tfidf(fx["model"], f"role: {c['agent']}\n" + c["task"][:n]) == c["expected"], c["task"]
