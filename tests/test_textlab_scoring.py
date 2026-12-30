import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from engine.lib.provenance import canonical_sha256
from farm.textlab import recall, scoring
from server.local_model_client import ContractMismatch, NoReply, sha256_bytes


def test_capture_is_complete_grouped_and_outcome_blind(tmp_path):
    keys = [f"0000000001-14-{n:06d}" for n in range(3)]
    docs = ["a body", "exhibit"]
    (tmp_path / "text").mkdir()
    records = tmp_path / "records.jsonl"
    rows = [{"accession": k, "registration_sha256": "reg", "parser_version": scoring.fetch_8k.PARSER_VERSION,
             "parts_sha256": canonical_sha256(docs), "status": "ok", "form": "8-K", "sgml_acceptance": "20140317080000"}
            for k in keys]
    rows[-1]["status"] = "not_found"
    records.write_text("".join(json.dumps(row)+"\n" for row in rows))
    for key in keys[:2]:
        (tmp_path / "text" / f"{key}.json").write_text(json.dumps(docs))
    with pytest.raises(ContractMismatch):
        scoring.capture_index(records, set(keys), "other")
    with pytest.raises(ValueError, match="unfinished"):
        scoring.capture_index(records, {*keys, "not yet downloaded"}, "reg")
    index = scoring.capture_index(records, set(keys), "reg")

    class Model:
        def score(self, key, text):
            assert text == "\n\n".join(docs*2)
            return {"status": "scored", "score": 20, "input_id": key, "input_sha256": sha256_bytes(text.encode()),
                    "contract_sha256": "contract", "request_sha256": "request"}

    class GuardedRoot(type(Path())):
        def __truediv__(self, path):
            if path not in ["text", *(f"{k}.json" for k in keys)]:
                pytest.fail("scoring attempted access to a non-text artifact")
            return super().__truediv__(path)

    groups = {"joined": keys[:2], "absent": keys[2:]}
    scores, readable = scoring.score_groups(groups, index, GuardedRoot(tmp_path), Model())
    assert readable == set(keys[:2]) and [r["score"] for r in scores] == [None, 20]
    (tmp_path / "text" / f"{keys[0]}.json").write_text('["changed"]')
    with pytest.raises(ContractMismatch, match="hash"):
        scoring.score_groups(groups, index, tmp_path, Model())


def test_recall_uses_first_token_not_answer_key():
    event = {"date": "2014-04-12", "id": "x", "choices": ["a", "b", "c", "d"], "question": "Which?", "answer": "B"}
    seen = []

    def call(method, path, body, *args):
        if path == "/apply-template":
            assert "answer" not in body["messages"][0]["content"]
            return {"prompt": "render"}
        seen.append(body)
        return {"completion_probabilities": [{"top_logprobs": [
            {"token": letter, "logprob": -i-1} for i, letter in enumerate("DABC")]}]}

    client = SimpleNamespace(verify=lambda: None, contract={"timeout_seconds": 1}, contract_sha256="m",
                             request=lambda text: {"messages": [{"content": text}], "chat_template_kwargs": {}, "seed": 9},
                             server=SimpleNamespace(call=call))
    assert recall.first_token(client, event, ":")["answer"] == "D"
    assert seen[0]["prompt"] == "render:" and seen[0]["n_predict"] == 1
    client.server.call = lambda *args: {"prompt": "render", "completion_probabilities": []}
    with pytest.raises(NoReply):
        recall.first_token(client, event, ":")


def test_recall_requires_chance_equivalence_positive_control_and_complete_months():
    bank = [{"date": "2014-04-01", "id": i, "choices": list("WXYZ"), "answer": "A", "control": i == 120}
            for i in range(121)]
    answers = [{"id": i, "answer": "ABCD"[i % 4]} for i in range(121)]
    rule = dict(months=["2014-04"], minimum=100, alpha=.05, positive_minimum=.8, equivalence=.1)
    assert recall.assess(bank, answers, **rule)["passed"]
    assert not recall.assess(bank, answers[:-1]+[{"id": 120, "answer": "D"}], **rule)["passed"]
    assert not recall.assess(bank, [r | {"answer": "A"} for r in answers], **rule)["passed"]
    assert not recall.assess(bank, answers, **(rule | {"minimum": 121}))["passed"]
