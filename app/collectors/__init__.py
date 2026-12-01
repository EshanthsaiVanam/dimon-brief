"""Collector registry."""

from __future__ import annotations

from app.collectors.base import BaseCollector, Fetcher, SourceCollector
from app.collectors.factiva import FactivaCollector, FactivaPublicationCollector
from app.collectors.financial_times import FinancialTimesCollector
from app.collectors.ny_post import NYPostCollector
from app.collectors.ny_times import NYTimesCollector
from app.collectors.synthetic import SyntheticCollector
from app.collectors.washington_post import WashingtonPostCollector
from app.collectors.wsj import WSJCollector

COLLECTOR_CLASSES: dict[str, type[BaseCollector]] = {
    "ny_post": NYPostCollector,
    "washington_post": WashingtonPostCollector,
    "ny_times": NYTimesCollector,
    "wsj": WSJCollector,
    "financial_times": FinancialTimesCollector,
}

__all__ = [
    "COLLECTOR_CLASSES",
    "BaseCollector",
    "FactivaCollector",
    "FactivaPublicationCollector",
    "Fetcher",
    "FinancialTimesCollector",
    "NYPostCollector",
    "NYTimesCollector",
    "SourceCollector",
    "SyntheticCollector",
    "WSJCollector",
    "WashingtonPostCollector",
]
