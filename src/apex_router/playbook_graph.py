"""Read-only script graph. Rebuild from the store, skill files and the use log on each call."""
from __future__ import annotations

from collections import deque
import fnmatch
import json
import os
from pathlib import Path
import re

from . import playbook as pb

VERSION_RE = re.compile(r"[0-9a-f]{12}")
RUN_RE = re.compile(
    r"(?<![\w-])apex-router\s+playbook\s+run\s+([a-z0-9][a-z0-9-]{0,39})(?![\w$./-])"
    r"(?:\s+--case(?:\s+|=)([a-z0-9][a-z0-9-]{0,39})(?![\w$./-]))?"
)
SCRIPT_REF_RE = re.compile(r"[$A-Za-z0-9_./-]+\.(?:sh|py|rb|js|ts)\b")
SKILL_EXTS = {".sh", ".py", ".rb", ".js", ".ts"}


def skills_root() -> Path:
    return Path(os.environ.get("APEX_PLAYBOOK_SKILLS_DIR") or Path.home() / ".claude" / "skills")


SKIP_DIRS = {"node_modules", "venv", "__pycache__", "site-packages", "dist", "build"}
MAX_SOURCE_BYTES = 256 * 1024


def skill_meta_path() -> Path:
    """Typed metadata of skill scripts. A repo file, so skill files stay unchanged."""
    env = os.environ.get("APEX_PLAYBOOK_SKILL_META")
    return Path(env) if env else Path(__file__).resolve().parent / "playbook_seed" / "skill_meta.json"


def _skill_meta_for(skill_meta: dict[str, dict], key: str) -> dict:
    """The metadata of one skill file: the exact key first, else the first key with * (fnmatch, same depth)."""
    if key in skill_meta:
        return skill_meta[key]
    depth = key.count("/")
    for pat, meta in skill_meta.items():
        if "*" in pat and pat.count("/") == depth and fnmatch.fnmatchcase(key, pat):
            return meta
    return {}


def load_skill_meta() -> tuple[dict[str, dict], int]:
    """`<skill>/<relative file>` -> typed fields. A missing file gives no metadata; a bad record is skipped."""
    path = skill_meta_path()
    if path.is_symlink():
        return {}, 1
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}, 0
    except (OSError, ValueError):
        return {}, 1
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return {}, 1
    out, bad = {}, 0
    for key, meta in scripts.items():
        parts = key.split("/") if isinstance(key, str) else []
        try:
            if (len(parts) < 2 or any(p in ("", ".", "..") or p.startswith(".") for p in parts)
                    or not isinstance(meta, dict) or set(meta) - set(pb.TYPED_FIELDS)):
                raise pb.PlaybookError("bad skill metadata record")
            pb._validate_metadata(meta)
        except pb.PlaybookError:
            bad += 1
            continue
        out[key] = meta
    return out, bad


def _text(base: Path, path: Path) -> str:
    """Never follow a file symlink or a path outside its owner folder; read only a regular file of bounded size."""
    if path.is_symlink():
        raise pb.PlaybookError("graph source is a symlink")
    real = pb._inside(base, path)
    if not real.is_file() or real.stat().st_size > MAX_SOURCE_BYTES:
        raise pb.PlaybookError("graph source is not a small regular file")
    return real.read_text(errors="replace")


