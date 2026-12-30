"""Synthetic price-sensitive callback, independent of the golden contract fixture."""


def price_sensitive_strategy(features, parameters, seed, mode):
    rows = features.read_json("nodes/fixture.json")
    return {"positions": [] if parameters["_study_job"]["kind"] == "control" else [
        {"session": row["session"], "weight": min(1, row["score"] / 2)} for row in rows
    ]}
