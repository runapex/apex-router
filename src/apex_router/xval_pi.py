"""pi-claude backend of `apex-router xval`: a Claude review in pi, inside an OS read-only sandbox (macOS sandbox-exec).

Why: GPT is the main model (owner order). A GPT review of GPT work is not independent, so a Claude model reviews it.
Codex has its own sandbox (`-s read-only`). pi has none, so this module puts pi in a Seatbelt profile.

Rules:
  * xval_router.run sends a run here when the `-m` model id contains "claude". A GPT id keeps the Codex path.
  * The profile (build_profile, pure): allow default; deny each file write, except /dev/null and the private dir;
    deny the network, except outbound TCP to localhost:<port of the foundry baseUrl> (the local proxy); deny the
    mach services that write for a caller (cfprefsd, LaunchServices, Apple events).
  * The private dir: a new folder (mode 0700), the pi agent dir of the run (PI_CODING_AGENT_DIR). It holds a
    models.json with only the `foundry` provider of ~/.pi/agent/models.json, the profile and a tmp folder (TMPDIR).
    The real ~/.pi/agent is never writable. The dir is deleted after the run, also on an error. A delete that
    fails gives the stderr code `cleanup_failed` and the row field `cleanup_failed`.
  * pi gets only the environment values of ENV_ALLOW. Its stderr is counted, not shown: it can hold prompt text.
  * Fail closed: not macOS, no sandbox-exec, no pi, a bad models.json, a baseUrl that is not loopback, a profile
    error or no private dir -> exit code 3 and no review. pi never runs with no sandbox.
  * Run row (xval_runs.jsonl): backend "pi-claude", the model id, token counts, USD cost. No prompt and no review
    text. No `arm` and no `ctx_arm`: the bandit and the context-arm statistics are for Codex only.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

BACKEND = "pi-claude"
PROVIDER = "foundry"
THINKING = "high"
TOOLS = "read,grep,find,ls,bash"
FAIL_RC = 3
PROGRESS_S = 30.0  # stderr progress line at most this often (job liveness: the manager reads stderr growth)
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
REVIEW_NOTE = ("You are an independent reviewer. You run in an OS read-only sandbox: each file write and each "
               "network call outside the model proxy fails. Do not try to change files. Read, check and report.")
DENY_SERVICES = ("com.apple.cfprefsd.agent", "com.apple.cfprefsd.daemon", "com.apple.coreservices.launchservicesd",
                 "com.apple.coreservices.appleevents")
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})

# codex options that the pi backend ignores (with their value), and flags it ignores. Any other option: error.
_IGNORE_VALUE = {"-c", "--config", "--enable", "--disable", "--color"}
_IGNORE_FLAG = {"--skip-git-repo-check", "--search"}
# refused codex options whose name a refusal message can show (a closed set: any other text gives "?")
_KNOWN_REFUSED = frozenset({"-i", "--image", "-o", "--output-last-message", "--output-schema", "--json", "--full-auto",
                            "--dangerously-bypass-approvals-and-sandbox", "-p", "--profile", "--oss", "--add-dir"})


class SandboxError(RuntimeError):
    """A fail-closed stop: no review runs."""


def is_claude(model: str | None) -> bool:
    return "claude" in (model or "").lower()


def model_of(argv: list[str]) -> str | None:
    """The value of -m / --model / --model=X before `--` (the codex form)."""
    for i, a in enumerate(argv):
        if a == "--":
            break
        if a in ("-m", "--model") and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--model="):
            return a.split("=", 1)[1]
    return None


# --------------------------------------------------------------------------- profile (pure)

def sbpl_string(s: str) -> str:
    """A Seatbelt (SBPL) string literal. Backslash and double quote are escaped. A control character or NUL is an
    error (no escape form is safe for it)."""
    if not isinstance(s, str) or any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        raise SandboxError("profile: a path has a control character")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def proxy_endpoint(base_url: str) -> tuple[str, int]:
    """(host, port) of the foundry baseUrl. Only a loopback host: the profile can allow only `localhost:<port>`."""
    try:
        u = urlsplit(str(base_url))
        host, port = (u.hostname or "").lower(), u.port
    except ValueError as exc:
        raise SandboxError(f"foundry baseUrl is not a valid URL: {type(exc).__name__}") from None
    if u.scheme not in ("http", "https"):
        raise SandboxError("foundry baseUrl must be http or https")
    if host not in LOOPBACK:
        raise SandboxError("foundry baseUrl host is not loopback: the sandbox can allow only localhost")
    port = port or (443 if u.scheme == "https" else 80)
    return host, port


def build_profile(private_dir: str, proxy_port: int) -> str:
    """The sandbox-exec profile text. Pure. private_dir must be absolute and resolved (Seatbelt checks real paths)."""
    if not isinstance(private_dir, str) or not os.path.isabs(private_dir) or private_dir.rstrip("/") == "":
        raise SandboxError("profile: the private dir must be an absolute path that is not /")
    if not isinstance(proxy_port, int) or isinstance(proxy_port, bool) or not 0 < proxy_port < 65536:
        raise SandboxError("profile: bad proxy port")
    return "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        f'(allow file-write* (literal "/dev/null") (subpath {sbpl_string(private_dir.rstrip("/"))}))',
        "(deny network*)",
        f'(allow network-outbound (remote ip "localhost:{proxy_port}"))',
        # known write paths through a system service (measured 2026-12-27): `defaults write` writes by cfprefsd,
        # `open` starts an app by LaunchServices, osascript sends Apple events. pi and git work without them.
        "(deny mach-lookup " + " ".join(f'(global-name "{n}")' for n in DENY_SERVICES)
        + ' (global-name-prefix "com.apple.lsd."))',
    ]) + "\n"


# --------------------------------------------------------------------------- argv

def parse_argv(argv: list[str], stdin_text: str = "") -> dict:
    """model, prompt and cwd from a codex-style xval argv. Raises SandboxError for a form the pi backend cannot do
    (codex review mode, images, an output file, a sandbox mode other than read-only, an unknown option)."""
    model, prompt, cwd, i = None, None, None, 0
    rest_is_prompt = False
    while i < len(argv):
        a = argv[i]
        if rest_is_prompt:
            prompt = a if prompt is None else prompt + " " + a
        elif a == "--":
            rest_is_prompt = True
        elif a in ("-m", "--model") and i + 1 < len(argv):
            model = argv[i + 1]
            i += 1
        elif a.startswith("--model="):
            model = a.split("=", 1)[1]
        elif a in ("-s", "--sandbox") and i + 1 < len(argv):
            if argv[i + 1] != "read-only":
                raise SandboxError("the pi-claude backend runs only read-only (-s read-only)")
            i += 1
        elif a.startswith("--sandbox="):
            if a.split("=", 1)[1] != "read-only":
                raise SandboxError("the pi-claude backend runs only read-only (-s read-only)")
        elif a in ("-C", "--cd") and i + 1 < len(argv):
            cwd = argv[i + 1]
            i += 1
        elif a in _IGNORE_VALUE and i + 1 < len(argv):
            i += 1
        elif a in _IGNORE_FLAG or a.startswith(("--config=", "--enable=", "--disable=", "--color=")):
            pass
        elif a.startswith("-") and a != "-":
            # the argument can be a prompt that starts with "-": show the name only when it is a known codex option
            name = a.split("=", 1)[0]
            raise SandboxError(f"option {name if name in _KNOWN_REFUSED else '?'} is not supported by the pi-claude "
                               "backend (a prompt that starts with '-' must come after '--')")
        elif a == "review" and prompt is None:
            raise SandboxError("codex review mode is not supported by the pi-claude backend: give a prompt")
        elif prompt is not None:
            raise SandboxError("more than one prompt argument")
        else:
            prompt = a
        i += 1
    if prompt in (None, "-"):
        prompt = stdin_text
    if not (prompt or "").strip():
        raise SandboxError("no prompt")
    if not is_claude(model):
        raise SandboxError("the pi-claude backend needs a claude model id (-m)")
    return {"model": model, "prompt": prompt, "cwd": cwd}


def pi_command(sandbox_exec: str, profile_path: str, pi_bin: str, model: str, prompt: str) -> list[str]:
    """The sandboxed pi command. Pure."""
    return [sandbox_exec, "-f", profile_path, pi_bin, "--mode", "json", "-p", "--no-session",
            "-ne", "-ns", "-np", "-nc", "-na", "--no-mcp", "--no-themes",
            "--provider", PROVIDER, "--model", model, "--thinking", THINKING, "--tools", TOOLS,
            "--append-system-prompt", REVIEW_NOTE, "--", prompt]


# The only values of the caller that reach pi (xval 31ii P1: an inherited NODE_OPTIONS ran code in pi and put the
# prompt on stderr). No NODE_*, no APEX_*, no PI_* of the caller: the review is no apex job child.
ENV_ALLOW = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ",
             "AZURE_CONFIG_DIR", "XDG_CACHE_HOME")


def pi_env(base: dict, private_dir: str) -> dict:
    env = {k: v for k, v in base.items() if k in ENV_ALLOW and isinstance(v, str)}
    env.update({"PI_CODING_AGENT_DIR": private_dir, "PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1",
                "APEX_ROUTE_AB": "0", "TMPDIR": os.path.join(private_dir, "tmp")})
    return env


# --------------------------------------------------------------------------- private dir

def foundry_provider(models_json: Path) -> dict:
    try:
        d = json.loads(models_json.read_text())
        p = d["providers"][PROVIDER]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SandboxError(f"no {PROVIDER} provider in {models_json.name}: {type(exc).__name__}") from None
    if not isinstance(p, dict) or not isinstance(p.get("baseUrl"), str):
        raise SandboxError(f"{PROVIDER} provider has no baseUrl")
    return p


def make_private_dir(provider: dict, parent: str | None = None) -> str:
    """A new folder (mode 0700) with models.json (only the foundry provider, mode 0600) and tmp/. Resolved path."""
    d = os.path.realpath(tempfile.mkdtemp(prefix="apex-xval-pi-", dir=parent))
    try:
        os.chmod(d, 0o700)
        fd = os.open(os.path.join(d, "models.json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"providers": {PROVIDER: provider}}, f)
        os.mkdir(os.path.join(d, "tmp"), 0o700)
    except BaseException:
        remove_private_dir(d)
        raise
    return d


def remove_private_dir(path: str) -> bool:
    """Delete the private dir. True when it is gone. A command in the sandbox can take the owner bits from a folder
    below it (chmod 000): each folder gets mode 0700 again before the delete (xval 31ii P1). Never raises."""
    try:
        stack = [path]
        while stack:
            d = stack.pop()
            try:
                os.chmod(d, 0o700)
                with os.scandir(d) as it:
                    stack.extend(e.path for e in it if e.is_dir(follow_symlinks=False))
            except OSError:
                pass
        shutil.rmtree(path, ignore_errors=True)
        return not os.path.lexists(path)
    except Exception:  # noqa: BLE001 - a cleanup must not hide the result of the run
        return not os.path.lexists(path)


# --------------------------------------------------------------------------- run

def _events(stream, on_event) -> None:
    for line in stream:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            on_event(e)


def run(argv: list[str], stdin_text: str, run_id: str, category: str, *, log_row, dry_run: bool = False,
        platform: str | None = None, sandbox_exec: str = SANDBOX_EXEC, pi_bin: str | None = None,
        models_json: Path | None = None, tmp_parent: str | None = None, popen=subprocess.Popen,
        preflight=None) -> int:
    """One Claude review. Returns pi's exit code, or FAIL_RC on a fail-closed stop. `log_row(row)` appends the row."""
    t0 = time.time()
    platform = sys.platform if platform is None else platform
    model = model_of(argv)

    def fail(msg: str) -> int:
        print(f"[xval {run_id}] backend={BACKEND} REFUSED (fail closed, no review): {msg}", file=sys.stderr)
        log_row({"ts": t0, "run_id": run_id, "backend": BACKEND, "model": model, "category": category,
                 "rc": FAIL_RC, "refused": True, "seconds": round(time.time() - t0, 1), "ok": False})
        return FAIL_RC

    try:
        spec = parse_argv(argv, stdin_text)
        if platform != "darwin":
            raise SandboxError(f"not macOS ({platform}): no sandbox-exec")
        if not (os.path.isfile(sandbox_exec) and os.access(sandbox_exec, os.X_OK)):
            raise SandboxError(f"no {sandbox_exec}")
        pi_bin = pi_bin or os.environ.get("PI_BIN") or shutil.which("pi")
        if not pi_bin:
            raise SandboxError("no pi binary")
        provider = foundry_provider(models_json or Path.home() / ".pi" / "agent" / "models.json")
        _, port = proxy_endpoint(provider["baseUrl"])
    except SandboxError as exc:
        return fail(str(exc))
    print(f"[xval {run_id}] category={category} backend={BACKEND} model={model}", file=sys.stderr)
    if dry_run:
        cmd = pi_command(sandbox_exec, "<private-dir>/sandbox.sb", pi_bin, spec["model"], spec["prompt"])
        print(json.dumps({"run_id": run_id, "category": category, "backend": BACKEND, "model": model, "cmd": cmd,
                          "profile": build_profile("/private-dir", port)}))
        return 0

    priv = None
    row = None
    try:
        try:
            priv = make_private_dir(provider, tmp_parent)
            profile = build_profile(priv, port)
            prof_path = os.path.join(priv, "sandbox.sb")
            with open(prof_path, "w") as f:
                f.write(profile)
            os.chmod(prof_path, 0o600)
            # profile check: sandbox-exec must accept the profile before pi starts
            chk = (preflight or _preflight)(sandbox_exec, prof_path)
            if chk != 0:
                raise SandboxError(f"sandbox-exec refused the profile (rc {chk})")
        except (SandboxError, OSError) as exc:
            return fail(str(exc) if isinstance(exc, SandboxError) else f"private dir: {type(exc).__name__}")
        cmd = pi_command(sandbox_exec, prof_path, pi_bin, spec["model"], spec["prompt"])
        rc, row = _run_pi(cmd, pi_env(os.environ, priv), spec, run_id, category, model, t0, popen)
        return rc
    finally:
        # the row goes out after the cleanup, so it can say that the private dir stays
        left = bool(priv) and not remove_private_dir(priv)
        if left:
            print(f"[xval {run_id}] backend={BACKEND} cleanup_failed: the private dir stays", file=sys.stderr)
        if row is not None:
            if left:
                row["cleanup_failed"] = True
            log_row(row)