def build_graph() -> dict:
    entries, skipped = pb.scan()
    nodes: dict[str, dict] = {}
    edges: set[tuple[str, str, str]] = set()
    texts: dict[str, str] = {}
    current: dict[tuple[str, str], str] = {}
    versions: dict[tuple[str, str, str], str] = {}

    def node(id_: str, kind: str, **fields) -> str:
        nodes.setdefault(id_, {"id": id_, "kind": kind, **fields})
        return id_

    def edge(source: str, kind: str, target: str) -> None:
        edges.add((source, kind, target))

    def typed(id_: str, meta: dict) -> None:
        for field, relation in (("inputs", "consumes"), ("outputs", "produces")):
            for type_ in meta.get(field, []):
                edge(id_, relation, node(f"artifact:{type_}", "artifact", name=type_))
        for system in meta.get("systems", []):
            edge(id_, "calls", node(f"system:{system}", "system", name=system))

    for entry in entries:
        name = entry["name"]
        owner = pb.entry_dir(name)
        for case, info in sorted(entry["cases"].items()):
            id_ = f"script:{name}:{case}"
            try:
                path = pb._case_file(owner, info["file"])
                text = _text(owner, path)
                version = pb.version_of(path)
            except (OSError, pb.PlaybookError):
                skipped += 1
                continue
            node(id_, "script", name=name, case=case, version=version, current=True,
                 runs=0, exit0=0, **pb._metadata(entry))
            texts[id_] = text
            current[name, case] = id_
            versions[name, case, version] = id_
            typed(id_, entry)
            # Archives prove a version exists. The current case supersedes each archived version.
            old = owner / "old"
            try:
                archives = sorted(pb._inside(owner, old).glob(f"{case}.*.*"))
                for archive in archives:
                    ver = archive.name.rsplit(".", 1)[-1]
                    if not VERSION_RE.fullmatch(ver) or ver == version or archive.is_symlink():
                        continue
                    if pb.version_of(pb._inside(owner, archive)) != ver:
                        continue
                    old_id = node(f"{id_}@{ver}", "script", name=name, case=case, version=ver,
                                  current=False, runs=0, exit0=0)
                    versions[name, case, ver] = old_id
                    edge(id_, "supersedes", old_id)
            except (OSError, pb.PlaybookError):
                skipped += 1

    # Log rows only add version evidence and counts. Shared jobs do not prove calls between scripts.
    for row in pb._read_uses():
        name, case, ver = row["name"], row.get("case"), row.get("version")
        if (not isinstance(case, str) or not pb.NAME_RE.fullmatch(name) or not pb.NAME_RE.fullmatch(case)
                or not isinstance(ver, str) or not VERSION_RE.fullmatch(ver)):
            continue
        key = name, case, ver
        id_ = versions.get(key)
        if id_ is None:
            id_ = node(f"script:{name}:{case}@{ver}", "script", name=name, case=case, version=ver,
                       current=False, runs=0, exit0=0)
            versions[key] = id_
            if (name, case) in current:
                edge(current[name, case], "supersedes", id_)
        nodes[id_]["runs"] += 1
        nodes[id_]["exit0"] += int(row.get("exit") == 0)

    skill_meta, bad_meta = load_skill_meta()
    skipped += bad_meta
    base = skills_root()
    try:
        skill_files = sorted(base.glob("*/SKILL.md"))
    except OSError:
        skill_files = []
    for skill_file in skill_files:
        owner = skill_file.parent
        try:
            pb._inside(base, owner)
            text = _text(owner, skill_file)
        except (OSError, pb.PlaybookError):
            skipped += 1
            continue
        skill_id = node(f"skill:{owner.name}", "skill", name=owner.name)
        texts[skill_id] = text
        local: dict[str, str] = {}
        basenames: dict[str, list[str]] = {}
        try:
            for path in sorted(owner.rglob("*")):
                parts = path.relative_to(owner).parts
                if path.suffix not in SKILL_EXTS or any(p.startswith(".") or p in SKIP_DIRS for p in parts):
                    continue
                try:
                    body = _text(owner, path)
                except (OSError, pb.PlaybookError):
                    skipped += 1
                    continue
                rel = path.relative_to(owner).as_posix()
                meta = _skill_meta_for(skill_meta, f"{owner.name}/{rel}")
                id_ = node(f"script:skill:{owner.name}:{rel}", "script", skill=owner.name, file=rel,
                           current=True, runs=0, exit0=0, **meta)
                typed(id_, meta)
                local[rel] = id_
                basenames.setdefault(path.name, []).append(id_)
                texts[id_] = body
                edge(id_, "part_of", skill_id)
        except OSError:
            skipped += 1
        for source in [skill_id, *local.values()]:
            for ref in SCRIPT_REF_RE.findall(texts[source]):
                rel = ref.removeprefix(str(owner) + "/").removeprefix("./")
                target = local.get(rel)
                if target is None and ("/" not in rel or rel.startswith("$S/")):
                    matches = basenames.get(Path(rel).name, [])
                    target = matches[0] if len(matches) == 1 else None
                if target and target != source:
                    edge(source, "calls", target)

    # Literal playbook references work in both scripts and SKILL.md. Do not invent missing targets.
    for source, text in texts.items():
        for match in RUN_RE.finditer(text):
            # A dynamic or malformed --case must not become a call to the default case.
            if match[2] is None and re.match(r"\s+--case(?:\s|=|$)", text[match.end():]):
                continue
            target = current.get((match[1], match[2] or pb.DEFAULT_CASE))
            if target and target != source:   # a usage line of a script names the script itself (xval uxqv P3)
                edge(source, "calls", target)
                if nodes[source]["kind"] == "skill":
                    edge(target, "part_of", source)

    return {"nodes": [nodes[k] for k in sorted(nodes)],
            "edges": [{"source": s, "kind": k, "target": t} for s, k, t in sorted(edges)],
            "skipped": skipped}


def find_chain(graph: dict, from_type: str, to_type: str) -> dict:
    """Shortest plan with all inputs available. Keep earlier artifacts. Never execute a script."""
    if from_type not in pb.ARTIFACT_TYPES or to_type not in pb.ARTIFACT_TYPES:
        raise pb.PlaybookError("unknown artifact type")
    scripts = [n for n in graph["nodes"] if n["kind"] == "script" and n.get("current")
               and n.get("inputs") and n.get("outputs")]
    scripts.sort(key=lambda n: n["id"])
    result = {"from": from_type, "to": to_type, "found": False, "scripts": [], "skipped": graph["skipped"]}
    # Types reachable from the start, by a fixed point: if the target is not one, stop now (xval uxqv P3).
    reach = {from_type}
    grew = True
    while grew:
        grew = False
        for script in scripts:
            if set(script["inputs"]) <= reach and not set(script["outputs"]) <= reach:
                reach |= set(script["outputs"])
                grew = True
    if to_type not in reach:
        return result
    useful = [s for s in scripts if set(s["inputs"]) <= reach]
    scripts = useful
    start = frozenset({from_type})
    queue = deque([(start, [])])
    seen = {start}
    while queue:
        available, path = queue.popleft()
        if to_type in available:
            return {**result, "found": True, "scripts": path}
        for script in scripts:
            if not set(script["inputs"]) <= available:
                continue
            after = available | frozenset(script["outputs"])
            if after in seen:
                continue
            seen.add(after)
            queue.append((after, [*path, script["id"]]))
    return result
