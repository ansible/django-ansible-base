"""
Idempotent helpers for registering prometheus_client metrics.

Metrics registered via these functions are stored in a module-level dict so that
re-registration (e.g. on module reload in tests) returns the existing instance
instead of raising ValueError from prometheus_client's global REGISTRY.

Pass ``registry`` explicitly to opt out of this caching and register into an
isolated CollectorRegistry — useful for test isolation.
"""

from threading import Lock
from typing import Sequence

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, Summary

_registry: dict = {}
_lock = Lock()
isolated_registry = CollectorRegistry()


def _get_or_create(cls, name: str, documentation: str, labels: Sequence[str], registry=None, **kwargs):
    if registry is not None:
        return cls(name, documentation, labelnames=list(labels), registry=registry, **kwargs)
    definition = (cls, documentation, tuple(labels), kwargs)
    with _lock:
        if name in _registry:
            previous, metric = _registry[name]
            if previous != definition:
                raise ValueError(f"Conflicting definitions for metric {name!r}")
            return metric
        metric = cls(name, documentation, labelnames=labels, **kwargs)
        isolated_registry.register(metric)
        _registry[name] = (definition, metric)
        return metric


def counter(name: str, documentation: str, labels: Sequence[str] = (), *, registry=None) -> Counter:
    """Get or create a Counter metric."""
    return _get_or_create(Counter, name, documentation, labels, registry=registry)


def gauge(name: str, documentation: str, labels: Sequence[str] = (), *, registry=None) -> Gauge:
    """Get or create a Gauge metric."""
    return _get_or_create(Gauge, name, documentation, labels, registry=registry)


def histogram(
    name: str,
    documentation: str,
    labels: Sequence[str] = (),
    *,
    buckets: Sequence[float] = Histogram.DEFAULT_BUCKETS,
    registry=None,
) -> Histogram:
    """Get or create a Histogram metric."""
    return _get_or_create(Histogram, name, documentation, labels, registry=registry, buckets=tuple(buckets))


def summary(name: str, documentation: str, labels: Sequence[str] = (), *, registry=None) -> Summary:
    """Get or create a Summary metric."""
    return _get_or_create(Summary, name, documentation, labels, registry=registry)
