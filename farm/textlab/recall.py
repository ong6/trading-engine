"""First-answer-token recall on frozen, dated multiple-choice facts. No market outcomes."""
from __future__ import annotations

import math
from collections import Counter

from engine.lib.provenance import canonical_sha256
from server.local_model_client import ContractMismatch, NoReply


def question(row: dict) -> str:
    return f"{row['date']}\n{row['question']}\n" + "\n".join(
        f"{letter}: {value}" for letter, value in zip("ABCD", row["choices"], strict=True))


def first_token(client, row: dict, suffix: str, system: str | None = None, expected_end: str = "") -> dict:
    """Render with the pinned runtime, then request the distribution at a fixed answer prefix."""
    client.verify()
    req = client.request(question(row))
    if system is not None:
        req["messages"][0] = {"role": "system", "content": system}
    rendered = client.server.call("POST", "/apply-template", {
        "messages": req["messages"], "chat_template_kwargs": req["chat_template_kwargs"]})["prompt"]
    if not rendered.endswith(expected_end):
        raise ContractMismatch("probe template did not end at the pinned answer boundary")
    body = {"prompt": rendered + suffix, "n_predict": 1, "n_probs": 100, "temperature": 0,
            "seed": req["seed"], "cache_prompt": False, "post_sampling_probs": False}
    result = client.server.call("POST", "/completion", body, client.contract["timeout_seconds"])
    probs = result.get("completion_probabilities", [])
    if len(probs) != 1:
        raise NoReply("missing first-token distribution")
    mass = Counter()
    for item in probs[0].get("top_logprobs", []):
        text = item["token"].strip()
        if text in ("A", "B", "C", "D"):
            mass[text] += math.exp(item["logprob"])
    if len(mass) != 4 or not all(math.isfinite(v) and v > 0 for v in mass.values()):
        raise NoReply("incomplete answer-token distribution")
    return {"id": row["id"], "request_sha256": canonical_sha256(body),
            "contract_sha256": client.contract_sha256, "probabilities": dict(mass),
            "answer": max(sorted(mass), key=mass.get)}


def assess(bank: list[dict], answers: list[dict], *, months: list[str], minimum: int,
           alpha: float, positive_minimum: float, equivalence: float) -> dict:
    """Require coverage, a working positive control, and an upper bound near chance."""
    by_id = {row["id"]: row for row in answers}
    if (not bank or len(answers) != len(by_id) or len(bank) != len(by_id)
            or {row["id"] for row in bank} != set(by_id)):
        raise ContractMismatch("probe response set differs")
    count, hits = Counter(), Counter()
    for row in bank:
        month = "control" if row["control"] else row["date"][:7]
        if len(set(row["choices"])) != 4 or row["answer"] not in list("ABCD"):
            raise ValueError("invalid probe bank")
        count[month] += 1
        hits[month] += by_id[row["id"]]["answer"] == row["answer"]
    if not months or set(count) != {*months, "control"} or min(count[m] for m in months) < minimum:
        return {"passed": False, "reason": "probe coverage"}
    def tail(n, outcomes, probability):
        return min(1., math.fsum(math.exp(math.lgamma(n+1)-math.lgamma(k+1)-math.lgamma(n-k+1)
                                         + k*math.log(probability)+(n-k)*math.log1p(-probability)) for k in outcomes))

    p = {m: tail(count[m], range(hits[m], count[m]+1), .25) for m in months}
    n, k = sum(count[m] for m in months), sum(hits[m] for m in months)
    low, upper = k/n, 1.
    for _ in range(48):
        if upper == low:
            break
        mid = (low+upper)/2
        if tail(n, range(k+1), mid) > alpha:
            low = mid
        else:
            upper = mid
    passed = (hits["control"]/count["control"] >= positive_minimum
              and min(p.values()) > alpha/len(months) and upper <= .25 + equivalence)
    return {"passed": bool(passed), "correct": dict(hits), "counts": dict(count), "monthly_p": p, "pooled_upper": upper}
