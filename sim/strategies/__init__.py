"""Strategy registry: maps a config's `strategy` name to its Strategy class."""
from __future__ import annotations

from importlib import import_module

from .agent_only_policy import AgentOnlyPolicy
from .base import Order, PortfolioView, Strategy
from .discretionary import Discretionary
from .dual_momentum import DualMomentum
from .ew_benchmark import EwBenchmark
from .ew_dd_throttle import EwDdThrottle
from .ew_gross_voltarget import EwGrossVolTarget
from .ew_sector_capped import EwSectorCapped
from .ew_static_exposure import EwStaticExposure
from .ew_trend_gated import EwTrendGated
from .ew_voltarget import EwVolTarget
from .high_52wk import High52Week
from .low_vol import LowVol
from .macro_composite import MacroComposite
from .momo_stopped import MomoStopped
from .mr_overlay import MrOverlay
from .multi_asset_trend import MultiAssetTrend
from .pead_ear import PeadEar
from .sector_momentum import SectorMomentum
from .sleeve_alloc import SleeveAlloc
from .spy_benchmark import SpyBenchmark
from .template_top5 import TemplateTop5
from .template_top10_banded import TemplateTop10Banded
from .turtle_breakout import TurtleBreakout
from .xs_momentum_12_1 import XsMomentum121
from .xs_reversal_1m import XsReversal1m

REGISTRY: dict[str, type[Strategy]] = {
    "agent_only_policy": AgentOnlyPolicy,
    "discretionary": Discretionary,
    "template_top5": TemplateTop5,
    "template_top10_banded": TemplateTop10Banded,
    "dual_momentum": DualMomentum,
    "mr_overlay": MrOverlay,
    "ew_benchmark": EwBenchmark,
    "ew_voltarget": EwVolTarget,
    "ew_trend_gated": EwTrendGated,
    # Three 2026-08-20 drawdown candidates. They are WALK-FORWARD
    # CANDIDATES, not league books: registering a class here does not
    # create a `portfolios` row, and a candidate becomes a book only when
    # a human pre-registers it in configs.py with an expectation and a
    # kill criterion. Charters live in docs/charters/.
    "ew_gross_voltarget": EwGrossVolTarget,
    "ew_static_exposure": EwStaticExposure,
    "ew_sector_capped": EwSectorCapped,
    "ew_dd_throttle": EwDdThrottle,
    "spy_benchmark": SpyBenchmark,
    "turtle_breakout": TurtleBreakout,
    "momo_stopped": MomoStopped,
    "sector_momentum": SectorMomentum,
    "low_vol": LowVol,
    "macro_composite": MacroComposite,
    "high_52wk": High52Week,
    "pead_ear": PeadEar,
    "sleeve_alloc": SleeveAlloc,
    # 2026-09-02 gap-fillers (docs/evaluation-2026-09-02.md §5): the unscreened
    # momentum CONTROL, a one-month reversal book, and a multi-asset TSMOM
    # sleeve. Charters in docs/charters/, pre-registrations in configs.py.
    "xs_momentum_12_1": XsMomentum121,
    "xs_reversal_1m": XsReversal1m,
    "multi_asset_trend": MultiAssetTrend,
}


# Optional pluggable strategies loaded lazily so agent/LLM flows stay outside
# the core deterministic and P15 frozen import closures.
OPTIONAL_STRATEGIES: dict[str, tuple[str, str]] = {
    "agent_scored": ("sim.strategies.agent_scored", "AgentScoredStrategy"),
}


def register_strategy(name: str, strategy_cls: type[Strategy]) -> None:
    """Register an external or experimental strategy class without editing core files."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("strategy name must be a nonempty string")
    REGISTRY[name] = strategy_cls


def get_strategy(name: str) -> Strategy:
    if name in REGISTRY:
        return REGISTRY[name]()
    if name in OPTIONAL_STRATEGIES:
        module_name, attr = OPTIONAL_STRATEGIES[name]
        cls = getattr(import_module(module_name), attr)
        return cls()
    raise KeyError(name)


__all__ = [
    "Order",
    "PortfolioView",
    "Strategy",
    "REGISTRY",
    "OPTIONAL_STRATEGIES",
    "register_strategy",
    "get_strategy",
]
