#!/usr/bin/env python3
"""Right-sizing reporter for k8s-finops-guardrails.

Queries Prometheus (cAdvisor usage + kube-state-metrics requests/labels),
compares p95 usage with configured requests, flags waste, estimates monthly
savings using the same local price book configured in OpenCost, and writes:

* a concise Markdown report
* per-workload Kubernetes strategic merge patches for over-provisioned
  workloads and workloads with missing requests

Only the Python standard library is required.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

REQUIRED_LABELS = ("team", "cost-center", "env")
MIB = 1024.0 * 1024.0
GIB = 1024.0 * MIB
PATCHABLE_KINDS = {"Deployment", "StatefulSet", "DaemonSet"}
DURATION_RE = re.compile(r"^([1-9][0-9]*)(s|m|h|d)$")
NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
KIND_API_VERSIONS = {
    "Deployment": "apps/v1",
    "StatefulSet": "apps/v1",
    "DaemonSet": "apps/v1",
    "Job": "batch/v1",
    "CronJob": "batch/v1",
}


class ReporterError(RuntimeError):
    """A user-facing error (bad arguments, Prometheus unreachable, ...)."""


# ---------------------------------------------------------------------------
# Configuration and data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReporterConfig:
    prometheus_url: str = "http://127.0.0.1:19090"
    namespaces: tuple[str, ...] = ("team-checkout", "team-analytics")
    window: str = "15m"
    step: str = "30s"
    rate_window: str = "2m"
    currency: str = "EUR"
    cpu_rate_per_core_hour: float = 0.025
    memory_rate_per_gib_hour: float = 0.004
    hours_per_month: float = 730.0
    cpu_headroom: float = 1.3
    memory_headroom: float = 1.3
    memory_overhead_mib: float = 16.0
    min_cpu_millicores: int = 25
    min_memory_mib: int = 32
    cpu_round_millicores: int = 10
    memory_round_mib: int = 16
    limit_ratio: float = 2.0
    min_monthly_savings: float = 2.0
    overprovision_ratio: float = 2.0
    timeout_seconds: float = 10.0


@dataclass
class ContainerStats:
    """Metrics for one container in one running pod."""

    namespace: str
    pod: str
    container: str
    cpu_request_cores: float | None = None
    memory_request_bytes: float | None = None
    p95_cpu_cores: float | None = None
    p95_memory_bytes: float | None = None
    pod_labels: dict[str, str] = field(default_factory=dict)
    namespace_labels: dict[str, str] = field(default_factory=dict)


@dataclass
class ContainerSizing:
    name: str
    pod_count: int
    cpu_request_m: float | None
    memory_request_mib: float | None
    cpu_p95_m: float | None
    memory_p95_mib: float | None
    rec_cpu_m: int | None
    rec_cpu_limit_m: int | None
    rec_memory_mib: int | None
    rec_memory_limit_mib: int | None
    status: str
    allocated_cost: float
    recommended_cost: float | None
    monthly_savings: float | None
    missing_resources: list[str] = field(default_factory=list)
    has_usage: bool = False


@dataclass
class WorkloadSizing:
    namespace: str
    kind: str
    name: str
    team: str
    cost_center: str
    env: str
    pod_count: int
    containers: list[ContainerSizing]
    status: str
    labels_missing: list[str]
    allocated_cost: float
    recommended_cost: float | None
    monthly_savings: float | None
    requested_cpu_m: float | None
    p95_cpu_m: float | None
    rec_cpu_m: int | None
    requested_memory_mib: float | None
    p95_memory_mib: float | None
    rec_memory_mib: int | None


@dataclass
class TeamSummary:
    team: str
    cost_center: str
    env: str
    workloads: int
    overprovisioned: int
    missing_requests: int
    label_gaps: int
    allocated_cost: float
    potential_savings: float


# ---------------------------------------------------------------------------
# Small pure helpers (unit-tested)
# ---------------------------------------------------------------------------


def parse_duration_seconds(value: str) -> int:
    """Parse a PromQL-style duration such as 30s, 15m, 6h or 1d."""

    match = DURATION_RE.match(value)
    if not match:
        raise ValueError(
            f"invalid duration {value!r}; expected a positive integer followed by s, m, h or d"
        )
    return int(match.group(1)) * DURATION_UNITS[match.group(2)]


def validate_config(config: ReporterConfig) -> None:
    window = parse_duration_seconds(config.window)
    step = parse_duration_seconds(config.step)
    rate_window = parse_duration_seconds(config.rate_window)
    if step > window:
        raise ValueError("--step must not be greater than --window")
    if rate_window > window:
        raise ValueError("--rate-window must not be greater than --window")
    if not config.namespaces:
        raise ValueError("at least one namespace is required")
    for namespace in config.namespaces:
        if not NAMESPACE_RE.match(namespace):
            raise ValueError(f"invalid namespace name: {namespace!r}")
    if config.currency not in {"EUR", "USD"}:
        raise ValueError("currency must be EUR or USD")
    if config.cpu_rate_per_core_hour < 0 or config.memory_rate_per_gib_hour < 0:
        raise ValueError("pricing rates must be non-negative")
    if config.hours_per_month <= 0:
        raise ValueError("--hours-per-month must be positive")
    if config.cpu_headroom < 1.0 or config.memory_headroom < 1.0:
        raise ValueError("headroom multipliers must be at least 1.0")
    if config.memory_overhead_mib < 0:
        raise ValueError("--memory-overhead-mib must be non-negative")
    if config.min_cpu_millicores <= 0 or config.min_memory_mib <= 0:
        raise ValueError("minimum recommendations must be positive")
    if config.cpu_round_millicores <= 0 or config.memory_round_mib <= 0:
        raise ValueError("rounding steps must be positive")
    if not 1.0 <= config.limit_ratio <= 4.0:
        raise ValueError("--limit-ratio must be between 1.0 and 4.0 (the bounds guardrail)")
    if config.min_monthly_savings < 0 or config.overprovision_ratio <= 0:
        raise ValueError("savings threshold and over-provision ratio must be positive")
    if config.timeout_seconds <= 0:
        raise ValueError("--timeout must be positive")


def sanitize_label_name(label: str) -> str:
    """Mirror kube-state-metrics label sanitisation (cost-center -> cost_center)."""

    return re.sub(r"[^a-zA-Z0-9_]", "_", label)


def namespace_matcher(namespaces: Sequence[str]) -> str:
    """Build a safe PromQL regex value for validated namespace names."""

    for namespace in namespaces:
        if not NAMESPACE_RE.match(namespace):
            raise ValueError(f"invalid namespace name: {namespace!r}")
    return "|".join(namespaces)


def ceil_to_step(value: float, step: int) -> int:
    """Round a positive value up to the next multiple of step."""

    if step <= 0:
        raise ValueError("step must be positive")
    if value <= 0:
        return 0
    return int(math.ceil((value / step) - 1e-9) * step)


def recommend_cpu_millicores(
    p95_cores: float,
    headroom: float = 1.3,
    minimum_millicores: int = 25,
    round_millicores: int = 10,
) -> int:
    """Recommended CPU request in millicores from a p95 usage in cores."""

    p95_millicores = max(0.0, p95_cores) * 1000.0
    target = p95_millicores * headroom
    return max(minimum_millicores, ceil_to_step(target, round_millicores))


def recommend_memory_mib(
    p95_bytes: float,
    headroom: float = 1.3,
    overhead_mib: float = 16.0,
    minimum_mib: int = 32,
    round_mib: int = 16,
) -> int:
    """Recommended memory request in MiB from p95 working-set bytes."""

    p95_mib = max(0.0, p95_bytes) / MIB
    target = p95_mib * headroom + overhead_mib
    return max(minimum_mib, ceil_to_step(target, round_mib))


def limit_for_request(request: int, ratio: float, step: int) -> int:
    """Recommended limit: request × ratio, rounded up to a whole step."""

    return max(step, ceil_to_step(request * ratio, step))


def monthly_cost(
    cpu_millicores: float | None,
    memory_mib: float | None,
    cpu_rate_per_core_hour: float,
    memory_rate_per_gib_hour: float,
    hours_per_month: float,
    copies: int = 1,
) -> float:
    """Allocated monthly cost for a request (missing components cost zero)."""

    cpu_cores = (cpu_millicores or 0.0) / 1000.0
    memory_gib = (memory_mib or 0.0) / 1024.0
    hourly = (
        cpu_cores * cpu_rate_per_core_hour
        + memory_gib * memory_rate_per_gib_hour
    )
    return hourly * hours_per_month * max(0, copies)


def build_queries(
    namespaces: Sequence[str],
    window: str,
    step: str,
    rate_window: str,
) -> dict[str, str]:
    """Build every PromQL query used by the reporter."""

    ns = namespace_matcher(namespaces)
    selector = f'namespace=~"{ns}"'
    # OpenCost also republishes kube-state-metrics series on its own /metrics
    # endpoint. Restrict KSM queries to the kube-state-metrics job so each
    # container is counted once.
    ksm_selector = f'{selector},job="kube-state-metrics"'

    running = f'kube_pod_container_status_running{{{ksm_selector}}} == 1'
    cpu_requests = (
        f'kube_pod_container_resource_requests{{{ksm_selector},resource="cpu"}}'
    )
    memory_requests = (
        f'kube_pod_container_resource_requests{{{ksm_selector},resource="memory"}}'
    )
    cpu_p95 = (
        "max by (namespace, pod, container) ("
        "quantile_over_time(0.95, "
        f'rate(container_cpu_usage_seconds_total{{{selector},container!="",container!="POD"}}'
        f"[{rate_window}])[{window}:{step}]))"
    )
    memory_p95 = (
        "max by (namespace, pod, container) ("
        "quantile_over_time(0.95, "
        f'container_memory_working_set_bytes{{{selector},container!="",container!="POD"}}'
        f"[{window}:{step}]))"
    )
    return {
        "running": running,
        "cpu_requests": cpu_requests,
        "memory_requests": memory_requests,
        "cpu_p95": cpu_p95,
        "memory_p95": memory_p95,
        "pod_owners": f"kube_pod_owner{{{ksm_selector}}}",
        "replicaset_owners": f"kube_replicaset_owner{{{ksm_selector}}}",
        "pod_labels": f"kube_pod_labels{{{ksm_selector}}}",
        "namespace_labels": f"kube_namespace_labels{{{ksm_selector}}}",
    }


# ---------------------------------------------------------------------------
# Prometheus client
# ---------------------------------------------------------------------------


class PrometheusClient:
    """Minimal Prometheus instant-query client using urllib."""

    def __init__(self, base_url: str, timeout_seconds: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def query(self, promql: str) -> list[dict]:
        params = urllib.parse.urlencode({"query": promql})
        url = f"{self.base_url}/api/v1/query?{params}"
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "k8s-finops-guardrails-reporter/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise ReporterError(
                f"cannot query Prometheus at {self.base_url}: {exc}. "
                "Is Prometheus reachable (try: task status)?"
            ) from exc
        if payload.get("status") != "success":
            error = payload.get("error") or payload.get("errorType") or "unknown error"
            raise ReporterError(f"Prometheus query failed: {error}")
        data = payload.get("data") or {}
        result = data.get("result")
        if data.get("resultType") != "vector" or not isinstance(result, list):
            raise ReporterError("Prometheus returned an unexpected result type")
        return result


def vector_records(result: Iterable[dict]) -> list[tuple[dict[str, str], float]]:
    """Extract finite (metric labels, value) pairs from a Prometheus vector."""

    records: list[tuple[dict[str, str], float]] = []
    for item in result:
        metric = item.get("metric")
        value = item.get("value")
        if not isinstance(metric, dict) or not isinstance(value, list) or len(value) != 2:
            continue
        try:
            number = float(value[1])
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            records.append((metric, number))
    return records


def _container_key(metric: dict[str, str]) -> tuple[str, str, str] | None:
    namespace = metric.get("namespace", "")
    pod = metric.get("pod", "")
    container = metric.get("container", "")
    if not namespace or not pod or not container:
        return None
    return namespace, pod, container


def _series_map(result: Iterable[dict]) -> dict[tuple[str, str, str], float]:
    """Map container keys to a value; maximum wins on duplicate series."""

    mapped: dict[tuple[str, str, str], float] = {}
    for metric, number in vector_records(result):
        key = _container_key(metric)
        if key is None:
            continue
        mapped[key] = max(number, mapped.get(key, number))
    return mapped


def _required_labels_from_ksm(metric: dict[str, str]) -> dict[str, str]:
    labels: dict[str, str] = {}
    for label in REQUIRED_LABELS:
        value = metric.get(f"label_{sanitize_label_name(label)}", "")
        if isinstance(value, str) and value.strip():
            labels[label] = value.strip()
    return labels


def _owner_from_metric(metric: dict[str, str]) -> tuple[str, str] | None:
    if metric.get("owner_is_controller", "true").lower() == "false":
        return None
    kind = metric.get("owner_kind", "").strip()
    name = metric.get("owner_name", "").strip()
    if kind and name:
        return kind, name
    return None


def _pod_owners(result: Iterable[dict]) -> dict[tuple[str, str], tuple[str, str]]:
    owners: dict[tuple[str, str], tuple[str, str]] = {}
    for metric, _number in vector_records(result):
        namespace = metric.get("namespace", "")
        pod = metric.get("pod", "")
        owner = _owner_from_metric(metric)
        if namespace and pod and owner:
            # Prefer a known controller kind if the API exposes more than one
            # owner series for the same pod.
            existing = owners.get((namespace, pod))
            if existing is None or existing[0] not in {"ReplicaSet", *PATCHABLE_KINDS}:
                owners[(namespace, pod)] = owner
    return owners


def _replicaset_owners(result: Iterable[dict]) -> dict[tuple[str, str], tuple[str, str]]:
    owners: dict[tuple[str, str], tuple[str, str]] = {}
    for metric, _number in vector_records(result):
        namespace = metric.get("namespace", "")
        replicaset = metric.get("replicaset", "")
        owner = _owner_from_metric(metric)
        if namespace and replicaset and owner:
            owners[(namespace, replicaset)] = owner
    return owners


def resolve_owner(
    namespace: str,
    pod: str,
    direct_owners: dict[tuple[str, str], tuple[str, str]],
    replicaset_owners: dict[tuple[str, str], tuple[str, str]],
) -> tuple[str, str]:
    """Resolve a pod to its top-level workload (ReplicaSet -> Deployment)."""

    owner = direct_owners.get((namespace, pod))
    if owner is None:
        return "Pod", pod
    kind, name = owner
    if kind == "ReplicaSet":
        parent = replicaset_owners.get((namespace, name))
        if parent is not None:
            return parent
    return kind, name


def _pod_label_map(
    result: Iterable[dict],
) -> dict[tuple[str, str], dict[str, str]]:
    labels: dict[tuple[str, str], dict[str, str]] = {}
    for metric, _number in vector_records(result):
        namespace = metric.get("namespace", "")
        pod = metric.get("pod", "")
        if namespace and pod:
            labels[(namespace, pod)] = _required_labels_from_ksm(metric)
    return labels


def _namespace_label_map(result: Iterable[dict]) -> dict[str, dict[str, str]]:
    labels: dict[str, dict[str, str]] = {}
    for metric, _number in vector_records(result):
        namespace = metric.get("namespace", "")
        if namespace:
            labels[namespace] = _required_labels_from_ksm(metric)
    return labels


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def size_container(
    container_name: str,
    pods: Sequence[ContainerStats],
    config: ReporterConfig,
) -> ContainerSizing:
    """Turn per-pod metrics for one container into a recommendation."""

    if not pods:
        raise ValueError("cannot size a container with no pods")
    pod_count = len(pods)

    cpu_requests = [stat.cpu_request_cores for stat in pods]
    memory_requests = [stat.memory_request_bytes for stat in pods]
    cpu_usage = [stat.p95_cpu_cores for stat in pods]
    memory_usage = [stat.p95_memory_bytes for stat in pods]

    cpu_request_cores = (
        max(value for value in cpu_requests if value is not None)
        if all(value is not None for value in cpu_requests)
        else None
    )
    memory_request_bytes = (
        max(value for value in memory_requests if value is not None)
        if all(value is not None for value in memory_requests)
        else None
    )
    cpu_p95_cores = (
        max(max(value, 0.0) for value in cpu_usage if value is not None)
        if all(value is not None for value in cpu_usage)
        else None
    )
    memory_p95_bytes = (
        max(max(value, 0.0) for value in memory_usage if value is not None)
        if all(value is not None for value in memory_usage)
        else None
    )

    if cpu_request_cores is not None and cpu_request_cores <= 0:
        cpu_request_cores = None
    if memory_request_bytes is not None and memory_request_bytes <= 0:
        memory_request_bytes = None

    cpu_request_m = cpu_request_cores * 1000.0 if cpu_request_cores is not None else None
    memory_request_mib = (
        memory_request_bytes / MIB if memory_request_bytes is not None else None
    )
    cpu_p95_m = cpu_p95_cores * 1000.0 if cpu_p95_cores is not None else None
    memory_p95_mib = memory_p95_bytes / MIB if memory_p95_bytes is not None else None

    missing_resources: list[str] = []
    if cpu_request_m is None:
        missing_resources.append("cpu request")
    if memory_request_mib is None:
        missing_resources.append("memory request")

    allocated_cost = monthly_cost(
        cpu_request_m,
        memory_request_mib,
        config.cpu_rate_per_core_hour,
        config.memory_rate_per_gib_hour,
        config.hours_per_month,
        copies=pod_count,
    )

    has_usage = cpu_p95_cores is not None and memory_p95_bytes is not None
    rec_cpu_m: int | None = None
    rec_cpu_limit_m: int | None = None
    rec_memory_mib: int | None = None
    rec_memory_limit_mib: int | None = None
    recommended_cost: float | None = None

    if has_usage:
        rec_cpu_m = recommend_cpu_millicores(
            cpu_p95_cores or 0.0,
            headroom=config.cpu_headroom,
            minimum_millicores=config.min_cpu_millicores,
            round_millicores=config.cpu_round_millicores,
        )
        rec_memory_mib = recommend_memory_mib(
            memory_p95_bytes or 0.0,
            headroom=config.memory_headroom,
            overhead_mib=config.memory_overhead_mib,
            minimum_mib=config.min_memory_mib,
            round_mib=config.memory_round_mib,
        )
        rec_cpu_limit_m = limit_for_request(
            rec_cpu_m, config.limit_ratio, config.cpu_round_millicores
        )
        rec_memory_limit_mib = limit_for_request(
            rec_memory_mib, config.limit_ratio, config.memory_round_mib
        )
        recommended_cost = monthly_cost(
            rec_cpu_m,
            rec_memory_mib,
            config.cpu_rate_per_core_hour,
            config.memory_rate_per_gib_hour,
            config.hours_per_month,
            copies=pod_count,
        )

    if missing_resources:
        status = "MISSING_REQUESTS"
        monthly_savings: float | None = None
    elif not has_usage:
        status = "INSUFFICIENT_DATA"
        recommended_cost = None
        monthly_savings = None
    else:
        assert cpu_request_m is not None
        assert memory_request_mib is not None
        assert cpu_p95_m is not None
        assert memory_p95_mib is not None
        assert recommended_cost is not None
        cpu_ratio = (
            cpu_request_m / cpu_p95_m if cpu_p95_m > 0 else math.inf
        )
        memory_ratio = (
            memory_request_mib / memory_p95_mib if memory_p95_mib > 0 else math.inf
        )
        savings = allocated_cost - recommended_cost
        if (
            savings >= config.min_monthly_savings
            and (
                cpu_ratio >= config.overprovision_ratio
                or memory_ratio >= config.overprovision_ratio
            )
        ):
            status = "OVERPROVISIONED"
            monthly_savings = savings
        else:
            status = "OK"
            monthly_savings = 0.0

    return ContainerSizing(
        name=container_name,
        pod_count=pod_count,
        cpu_request_m=cpu_request_m,
        memory_request_mib=memory_request_mib,
        cpu_p95_m=cpu_p95_m,
        memory_p95_mib=memory_p95_mib,
        rec_cpu_m=rec_cpu_m,
        rec_cpu_limit_m=rec_cpu_limit_m,
        rec_memory_mib=rec_memory_mib,
        rec_memory_limit_mib=rec_memory_limit_mib,
        status=status,
        allocated_cost=allocated_cost,
        recommended_cost=recommended_cost,
        monthly_savings=monthly_savings,
        missing_resources=missing_resources,
        has_usage=has_usage,
    )


def _sum_or_none(values: Iterable[float | None]) -> float | None:
    values = list(values)
    if not values or any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def _sum_or_none_int(values: Iterable[int | None]) -> int | None:
    total = _sum_or_none(values)
    return None if total is None else int(total)


def build_workload_sizing(
    namespace: str,
    kind: str,
    name: str,
    stats: Sequence[ContainerStats],
    config: ReporterConfig,
) -> WorkloadSizing:
    """Aggregate all replicas/containers of one workload."""

    ordered_stats = sorted(stats, key=lambda item: (item.pod, item.container))
    pods_by_container: dict[str, list[ContainerStats]] = defaultdict(list)
    for stat in ordered_stats:
        pods_by_container[stat.container].append(stat)

    containers = [
        size_container(container_name, pod_stats, config)
        for container_name, pod_stats in sorted(pods_by_container.items())
    ]
    pod_count = len({stat.pod for stat in ordered_stats})

    # Preserve pod-level label information. A missing pod label is a
    # chargeback guardrail gap even when the namespace label provides a
    # fallback for attribution.
    labels_missing = sorted(
        {
            label
            for stat in ordered_stats
            for label in REQUIRED_LABELS
            if not stat.pod_labels.get(label, "").strip()
        }
    )
    namespace_labels: dict[str, str] = {}
    for stat in ordered_stats:
        if stat.namespace_labels:
            namespace_labels = stat.namespace_labels
            break

    def attributed(label: str) -> str:
        for stat in ordered_stats:
            value = stat.pod_labels.get(label, "").strip()
            if value:
                return value
        value = namespace_labels.get(label, "").strip()
        return value or "unknown"

    statuses = {container.status for container in containers}
    if "MISSING_REQUESTS" in statuses:
        status = "MISSING_REQUESTS"
    elif "OVERPROVISIONED" in statuses:
        status = "OVERPROVISIONED"
    elif "INSUFFICIENT_DATA" in statuses:
        status = "INSUFFICIENT_DATA"
    else:
        status = "OK"

    allocated_cost = sum(container.allocated_cost for container in containers)
    recommended_cost = _sum_or_none(
        container.recommended_cost for container in containers
    )
    if status in {"MISSING_REQUESTS", "INSUFFICIENT_DATA"}:
        monthly_savings: float | None = None
        recommended_cost = None
    else:
        monthly_savings = sum(
            container.monthly_savings or 0.0 for container in containers
        )

    return WorkloadSizing(
        namespace=namespace,
        kind=kind,
        name=name,
        team=attributed("team"),
        cost_center=attributed("cost-center"),
        env=attributed("env"),
        pod_count=pod_count,
        containers=containers,
        status=status,
        labels_missing=labels_missing,
        allocated_cost=allocated_cost,
        recommended_cost=recommended_cost,
        monthly_savings=monthly_savings,
        requested_cpu_m=_sum_or_none(container.cpu_request_m for container in containers),
        p95_cpu_m=_sum_or_none(container.cpu_p95_m for container in containers),
        rec_cpu_m=_sum_or_none_int(container.rec_cpu_m for container in containers),
        requested_memory_mib=_sum_or_none(
            container.memory_request_mib for container in containers
        ),
        p95_memory_mib=_sum_or_none(
            container.memory_p95_mib for container in containers
        ),
        rec_memory_mib=_sum_or_none_int(
            container.rec_memory_mib for container in containers
        ),
    )


def collect_workloads(
    client: PrometheusClient,
    config: ReporterConfig,
) -> list[WorkloadSizing]:
    """Query Prometheus and build workload sizing records."""

    queries = build_queries(
        config.namespaces, config.window, config.step, config.rate_window
    )

    running_keys: set[tuple[str, str, str]] = set()
    for metric, _number in vector_records(client.query(queries["running"])):
        key = _container_key(metric)
        if key is not None:
            running_keys.add(key)

    if not running_keys:
        namespaces = ", ".join(config.namespaces)
        raise ReporterError(
            f"no running containers found in namespaces: {namespaces}. "
            "Have the workloads been deployed and scraped by Prometheus yet? "
            "Try: task workloads:apply"
        )

    cpu_requests = _series_map(client.query(queries["cpu_requests"]))
    memory_requests = _series_map(client.query(queries["memory_requests"]))
    cpu_p95 = _series_map(client.query(queries["cpu_p95"]))
    memory_p95 = _series_map(client.query(queries["memory_p95"]))

    direct_owners = _pod_owners(client.query(queries["pod_owners"]))
    replicaset_owners = _replicaset_owners(client.query(queries["replicaset_owners"]))
    pod_labels = _pod_label_map(client.query(queries["pod_labels"]))
    namespace_labels = _namespace_label_map(client.query(queries["namespace_labels"]))

    grouped: dict[tuple[str, str, str], list[ContainerStats]] = defaultdict(list)
    for namespace, pod, container in sorted(running_keys):
        cpu_request = cpu_requests.get((namespace, pod, container))
        memory_request = memory_requests.get((namespace, pod, container))
        p95_cpu = cpu_p95.get((namespace, pod, container))
        p95_memory = memory_p95.get((namespace, pod, container))
        owner_kind, owner_name = resolve_owner(
            namespace, pod, direct_owners, replicaset_owners
        )
        grouped[(namespace, owner_kind, owner_name)].append(
            ContainerStats(
                namespace=namespace,
                pod=pod,
                container=container,
                cpu_request_cores=cpu_request,
                memory_request_bytes=memory_request,
                p95_cpu_cores=p95_cpu,
                p95_memory_bytes=p95_memory,
                pod_labels=pod_labels.get((namespace, pod), {}),
                namespace_labels=namespace_labels.get(namespace, {}),
            )
        )

    workloads = [
        build_workload_sizing(namespace, kind, name, stats, config)
        for (namespace, kind, name), stats in grouped.items()
    ]
    return sort_workloads(workloads)


def sort_workloads(workloads: Sequence[WorkloadSizing]) -> list[WorkloadSizing]:
    priority = {
        "OVERPROVISIONED": 0,
        "MISSING_REQUESTS": 1,
        "INSUFFICIENT_DATA": 2,
        "OK": 3,
    }
    return sorted(
        workloads,
        key=lambda workload: (
            priority.get(workload.status, 9),
            -(workload.monthly_savings or 0.0),
            -workload.allocated_cost,
            workload.namespace,
            workload.name,
        ),
    )


def summarize_teams(workloads: Sequence[WorkloadSizing]) -> list[TeamSummary]:
    grouped: dict[tuple[str, str, str], list[WorkloadSizing]] = defaultdict(list)
    for workload in workloads:
        grouped[(workload.team, workload.cost_center, workload.env)].append(workload)

    summaries: list[TeamSummary] = []
    for (team, cost_center, env), team_workloads in sorted(grouped.items()):
        summaries.append(
            TeamSummary(
                team=team,
                cost_center=cost_center,
                env=env,
                workloads=len(team_workloads),
                overprovisioned=sum(
                    1 for workload in team_workloads if workload.status == "OVERPROVISIONED"
                ),
                missing_requests=sum(
                    1 for workload in team_workloads if workload.status == "MISSING_REQUESTS"
                ),
                label_gaps=sum(1 for workload in team_workloads if workload.labels_missing),
                allocated_cost=sum(workload.allocated_cost for workload in team_workloads),
                potential_savings=sum(
                    workload.monthly_savings or 0.0
                    for workload in team_workloads
                    if workload.monthly_savings is not None
                ),
            )
        )
    return summaries


# ---------------------------------------------------------------------------
# Patch generation
# ---------------------------------------------------------------------------


def patch_container_resources(
    workload: WorkloadSizing,
    *,
    missing_requests: bool = False,
) -> list[ContainerSizing]:
    """Select containers that need a patch, with complete recommendations."""

    selected: list[ContainerSizing] = []
    for container in workload.containers:
        if (
            container.rec_cpu_m is None
            or container.rec_memory_mib is None
            or container.rec_cpu_limit_m is None
            or container.rec_memory_limit_mib is None
        ):
            continue
        if missing_requests:
            if container.status == "MISSING_REQUESTS":
                selected.append(container)
        elif container.status == "OVERPROVISIONED":
            selected.append(container)
    return selected


def patch_filename(workload: WorkloadSizing) -> str:
    raw = f"{workload.namespace}-{workload.kind.lower()}-{workload.name}.yaml"
    return re.sub(r"[^a-z0-9._-]+", "-", raw.lower()).strip("-")


def patch_command(workload: WorkloadSizing, patch_path: str) -> str:
    kind = workload.kind.lower()
    command = (
        f"kubectl patch {kind} {workload.name} -n {workload.namespace} "
        f"--type=strategic --patch-file {patch_path}"
    )
    if workload.kind not in KIND_API_VERSIONS:
        command = (
            f"# {workload.kind} is not a supported patch target; review manually\n"
        )
    return command


def build_patch_document(
    workload: WorkloadSizing,
    containers: Sequence[ContainerSizing],
    patch_path: str,
) -> str:
    """Render a strategic merge patch as YAML without external dependencies."""

    if workload.kind not in KIND_API_VERSIONS:
        raise ValueError(f"unsupported patch kind: {workload.kind}")
    if not containers:
        raise ValueError("a patch needs at least one container")
    api_version = KIND_API_VERSIONS[workload.kind]
    lines = [
        f"# Strategic merge patch generated by k8s-finops-guardrails "
        f"for {workload.kind} {workload.namespace}/{workload.name}",
        "# Review before applying. Apply with:",
        f"#   {patch_command(workload, patch_path)}",
        f"apiVersion: {api_version}",
        f"kind: {workload.kind}",
        "metadata:",
        f"  name: {workload.name}",
        f"  namespace: {workload.namespace}",
        "spec:",
    ]
    if workload.kind == "CronJob":
        lines.extend(["  jobTemplate:", "    spec:", "      template:", "        spec:"])
        indent = "          "
    else:
        lines.extend(["  template:", "    spec:"])
        indent = "      "
    lines.append(f"{indent}containers:")
    for container in containers:
        lines.extend(
            [
                f"{indent}  - name: {container.name}",
                f"{indent}    resources:",
                f"{indent}      requests:",
                f"{indent}        cpu: {container.rec_cpu_m}m",
                f"{indent}        memory: {container.rec_memory_mib}Mi",
                f"{indent}      limits:",
                f"{indent}        cpu: {container.rec_cpu_limit_m}m",
                f"{indent}        memory: {container.rec_memory_limit_mib}Mi",
            ]
        )
    return "\n".join(lines) + "\n"


def write_patches(
    workloads: Sequence[WorkloadSizing],
    patch_dir: Path,
) -> tuple[list[tuple[WorkloadSizing, Path, str]], list[tuple[WorkloadSizing, Path, str]]]:
    """(Re)generate patch files. Returns (overprovisioned, missing) entries."""

    patches_dir = patch_dir / "patches"
    missing_dir = patch_dir / "missing-request-patches"
    for directory in (patches_dir, missing_dir):
        directory.mkdir(parents=True, exist_ok=True)
        for stale in directory.glob("*.yaml"):
            stale.unlink()

    overprovisioned: list[tuple[WorkloadSizing, Path, str]] = []
    missing: list[tuple[WorkloadSizing, Path, str]] = []

    for workload in workloads:
        if workload.kind not in PATCHABLE_KINDS:
            continue
        over_containers = (
            patch_container_resources(workload, missing_requests=False)
            if workload.status == "OVERPROVISIONED"
            else []
        )
        if over_containers:
            filename = patch_filename(workload)
            path = patches_dir / filename
            document = build_patch_document(workload, over_containers, str(path))
            path.write_text(document, encoding="utf-8")
            overprovisioned.append((workload, path, document))

        missing_containers = patch_container_resources(workload, missing_requests=True)
        if missing_containers:
            filename = patch_filename(workload)
            path = missing_dir / filename
            document = build_patch_document(workload, missing_containers, str(path))
            path.write_text(document, encoding="utf-8")
            missing.append((workload, path, document))

    return overprovisioned, missing


# ---------------------------------------------------------------------------
# Markdown report
# ---------------------------------------------------------------------------


def _fmt_cpu(value_millicores: float | None, missing_label: str = "missing") -> str:
    if value_millicores is None:
        return missing_label
    value = max(0.0, value_millicores)
    if abs(value - round(value)) < 0.05:
        return f"{int(round(value))}m"
    return f"{value:.1f}m"


def _fmt_memory(value_mib: float | None, missing_label: str = "missing") -> str:
    if value_mib is None:
        return missing_label
    value = max(0.0, value_mib)
    if abs(value - round(value)) < 0.05:
        return f"{int(round(value))}Mi"
    return f"{value:.1f}Mi"


def _currency_symbol(currency: str) -> str:
    return "€" if currency == "EUR" else "$"


def _fmt_money(value: float, currency: str) -> str:
    return f"{_currency_symbol(currency)}{value:,.2f}"


def _md(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_markdown(
    workloads: Sequence[WorkloadSizing],
    config: ReporterConfig,
    overprovisioned_patches: Sequence[tuple[WorkloadSizing, Path, str]] = (),
    missing_patches: Sequence[tuple[WorkloadSizing, Path, str]] = (),
    generated_at: str | None = None,
) -> str:
    """Render the terminal-friendly Markdown report."""

    generated = generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    currency = config.currency
    money = lambda amount: _fmt_money(amount, currency)  # noqa: E731
    statuses = [workload.status for workload in workloads]
    over = [workload for workload in workloads if workload.status == "OVERPROVISIONED"]
    missing = [workload for workload in workloads if workload.status == "MISSING_REQUESTS"]
    insufficient = [
        workload for workload in workloads if workload.status == "INSUFFICIENT_DATA"
    ]
    label_gaps = [workload for workload in workloads if workload.labels_missing]
    total_savings = sum(workload.monthly_savings or 0.0 for workload in over)
    total_allocated = sum(workload.allocated_cost for workload in workloads)

    lines: list[str] = [
        "# Kubernetes FinOps right-sizing report",
        "",
        f"- Generated: {generated}",
        f"- Data source: Prometheus at `{config.prometheus_url}`",
        f"- Namespaces: {', '.join(f'`{namespace}`' for namespace in config.namespaces)}",
        (
            f"- Method: p95 usage over `{config.window}` at `{config.step}` resolution "
            f"(CPU `rate` window `{config.rate_window}`), compared with configured requests"
        ),
        (
            f"- Price book: {currency} {config.cpu_rate_per_core_hour:g}/core-hour, "
            f"{currency} {config.memory_rate_per_gib_hour:g}/GiB-hour, "
            f"{config.hours_per_month:g} h/month (same local model as OpenCost)"
        ),
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Workloads analyzed | {len(workloads)} |",
        f"| Over-provisioned | {len(over)} |",
        f"| Missing requests (unallocated) | {len(missing)} |",
        f"| Insufficient data | {len(insufficient)} |",
        f"| Healthy (OK) | {statuses.count('OK')} |",
        f"| Allocated run-rate | {money(total_allocated)}/month |",
        f"| Potential savings from over-provisioned workloads | {money(total_savings)}/month |",
        f"| Chargeback label gaps | {len(label_gaps)} workload(s) |",
        "",
        "Allocated run-rate excludes missing requests, so it is a lower bound while",
        "unallocated workloads exist. It is a reservation estimate from requests,",
        "not a cloud invoice.",
        "",
        "## Workloads",
        "",
        (
            "| Status | Team | Workload | Pods | CPU req → p95 → rec "
            f"| Memory req → p95 → rec | Allocated ({currency}/mo) | Savings ({currency}/mo) | Labels |"
        ),
        "|---|---|---|---:|---|---|---:|---:|---|",
    ]

    if not workloads:
        lines.append("| — | — | No running workloads found | — | — | — | — | — | — |")

    for workload in workloads:
        workload_label = f"{workload.namespace}/{workload.name} ({workload.kind})"
        cpu_cell = (
            f"{_fmt_cpu(workload.requested_cpu_m)} → {_fmt_cpu(workload.p95_cpu_m, 'n/a')} → "
            f"**{_fmt_cpu(workload.rec_cpu_m, '—')}**"
        )
        memory_cell = (
            f"{_fmt_memory(workload.requested_memory_mib)} → "
            f"{_fmt_memory(workload.p95_memory_mib, 'n/a')} → "
            f"**{_fmt_memory(workload.rec_memory_mib, '—')}**"
        )
        allocated_cell = money(workload.allocated_cost)
        if workload.status == "MISSING_REQUESTS":
            allocated_cell += "*"
        if workload.monthly_savings is None:
            savings_cell = "—"
        else:
            savings_cell = money(workload.monthly_savings)
        labels_cell = (
            f"missing: {', '.join(workload.labels_missing)}"
            if workload.labels_missing
            else "ok"
        )
        lines.append(
            "| "
            + " | ".join(
                _md(cell)
                for cell in (
                    workload.status,
                    workload.team,
                    workload_label,
                    workload.pod_count,
                    cpu_cell,
                    memory_cell,
                    allocated_cell,
                    savings_cell,
                    labels_cell,
                )
            )
            + " |"
        )

    lines.extend(
        [
            "",
            "* Allocated cost excludes missing request components. `—` in Savings means",
            "  the workload is not patchable from sizing data yet (missing requests or usage).",
            "",
            "## Team summary",
            "",
            (
                f"| Team | Cost center | Env | Workloads | Over-provisioned | Missing requests "
                f"| Label gaps | Allocated ({currency}/mo) | Potential savings ({currency}/mo) |"
            ),
            "|---|---|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for summary in summarize_teams(workloads):
        lines.append(
            "| "
            + " | ".join(
                _md(cell)
                for cell in (
                    summary.team,
                    summary.cost_center,
                    summary.env,
                    summary.workloads,
                    summary.overprovisioned,
                    summary.missing_requests,
                    summary.label_gaps,
                    money(summary.allocated_cost),
                    money(summary.potential_savings),
                )
            )
            + " |"
        )

    lines.extend(["", "## Right-sizing patch", ""])
    if overprovisioned_patches:
        lines.append(
            "Generated strategic merge patch file(s). Review before applying, then run "
            "`task finops:apply-patch` or copy the command and YAML below."
        )
        lines.append("")
        for workload, path, document in overprovisioned_patches:
            lines.append(f"### {workload.namespace}/{workload.kind}/{workload.name}")
            lines.append("")
            lines.append("```bash")
            lines.append(patch_command(workload, str(path)))
            lines.append("```")
            lines.append("")
            lines.append("```yaml")
            lines.append(document.rstrip("\n"))
            lines.append("```")
            lines.append("")
    else:
        lines.append(
            "No over-provisioned workloads were detected at the current thresholds; "
            "no right-sizing patch was written."
        )
        lines.append("")

    lines.extend(["## Missing-requests patches", ""])
    if missing_patches:
        lines.append(
            "These workloads cannot be allocated reliably until requests and limits are "
            "added. Generated patch file(s):"
        )
        lines.append("")
        for workload, path, _document in missing_patches:
            lines.append(
                f"- `{workload.namespace}/{workload.kind}/{workload.name}`: "
                f"`{patch_command(workload, str(path))}`"
            )
        lines.append("")
        lines.append("Apply them with `task finops:apply-missing-patch`.")
    else:
        lines.append("No missing-requests workload needed a patch.")
    if missing:
        lines.append("")
        for workload in missing:
            missing_containers = [
                container.name
                for container in workload.containers
                if container.status == "MISSING_REQUESTS"
            ]
            lines.append(
                f"- {workload.namespace}/{workload.name}: containers missing requests: "
                f"{', '.join(missing_containers) or 'see table'}"
            )
    lines.append("")

    lines.extend(
        [
            "## Assumptions and formulas",
            "",
            (
                f"- CPU request = max({config.min_cpu_millicores}m, p95 × "
                f"{config.cpu_headroom:g}), rounded up to {config.cpu_round_millicores}m."
            ),
            (
                f"- Memory request = max({config.min_memory_mib}Mi, p95 × "
                f"{config.memory_headroom:g} + {config.memory_overhead_mib:g}Mi), "
                f"rounded up to {config.memory_round_mib}Mi."
            ),
            (
                f"- Recommended limits = {config.limit_ratio:g}× the recommended request "
                "(within the 4× guardrail bound)."
            ),
            (
                f"- OVERPROVISIONED requires at least {money(config.min_monthly_savings)}/month "
                f"of savings and a request/p95 ratio of at least "
                f"{config.overprovision_ratio:g}× on CPU or memory."
            ),
            "- Savings and allocated cost are multiplied by the number of running pods.",
            "- p95 is computed per pod/container; a workload uses the worst replica's p95 so",
            "  every replica receives the same safe request in its pod template.",
            (
                "- USD mode is label-only: rates are not converted by an FX feed. "
                "Use the same numbers as USD list prices if you choose USD."
            ),
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Compare p95 Kubernetes usage with configured requests, flag over-provisioning "
            "and missing requests, and generate right-sizing patches."
        )
    )
    parser.add_argument("--prometheus-url", default="http://127.0.0.1:19090")
    parser.add_argument(
        "--namespaces",
        default="team-checkout,team-analytics",
        help="comma-separated namespace list (default: team-checkout,team-analytics)",
    )
    parser.add_argument("--window", default="15m", help="p95 lookback window (default: 15m)")
    parser.add_argument("--step", default="30s", help="subquery resolution (default: 30s)")
    parser.add_argument(
        "--rate-window", default="2m", help="CPU rate window (default: 2m)"
    )
    parser.add_argument("--currency", choices=["EUR", "USD"], default="EUR")
    parser.add_argument("--cpu-rate", type=float, default=0.025, help="price per core-hour")
    parser.add_argument("--memory-rate", type=float, default=0.004, help="price per GiB-hour")
    parser.add_argument("--hours-per-month", type=float, default=730.0)
    parser.add_argument("--cpu-headroom", type=float, default=1.3)
    parser.add_argument("--memory-headroom", type=float, default=1.3)
    parser.add_argument("--memory-overhead-mib", type=float, default=16.0)
    parser.add_argument("--min-cpu-millicores", type=int, default=25)
    parser.add_argument("--min-memory-mib", type=int, default=32)
    parser.add_argument("--limit-ratio", type=float, default=2.0)
    parser.add_argument("--min-monthly-savings", type=float, default=2.0)
    parser.add_argument("--overprovision-ratio", type=float, default=2.0)
    parser.add_argument(
        "--output",
        default="-",
        help="Markdown output path, or '-' for stdout (default: -)",
    )
    parser.add_argument(
        "--patch-dir",
        default="reports",
        help="directory for generated patch files (default: reports)",
    )
    parser.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout in seconds")
    return parser.parse_args(argv)


def config_from_args(args: argparse.Namespace) -> ReporterConfig:
    namespaces = tuple(
        namespace.strip() for namespace in args.namespaces.split(",") if namespace.strip()
    )
    return ReporterConfig(
        prometheus_url=args.prometheus_url,
        namespaces=namespaces,
        window=args.window,
        step=args.step,
        rate_window=args.rate_window,
        currency=args.currency,
        cpu_rate_per_core_hour=args.cpu_rate,
        memory_rate_per_gib_hour=args.memory_rate,
        hours_per_month=args.hours_per_month,
        cpu_headroom=args.cpu_headroom,
        memory_headroom=args.memory_headroom,
        memory_overhead_mib=args.memory_overhead_mib,
        min_cpu_millicores=args.min_cpu_millicores,
        min_memory_mib=args.min_memory_mib,
        limit_ratio=args.limit_ratio,
        min_monthly_savings=args.min_monthly_savings,
        overprovision_ratio=args.overprovision_ratio,
        timeout_seconds=args.timeout,
    )


def run(args: argparse.Namespace) -> int:
    config = config_from_args(args)
    validate_config(config)
    client = PrometheusClient(config.prometheus_url, config.timeout_seconds)
    workloads = collect_workloads(client, config)
    over_patches, missing_patches = write_patches(workloads, Path(args.patch_dir))
    report = render_markdown(workloads, config, over_patches, missing_patches)

    if args.output == "-":
        sys.stdout.write(report)
    else:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(report, encoding="utf-8")
        print(f"Report written to {output_path}", file=sys.stderr)

    print(
        f"Patches written: {len(over_patches)} right-sizing, "
        f"{len(missing_patches)} missing-requests under {Path(args.patch_dir)}",
        file=sys.stderr,
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except (ReporterError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
