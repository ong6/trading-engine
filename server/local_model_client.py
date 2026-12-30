"""Score texts with one pinned local model and keep a receipt for every reply.

The model runs in a llama.cpp server on this machine, reached through its OpenAI-compatible chat
endpoint. A contract file pins the weight files, the runtime build, the context, the prompt and
every sampling setting. Before each call the client compares the server and the files with the
contract and refuses on any difference, so one output file holds one contract's scores only.

- **Weights.** A file is hashed once. Later checks compare its path, size, modification time and
  inode with that record, and the receipt says which check was made (``full_hash`` or ``stat``).
- **Template.** The server renders the prompt with a fixed probe input; the hash of the result pins
  the chat template, the reasoning setting and the prompt together. A template that inserts today's
  date changes that hash every day, so it is refused. Some published templates call ``strftime_now``
  and have no variable to override it: serve a template file with a fixed date instead.
- **One sample.** A complete reply is final even when it is unusable (cut at the output limit, not a
  score, out of range). Only a call that returned no complete reply is tried again by a later run.

``observe`` prints what a contract must pin on a new host:

    python -m server.local_model_client observe --server http://127.0.0.1:8080 \\
        --prompt PROMPT.txt --reasoning-effort low --hashes HASHES.json WEIGHT_FILE...

Start the server with an absolute model path, which it reports as given. ``observe`` also renders the
probe at a second reasoning level and refuses a server whose prompt does not change.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import threading
import time
from contextlib import AbstractContextManager, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from engine.lib import jsonl
from engine.lib.provenance import canonical_sha256
from engine.lib.resources import advisory_file_lock, open_private_file, write_text_atomic
from server.json_utils import load_object, loads_object

SCHEMA = "local-model-contract-v1"
COMPATIBLE_SCHEMA = "local-compatible-contract-v1"
FIELDS = {
    "schema": str, "model": str, "weights": list, "runtime": str, "context_tokens": int, "slots": int,
    "prompt_sha256": str, "rendered_probe_sha256": str, "reasoning_effort": str, "temperature": (int, float),
    "seed": int, "max_output_tokens": int, "timeout_seconds": (int, float),
}
PROBE_INPUT = "contract probe"
MAX_REPLY_BYTES = 4_000_000
CONTROL_TIMEOUT_SECONDS = 30
SCORE = re.compile(r'\s*(?:\{\s*"score"\s*:\s*(-?\d+)\s*\}|(-?\d+))\s*')
FINAL = {"scored", "unusable"}


class ContractMismatch(RuntimeError):
    """The server, the files or the output do not match the pinned contract."""


class NoReply(RuntimeError):
    """The server returned no complete reply."""


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def load_contract(path: Path, *, schema: str = SCHEMA) -> dict:
    contract = load_object(path)
    fields = FIELDS if schema == SCHEMA else {k: v for k, v in FIELDS.items() if k not in {
        "slots", "reasoning_effort", "rendered_probe_sha256"}}
    if set(contract) != set(fields) or contract["schema"] != schema:
        raise ContractMismatch("contract schema or fields differ")
    for name, kind in fields.items():
        if not isinstance(contract[name], kind) or isinstance(contract[name], bool):
            raise ContractMismatch(f"contract field {name} has the wrong type")
    weights = contract["weights"]
    if not weights or any(not isinstance(item, dict) or set(item) != {"file", "bytes", "sha256"}
                          or not isinstance(item["file"], str) or Path(item["file"]).name != item["file"]
                          or item["file"] in {"", ".", ".."} or type(item["bytes"]) is not int
                          or item["bytes"] <= 0 or not re.fullmatch("[a-f0-9]{64}", str(item["sha256"]))
                          for item in weights) or len({r["file"] for r in weights}) != len(weights):
        raise ContractMismatch("contract weights must each name a file, its bytes and its sha256")
    if not contract["runtime"] or not contract["model"] or contract.get("slots", 1) < 1 \
            or contract["seed"] < 0 or not 0 < contract["timeout_seconds"] <= 3600 or not (
            0 < contract["max_output_tokens"] < contract["context_tokens"]):
        raise ContractMismatch("contract runtime, seed, timeout or token limits are invalid")
    return contract


def check_weight(path: Path, hashes: Path, budget: CallBudget | None = None) -> dict:
    """Hash a weight file the first time; afterwards bind the recorded hash to the unchanged file."""
    def stamp() -> dict:
        found = path.stat()
        return {"path": str(path.resolve()), "bytes": found.st_size, "mtime_ns": found.st_mtime_ns,
                "ctime_ns": found.st_ctime_ns, "device": found.st_dev,
                "inode": found.st_ino}

    try:
        with open(hashes, encoding="utf-8", opener=open_private_file) as handle:
            known = json.load(handle)
    except FileNotFoundError:
        known = {}
    before = stamp()
    saved = known.get(before["path"])
    if saved and all(saved.get(key) == value for key, value in before.items()):
        return {"file": path.name, "bytes": before["bytes"], "sha256": saved["sha256"], "check": "stat",
                "hashed_at": saved["hashed_at"]}
    with path.open("rb") as handle:
        if budget is None:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        else:
            hashing = hashlib.sha256()
            while chunk := handle.read(1024 * 1024):
                budget.remaining()
                hashing.update(chunk)
            digest = hashing.hexdigest()
    if stamp() != before:
        raise ContractMismatch(f"{path.name} changed while it was hashed")
    hashed_at = datetime.now(timezone.utc).isoformat()
    known[before["path"]] = {**before, "sha256": digest, "hashed_at": hashed_at}
    write_text_atomic(hashes, json.dumps(known, indent=1, sort_keys=True) + "\n", private=True)
    return {"file": path.name, "bytes": before["bytes"], "sha256": digest, "check": "full_hash",
            "hashed_at": hashed_at}


class CallBudget:
    """One deadline and cancellation signal shared by admission, retries, repair and socket I/O."""

    def __init__(self, seconds: float, cancel: threading.Event | None):
        self.end = time.monotonic() + seconds
        self.cancel = cancel if cancel is not None else threading.Event()

    def remaining(self):
        if self.cancel.is_set():
            raise NoReply("cancelled")
        if (seconds := self.end - time.monotonic()) <= 0:
            raise NoReply("timeout")
        return seconds

    def wait(self, delay):
        self.cancel.wait(min(delay, self.remaining()))
        self.remaining()

    @contextmanager
    def slot(self, lock: Path):
        while True:
            self.remaining()
            manager = advisory_file_lock(lock, deadline=time.monotonic())
            try:
                manager.__enter__()
                break
            except TimeoutError:
                self.wait(0.05)
        try:
            yield
        finally:
            manager.__exit__(None, None, None)

    @contextmanager
    def interruptible(self, sock):
        done = threading.Event()

        def watch():
            while not self.cancel.is_set() and time.monotonic() < self.end:
                if done.wait(min(0.025, max(0, self.end - time.monotonic()))):
                    return
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        thread = threading.Thread(target=watch, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()
            self.remaining()


class LocalServer:
    """Plain HTTP to a loopback address. No name lookup, proxy or redirect is ever used."""

    def __init__(self, url: str, *, budget: CallBudget | None = None):
        parts = urlsplit(url)
        try:
            loopback = ipaddress.ip_address(parts.hostname or "").is_loopback
        except ValueError:
            loopback = False
        if (parts.scheme != "http" or not loopback or not parts.port or parts.path not in {"", "/"}
                or parts.username is not None or parts.query or parts.fragment):
            raise ContractMismatch("the model server must be http://<loopback address>:<port>")
        self.host, self.port = parts.hostname, parts.port
        self.budget = budget

    def call(self, method: str, path: str, body: dict | None = None,
             timeout: float = CONTROL_TIMEOUT_SECONDS) -> dict:
        budget = self.budget or CallBudget(timeout, None)
        timeout = min(timeout, budget.remaining())
        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            connection.connect()
            with budget.interruptible(connection.sock):
                connection.request(method, path, json.dumps(body).encode() if body is not None else None,
                                   {"Content-Type": "application/json"})
                with connection.getresponse() as response:
                    if response.status != 200:
                        raise NoReply(f"http_{response.status}")
                    received = response.read(MAX_REPLY_BYTES + 1)
                    if len(received) > MAX_REPLY_BYTES:
                        raise NoReply("reply_too_large")
                    if response.length:
                        raise NoReply("truncated_http_body")
        except TimeoutError as exc:
            raise NoReply("timeout") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise NoReply("connection_failed") from exc
        finally:
            connection.close()
        try:
            return loads_object(bytes(received))
        except (UnicodeDecodeError, ValueError) as exc:
            raise NoReply("malformed_http_body") from exc


def _messages(prompt: str, text: str) -> list[dict]:
    return [{"role": "system", "content": prompt}, {"role": "user", "content": text}]


def observe(server: LocalServer, weights: list[Path], hashes: Path, prompt: bytes, effort: str) -> dict:
    """What the running server and the files are now, in the contract's own field names."""
    props = server.call("GET", "/props")
    template = str(props.get("chat_template", ""))
    if not template or re.search(r"strftime_now|\bnow\(", template):
        raise ContractMismatch("the chat template is missing or reads the clock; serve one with a fixed date")
    served = Path(str(props.get("model_path", "")))
    if not weights or not served.is_absolute() or served.resolve() != weights[0].resolve():
        raise ContractMismatch("the server reports another weight file, or not its absolute path")
    rendered, other = (server.call("POST", "/apply-template", {
        "messages": _messages(prompt.decode("utf-8"), PROBE_INPUT),
        "chat_template_kwargs": {"reasoning_effort": level}}).get("prompt")
        for level in (effort, "low" if effort == "high" else "high"))
    if not isinstance(rendered, str) or PROBE_INPUT not in rendered:
        raise ContractMismatch("the server did not render the probe")
    if rendered == other:
        raise ContractMismatch("the server ignores the reasoning setting when it renders the prompt")
    return {
        "weights": [check_weight(path, hashes, server.budget) for path in weights], "runtime": props.get("build_info"),
        "context_tokens": (props.get("default_generation_settings") or {}).get("n_ctx"),
        "slots": props.get("total_slots"), "prompt_sha256": sha256_bytes(prompt),
        "rendered_probe_sha256": sha256_bytes(rendered.encode()), "rendered_probe": rendered}


