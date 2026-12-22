"""Run every agent data-capture stage and report aggregate failure."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from engine.lib.log import get_logger

from . import (
    agent_corporate_action_observations,
    agent_independent_price_evidence,
    agent_price_observations,
    agent_provider_responses,
)

CaptureMain = Callable[[list[str] | None], int]
CaptureStep = tuple[str, CaptureMain]
CAPTURE_STEPS: tuple[CaptureStep, ...] = (
    ("price_observations", agent_price_observations.main),
    ("corporate_action_observations", agent_corporate_action_observations.main),
    ("provider_responses", agent_provider_responses.main),
    ("independent_price_evidence", agent_independent_price_evidence.main),
)
log = get_logger("agent_data_capture")


def run(steps: Iterable[CaptureStep] = CAPTURE_STEPS) -> int:
    failures = []
    skipped = []
    for name, capture_main in steps:
        try:
            if (
                name == "independent_price_evidence"
                and not agent_independent_price_evidence.capture_enabled()
            ):
                skipped.append(name)
                log.warning(
                    "[agent-data-capture] step=%s status=skipped "
                    "reason=agent_shadow_paused_by_policy",
                    name,
                )
                continue
            log.info("[agent-data-capture] step=%s status=started", name)
            exit_code = capture_main(["capture"])
        except Exception:
            failures.append(name)
            log.exception("[agent-data-capture] step=%s status=failed", name)
            continue
        if exit_code:
            failures.append(name)
            log.error(
                "[agent-data-capture] step=%s status=failed exit_code=%d",
                name,
                exit_code,
            )
            continue
        log.info("[agent-data-capture] step=%s status=completed", name)
    suffix = f" skipped_steps={','.join(skipped)}" if skipped else ""
    if failures:
        log.error(
            "[agent-data-capture] status=failed failed_steps=%s%s",
            ",".join(failures),
            suffix,
        )
        return 1
    log.info("[agent-data-capture] status=completed%s", suffix)
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
