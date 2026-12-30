"""Inactive inventory-bound P16 deflation diagnostic; no registrations or writes."""
from statistics import mean, stdev, variance

from farm import p16_statistics as legacy


def evaluate(rows, *, candidate_trial_id, epoch_session, trial_inventory):
    """Derive dispersion from raw comparable rows, never a caller's summary.

    Preserve the original date, cost, horizon, minimum sample, within-series
    variance cutoff and probability calculation. The inventory still counts
    trials for which no comparable return stream is available.
    """
    dispersion = legacy.comparable_trial_variance(
        rows, candidate_trial_id=candidate_trial_id, epoch_session=epoch_session)
    excluded = dispersion["excluded"].copy()
    sharpes = {}
    for row in rows:
        name = row["trial_id"]
        if excluded.get(name) == "incompatible_dates_horizon_or_cost":
            continue
        values = list(map(float, row["returns"]))
        sd = stdev(values) if len(values) > 1 else 0.0
        if sd <= 1e-15:
            excluded[name] = "zero_variance"
        else:
            sharpes[name] = mean(values) / sd
            excluded.pop(name, None)
    if not sharpes.keys() <= set(trial_inventory.get("selection_trial_ids") or ()):
        raise ValueError("dispersion includes an uncounted trial")
    v = variance(sharpes.values()) if len(sharpes) >= 2 else None
    dispersion.update(status="available" if v else "dispersion_unavailable",
                      compatible_trial_ids=list(sharpes), compatible_trial_count=len(sharpes),
                      excluded=excluded, trial_sharpe_variance=v or None)
    sample = next(row["returns"] for row in rows if row["trial_id"] == candidate_trial_id)
    result = legacy.deflated_sharpe(
        sample, trial_inventory=trial_inventory, dispersion=dispersion,
        candidate_trial_id=candidate_trial_id, observation_dates=dispersion["observation_dates"],
        epoch_session=epoch_session, horizon=dispersion["horizon"], cost_basis=dispersion["cost_basis"])
    if candidate_trial_id not in sharpes and result["status"] == "available":
        raise ValueError("candidate has no measurable Sharpe")
    return {**result, "diagnostic_version": "inventory-bound-v2"}