def check_server(server: LocalServer, contract: dict, weights: list[Path], hashes: Path, prompt: bytes) -> list[dict]:
    """Compare the server and the files with the contract; return the weight checks made."""
    seen = observe(server, weights, hashes, prompt, contract["reasoning_effort"])
    checks = seen["weights"]
    seen["weights"] = [{key: item[key] for key in ("file", "bytes", "sha256")} for item in checks]
    del seen["rendered_probe"]
    if differing := sorted(name for name, value in seen.items() if value != contract[name]):
        raise ContractMismatch(f"differs from the contract: {', '.join(differing)}")
    return checks


def chat_request(contract: dict, prompt: bytes, text: str) -> dict:
    """The exact chat request for one input under the contract's pinned settings."""
    request = {
        "model": contract["model"], "messages": _messages(prompt.decode("utf-8"), text), "n": 1,
        "stream": False, "temperature": contract["temperature"], "seed": contract["seed"],
        "max_tokens": contract["max_output_tokens"], "presence_penalty": 0.0, "frequency_penalty": 0.0}
    if contract["schema"] == SCHEMA:
        request.update(top_k=1, repeat_penalty=1.0, cache_prompt=False,
                       chat_template_kwargs={"reasoning_effort": contract["reasoning_effort"]})
    return request