# A log line holds numbers and words of closed sets only. A value of a pi event (a stop reason, a tool name) is
# text of the model side: a word that is not in its set gives "?" (xval a77k P1: an "alphanumeric" rule let
# stop=PROMPTSECRET into the log).
STOP_WORDS = frozenset({"stop", "length", "toolUse", "error", "aborted"})
TOOL_WORDS = frozenset(TOOLS.split(","))


def _word(v, allowed: frozenset) -> str:
    return v if isinstance(v, str) and v in allowed else "?"


def _preflight(sandbox_exec: str, prof_path: str) -> int:
    try:
        return subprocess.run([sandbox_exec, "-f", prof_path, "/usr/bin/true"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).returncode
    except (OSError, subprocess.SubprocessError):
        return -1


def _run_pi(cmd, env, spec, run_id, category, model, t0, popen) -> tuple[int, dict]:
    """Run pi and read its events. Returns (exit code, run row). The caller appends the row after the cleanup."""
    st = {"turns": 0, "tools": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0,
          "text": "", "stop": None, "errors": 0, "stderr_lines": 0}
    last = [time.time()]

    def progress(msg: str) -> None:  # tokens only: never a prompt, an argument or review text
        print(f"[xval {run_id}] {msg} turns={st['turns']} tools={st['tools']}", file=sys.stderr, flush=True)
        last[0] = time.time()

    def on_event(e: dict) -> None:
        t = e.get("type")
        if t == "tool_execution_start":
            st["tools"] += 1
            progress(f"tool {_word(e.get('toolName'), TOOL_WORDS)}")
        elif t == "message_end" and isinstance(e.get("message"), dict) and e["message"].get("role") == "assistant":
            msg = e["message"]
            u = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            st["turns"] += 1
            for k, src in (("input", "input"), ("output", "output"), ("cache_read", "cacheRead"), ("cache_write", "cacheWrite")):
                v = u.get(src)
                st[k] += v if isinstance(v, int) and not isinstance(v, bool) else 0
            c = (u.get("cost") or {}).get("total") if isinstance(u.get("cost"), dict) else None
            st["cost_usd"] += c if isinstance(c, (int, float)) and not isinstance(c, bool) else 0.0
            st["stop"] = msg.get("stopReason")
            if st["stop"] == "error":
                st["errors"] += 1
            txt = "\n".join(b.get("text", "") for b in (msg.get("content") or [])
                            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)).strip()
            # the review is the text of the LAST assistant message. An empty last message is no review: the text of
            # an earlier message (before a tool call) is not the result (xval 31ii P1)
            st["text"] = txt
        elif time.time() - last[0] >= PROGRESS_S:
            progress("running")

    proc = popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                 cwd=spec.get("cwd") or None, env=env)

    def _tee_err() -> None:  # pi's own stderr can hold prompt text: read it to the end, count the lines, show none
        for _line in proc.stderr:
            st["stderr_lines"] += 1

    tee = threading.Thread(target=_tee_err, daemon=True)
    tee.start()
    _events(proc.stdout, on_event)
    rc = proc.wait()
    tee.join(timeout=5)
    if st["text"]:
        sys.stdout.write(st["text"] + "\n")
        sys.stdout.flush()
    ok = rc == 0 and bool(st["text"]) and st["stop"] != "error"
    row = {"ts": t0, "run_id": run_id, "backend": BACKEND, "model": model, "category": category, "rc": rc,
           "seconds": round(time.time() - t0, 1), "turns": st["turns"], "tools": st["tools"], "input": st["input"],
           "output": st["output"], "cache_read": st["cache_read"], "cache_write": st["cache_write"],
           "cost_usd": round(st["cost_usd"], 6), "model_errors": st["errors"], "ok": ok}
    print(f"[xval {run_id}] backend={BACKEND} ok={ok} rc={rc} stop={_word(st['stop'], STOP_WORDS)} turns={st['turns']} "
          f"cost_usd={row['cost_usd']} pi_stderr_lines={st['stderr_lines']}", file=sys.stderr)
    return (rc if rc != 0 or ok else 1), row
