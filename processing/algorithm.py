"""Compatibility shim: canonical algorithm lives in the self-contained integration."""
from custom_components.threadsense.core.algorithm import (
    LinkProcessor,
    aggregate_links,
    group_link_paths,
    infer_shadow_occupancy,
    robust_mad,
)

__all__ = [
    "LinkProcessor",
    "aggregate_links",
    "group_link_paths",
    "infer_shadow_occupancy",
    "robust_mad",
]