def verify_chat_server(server, contract, weights, hashes, prompt, interface):
    if interface == "llama_cpp":
        return check_server(server, contract, weights, hashes, prompt)
    if sha256_bytes(prompt) != contract["prompt_sha256"]:
        raise ContractMismatch("prompt differs from the contract")
    checks = [check_weight(weight, hashes, server.budget) for weight in weights]
    manifest = [{k: row[k] for k in ("file", "bytes", "sha256")} for row in checks]
    if manifest != contract["weights"] or not contract["model"].endswith(canonical_sha256(manifest)):
        raise ContractMismatch("compatible servers require a content-addressed served model and matching weights")
    models = server.call("GET", "/v1/models").get("data")
    if not isinstance(models, list) or len(matches := [m for m in models if isinstance(m, dict)
                                                       and m.get("id") == contract["model"]]) != 1:
        raise ContractMismatch("served model is absent or ambiguous")
    if root := matches[0].get("root"):
        if Path(root).resolve() != weights[0].parent.resolve():
            raise ContractMismatch("served weight directory differs")
    if interface == "vllm" and server.call("GET", "/version").get("version") != contract["runtime"]:
        raise ContractMismatch("vLLM runtime differs from the contract")
    return checks


def check_context(server, contract, request, interface):
    limit = contract["context_tokens"]
    if interface in {"llama_cpp", "vllm"}:
        if interface == "llama_cpp":
            path, body = "/v1/chat/completions/input_tokens", request
        else:
            path = "/tokenize"
            body = {k: request[k] for k in ("model", "messages", "response_format")}
        try:
            result = server.call("POST", path, body)
        except NoReply as exc:
            if str(exc) in {"http_404", "http_405"}:
                raise ContractMismatch(f"{interface} profile requires the chat token counter at {path}") from exc
            raise
        if interface == "llama_cpp":
            if result.get("object") != "response.input_tokens":
                raise ContractMismatch("llama.cpp did not report a chat token count")
            count = result.get("input_tokens")
        else:
            count, tokens, capacity = result.get("count"), result.get("tokens"), result.get("max_model_len")
            if not isinstance(tokens, list) or count != len(tokens) or type(capacity) is not int or capacity < 1:
                raise ContractMismatch("vLLM returned an invalid tokenizer count or context limit")
            limit = min(limit, capacity)
    else:
        # A portable server has no standard tokenization API. Reserve the entire serialized
        # request in bytes plus the pinned output, and verify actual usage on the response.
        count = len(json.dumps(request).encode())
    if type(count) is not int or count <= 0 or count + contract["max_output_tokens"] > limit:
        raise ContractMismatch("request cannot fit the admitted context")


def read_reply(reply: dict, contract: dict) -> dict:
    """Classify one complete reply. Every outcome here is final for its input."""
    if reply.get("system_fingerprint") != contract["runtime"]:
        raise ContractMismatch("the reply came from another runtime build")
    if reply.get("model") != contract["model"]:
        raise ContractMismatch("the reply came from another model")
    try:
        choice, = reply["choices"]
        content, finish = choice["message"]["content"] or "", choice["finish_reason"]
        used, written = (reply["usage"][name] for name in ("prompt_tokens", "completion_tokens"))
        reasoning = choice["message"].get("reasoning_content") or ""
        if not isinstance(content, str) or type(used) is not int or type(written) is not int or min(used, written) < 0:
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise NoReply("malformed_reply") from exc
    match = SCORE.fullmatch(content)
    score = int(match[1] or match[2]) if match else None
    reason = ("context_overflow" if used + written > contract["context_tokens"]
              else "output_cut" if finish == "length" else f"finish_{finish}" if finish != "stop"
              else "not_a_score" if score is None else "out_of_range" if not 0 <= score <= 100 else "")
    return {"status": "unusable" if reason else "scored", "reason": reason, "score": None if reason else score,
            "answered": {"provider": "openai_local", "model": reply["model"],
                         "revision": canonical_sha256(contract["weights"])},
            "cost": {"basis": "local_no_api_charge", "usd": 0},
            "output": content, "reasoning": reasoning, "finish_reason": finish, "prompt_tokens": used,
            "completion_tokens": written, "server_timings": reply.get("timings")}


class LocalModelClient(AbstractContextManager):
    """One contract, one output file, one writer."""

    def __init__(self, contract: Path, *, server: str, weights_dir: Path, prompt: Path, output: Path,
                 hashes: Path):
        self.contract, self.prompt = load_contract(contract), prompt.read_bytes()
        self.contract_sha256 = canonical_sha256(self.contract)
        self.server, self.output, self.hashes = LocalServer(server), output, hashes
        self.weights = [weights_dir / item["file"] for item in self.contract["weights"]]
        self.done: dict[str, dict] = {}

    def __enter__(self) -> LocalModelClient:
        self._lock = advisory_file_lock(f"{self.output}.lock", deadline=time.monotonic() + 1)
        self._lock.__enter__()
        try:
            self.verify()
            rows = jsonl.read(self.output, private=True)
            if not rows:
                jsonl.append(self.output, {"contract": self.contract, "contract_sha256": self.contract_sha256},
                             private=True)
            elif {row.get("contract_sha256") for row in rows} != {self.contract_sha256}:
                raise ContractMismatch("the output file belongs to another contract")
            self.done = {row["input_sha256"]: row for row in rows[1:] if row["status"] in FINAL}
        except BaseException:
            self._lock.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *details) -> None:
        self._lock.__exit__(*details)

    def verify(self) -> list[dict]:
        """Compare the server and the files with the contract; return the weight checks made."""
        return check_server(self.server, self.contract, self.weights, self.hashes, self.prompt)

    def request(self, text: str) -> dict:
        return chat_request(self.contract, self.prompt, text)

    def score(self, input_id: str, text: str) -> dict:
        """The receipt for this text: the recorded one if it is final, otherwise a new call."""
        input_sha256 = sha256_bytes(text.encode())
        if input_sha256 in self.done:
            return self.done[input_sha256]
        weights, request = self.verify(), self.request(text)
        started, clock = datetime.now(timezone.utc), time.monotonic()
        try:
            result = read_reply(self.server.call(
                "POST", "/v1/chat/completions", request, self.contract["timeout_seconds"]), self.contract)
        except NoReply as exc:
            result = {"status": "no_reply", "reason": str(exc)}
        receipt = {
            "input_id": input_id, "input_sha256": input_sha256, "contract_sha256": self.contract_sha256,
            "weights": weights, "request_sha256": canonical_sha256(request), "started_at": started.isoformat(),
            "seconds": round(time.monotonic() - clock, 3),
            **{name: self.contract[name] for name in (
                "runtime", "prompt_sha256", "rendered_probe_sha256", "reasoning_effort", "temperature", "seed",
                "context_tokens", "max_output_tokens")}, **result}
        jsonl.append(self.output, receipt, private=True)
        if receipt["status"] in FINAL:
            self.done[input_sha256] = receipt
        return receipt


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    command = parser.add_subparsers(dest="command", required=True).add_parser("observe")
    command.add_argument("--server", required=True)
    command.add_argument("--prompt", type=Path, required=True)
    command.add_argument("--reasoning-effort", required=True)
    command.add_argument("--hashes", type=Path, required=True)
    command.add_argument("weights", type=Path, nargs="+")
    args = parser.parse_args(argv)
    print(json.dumps(observe(LocalServer(args.server), args.weights, args.hashes, args.prompt.read_bytes(),
                             args.reasoning_effort), indent=1))


if __name__ == "__main__":
    main()
