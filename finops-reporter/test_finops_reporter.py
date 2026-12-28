"""Unit tests for the dependency-free FinOps right-sizing reporter."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import finops_reporter as reporter
from finops_reporter import (
    ContainerSizing,
    ContainerStats,
    ReporterConfig,
    WorkloadSizing,
    build_patch_document,
    build_queries,
    build_workload_sizing,
    ceil_to_step,
    limit_for_request,
    monthly_cost,
    parse_duration_seconds,
    patch_container_resources,
    patch_filename,
    recommend_cpu_millicores,
    recommend_memory_mib,
    render_markdown,
    resolve_owner,
    sanitize_label_name,
    size_container,
    summarize_teams,
    validate_config,
    vector_records,
    write_patches,
)


def stat(
    container: str = "app",
    *,
    pod: str = "pod-a",
    cpu_request: float | None = 1.0,
    memory_request_mib: float | None = 2048.0,
    p95_cpu: float | None = 0.02,
    p95_memory_mib: float | None = 70.0,
    pod_labels: dict[str, str] | None = None,
    namespace_labels: dict[str, str] | None = None,
) -> ContainerStats:
    return ContainerStats(
        namespace="team-checkout",
        pod=pod,
        container=container,
        cpu_request_cores=cpu_request,
        memory_request_bytes=(
            None if memory_request_mib is None else memory_request_mib * reporter.MIB
        ),
        p95_cpu_cores=p95_cpu,
        p95_memory_bytes=(
            None if p95_memory_mib is None else p95_memory_mib * reporter.MIB
        ),
        pod_labels=(
            pod_labels
            if pod_labels is not None
            else {"team": "checkout", "cost-center": "CC-1001", "env": "local"}
        ),
        namespace_labels=(
            namespace_labels
            if namespace_labels is not None
            else {"team": "checkout", "cost-center": "CC-1001", "env": "local"}
        ),
    )


def workload_status(
    *,
    name: str = "checkout-legacy",
    kind: str = "Deployment",
    stats: list[ContainerStats] | None = None,
    config: ReporterConfig | None = None,
) -> WorkloadSizing:
    return build_workload_sizing(
        "team-checkout",
        kind,
        name,
        stats or [stat()],
        config or ReporterConfig(),
    )


class DurationAndConfigTests(unittest.TestCase):
    def test_parse_duration(self) -> None:
        self.assertEqual(parse_duration_seconds("30s"), 30)
        self.assertEqual(parse_duration_seconds("15m"), 900)
        self.assertEqual(parse_duration_seconds("6h"), 21600)
        self.assertEqual(parse_duration_seconds("1d"), 86400)

    def test_parse_duration_rejects_injection_and_zero(self) -> None:
        for value in ("0s", "15", "1w", "15m] or up", "-5m", "1.5h", ""):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_duration_seconds(value)

    def test_config_validation_accepts_defaults(self) -> None:
        validate_config(ReporterConfig())

    def test_config_validation_rejects_bad_values(self) -> None:
        bad_configs = [
            ReporterConfig(namespaces=()),
            ReporterConfig(namespaces=("team-checkout|up",)),
            ReporterConfig(window="1m", rate_window="2m"),
            ReporterConfig(window="10s", step="30s"),
            ReporterConfig(limit_ratio=4.5),
            ReporterConfig(limit_ratio=0.9),
            ReporterConfig(currency="GBP"),
            ReporterConfig(cpu_headroom=0.8),
            ReporterConfig(timeout_seconds=0),
        ]
        for config in bad_configs:
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    validate_config(config)

    def test_build_queries_uses_safe_namespace_regex(self) -> None:
        queries = build_queries(["team-checkout", "team-analytics"], "15m", "30s", "2m")
        self.assertIn('namespace=~"team-checkout|team-analytics"', queries["running"])
        self.assertIn('resource="cpu"', queries["cpu_requests"])
        self.assertIn('resource="memory"', queries["memory_requests"])
        self.assertIn("quantile_over_time(0.95, rate(", queries["cpu_p95"])
        self.assertIn("[2m])[15m:30s]", queries["cpu_p95"])
        self.assertIn("container_memory_working_set_bytes", queries["memory_p95"])
        self.assertIn("kube_pod_owner", queries["pod_owners"])
        self.assertIn("kube_replicaset_owner", queries["replicaset_owners"])
        self.assertIn("kube_namespace_labels", queries["namespace_labels"])
        for key in (
            "running",
            "cpu_requests",
            "memory_requests",
            "pod_owners",
            "replicaset_owners",
            "pod_labels",
            "namespace_labels",
        ):
            self.assertIn('job="kube-state-metrics"', queries[key])
        self.assertNotIn('job="kube-state-metrics"', queries["cpu_p95"])
        self.assertNotIn('job="kube-state-metrics"', queries["memory_p95"])

        with self.assertRaises(ValueError):
            build_queries(['team-checkout" or vector(1)'], "15m", "30s", "2m")


class FormattingAndRecommendationTests(unittest.TestCase):
    def test_ceil_to_step(self) -> None:
        self.assertEqual(ceil_to_step(0, 10), 0)
        self.assertEqual(ceil_to_step(26.0, 10), 30)
        self.assertEqual(ceil_to_step(30.0, 10), 30)
        self.assertEqual(ceil_to_step(30.01, 10), 40)
        self.assertEqual(ceil_to_step(107.0, 16), 112)
        self.assertEqual(ceil_to_step(112.0, 16), 112)
        self.assertEqual(ceil_to_step(112.01, 16), 128)

    def test_cpu_recommendation(self) -> None:
        self.assertEqual(recommend_cpu_millicores(0.02), 30)
        self.assertEqual(recommend_cpu_millicores(0.0), 25)
        self.assertEqual(recommend_cpu_millicores(0.001), 25)
        self.assertEqual(recommend_cpu_millicores(0.1), 130)
        self.assertEqual(recommend_cpu_millicores(0.1, headroom=1.0), 100)

    def test_memory_recommendation(self) -> None:
        self.assertEqual(recommend_memory_mib(70 * reporter.MIB), 112)
        self.assertEqual(recommend_memory_mib(0), 32)
        self.assertEqual(recommend_memory_mib(10 * reporter.MIB), 32)
        self.assertEqual(recommend_memory_mib(70 * reporter.MIB, overhead_mib=0), 96)
        self.assertEqual(recommend_memory_mib(128 * reporter.MIB, headroom=1.0), 144)

    def test_limit_ratio_rounding(self) -> None:
        self.assertEqual(limit_for_request(30, 2.0, 10), 60)
        self.assertEqual(limit_for_request(30, 1.5, 10), 50)
        self.assertEqual(limit_for_request(112, 2.0, 16), 224)
        self.assertEqual(limit_for_request(112, 1.5, 16), 176)

    def test_monthly_cost(self) -> None:
        self.assertAlmostEqual(monthly_cost(1000, 1024, 0.025, 0.004, 730), 21.17)
        self.assertAlmostEqual(
            monthly_cost(1000, 1024, 0.025, 0.004, 730, copies=2), 42.34
        )
        self.assertAlmostEqual(monthly_cost(30, 112, 0.025, 0.004, 730), 0.866875)
        self.assertAlmostEqual(monthly_cost(None, None, 0.025, 0.004, 730), 0.0)

    def test_label_sanitisation(self) -> None:
        self.assertEqual(sanitize_label_name("cost-center"), "cost_center")
        self.assertEqual(sanitize_label_name("finops.example.com/managed"), "finops_example_com_managed")

    def test_vector_records_filters_invalid(self) -> None:
        records = vector_records(
            [
                {"metric": {"pod": "a"}, "value": [1, "2.5"]},
                {"metric": {"pod": "b"}, "value": [1, "NaN"]},
                {"metric": {"pod": "c"}, "value": [1, "+Inf"]},
                {"metric": {"pod": "d"}, "value": [1, "not-a-number"]},
                {"metric": {"pod": "e"}, "value": [1]},
                {"value": [1, "3"]},
            ]
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0][1], 2.5)
        self.assertEqual(records[0][0]["pod"], "a")


class OwnerResolutionTests(unittest.TestCase):
    def test_replicaset_resolves_to_deployment(self) -> None:
        owner = resolve_owner(
            "team-checkout",
            "checkout-legacy-abc",
            {("team-checkout", "checkout-legacy-abc"): ("ReplicaSet", "checkout-legacy-xyz")},
            {("team-checkout", "checkout-legacy-xyz"): ("Deployment", "checkout-legacy")},
        )
        self.assertEqual(owner, ("Deployment", "checkout-legacy"))

    def test_direct_statefulset_owner(self) -> None:
        owner = resolve_owner(
            "team-checkout",
            "db-0",
            {("team-checkout", "db-0"): ("StatefulSet", "db")},
            {},
        )
        self.assertEqual(owner, ("StatefulSet", "db"))

    def test_unowned_pod_stays_pod(self) -> None:
        self.assertEqual(resolve_owner("team-checkout", "tmp", {}, {}), ("Pod", "tmp"))


class ContainerSizingTests(unittest.TestCase):
    def test_overprovisioned_container(self) -> None:
        sized = size_container("legacy", [stat()], ReporterConfig())
        self.assertEqual(sized.status, "OVERPROVISIONED")
        self.assertEqual(sized.cpu_request_m, 1000.0)
        self.assertEqual(sized.memory_request_mib, 2048.0)
        self.assertEqual(sized.rec_cpu_m, 30)
        self.assertEqual(sized.rec_cpu_limit_m, 60)
        self.assertEqual(sized.rec_memory_mib, 112)
        self.assertEqual(sized.rec_memory_limit_mib, 224)
        self.assertAlmostEqual(sized.allocated_cost, 24.09)
        self.assertAlmostEqual(sized.recommended_cost or 0, 0.866875)
        self.assertAlmostEqual(sized.monthly_savings or 0, 23.223125)
        self.assertEqual(sized.missing_resources, [])
        self.assertTrue(sized.has_usage)

    def test_well_sized_baseline_stays_ok(self) -> None:
        sized = size_container(
            "api",
            [stat(cpu_request=0.1, memory_request_mib=128.0)],
            ReporterConfig(),
        )
        self.assertEqual(sized.status, "OK")
        self.assertAlmostEqual(sized.allocated_cost, 2.19)
        self.assertAlmostEqual(sized.recommended_cost or 0, 0.866875)
        self.assertEqual(sized.monthly_savings, 0.0)

    def test_high_ratio_but_low_savings_is_ok(self) -> None:
        # 2x CPU ratio satisfies the ratio rule, but savings are below the 2 EUR threshold.
        sized = size_container(
            "api",
            [stat(cpu_request=0.04, memory_request_mib=128.0)],
            ReporterConfig(),
        )
        self.assertEqual(sized.status, "OK")
        self.assertEqual(sized.monthly_savings, 0.0)

    def test_missing_requests_with_usage(self) -> None:
        sized = size_container(
            "worker",
            [stat(cpu_request=None, memory_request_mib=None)],
            ReporterConfig(),
        )
        self.assertEqual(sized.status, "MISSING_REQUESTS")
        self.assertIsNone(sized.monthly_savings)
        self.assertEqual(sized.missing_resources, ["cpu request", "memory request"])
        self.assertEqual(sized.allocated_cost, 0.0)
        self.assertEqual(sized.rec_cpu_m, 30)
        self.assertEqual(sized.rec_memory_mib, 112)
        self.assertIsNotNone(sized.recommended_cost)

    def test_missing_requests_without_usage_cannot_patch(self) -> None:
        sized = size_container(
            "worker",
            [
                stat(
                    cpu_request=None,
                    memory_request_mib=None,
                    p95_cpu=None,
                    p95_memory_mib=None,
                )
            ],
            ReporterConfig(),
        )
        self.assertEqual(sized.status, "MISSING_REQUESTS")
        self.assertEqual(sized.rec_cpu_m, None)
        self.assertEqual(sized.rec_memory_mib, None)
        self.assertIsNone(sized.recommended_cost)

    def test_insufficient_usage(self) -> None:
        sized = size_container(
            "api", [stat(p95_cpu=None)], ReporterConfig()
        )
        self.assertEqual(sized.status, "INSUFFICIENT_DATA")
        self.assertIsNone(sized.recommended_cost)
        self.assertIsNone(sized.monthly_savings)

    def test_zero_request_means_missing(self) -> None:
        sized = size_container(
            "api", [stat(cpu_request=0.0)], ReporterConfig()
        )
        self.assertEqual(sized.status, "MISSING_REQUESTS")
        self.assertIn("cpu request", sized.missing_resources)

    def test_multi_replica_uses_worst_p95_and_multiplies_cost(self) -> None:
        pods = [
            stat(pod="pod-a", p95_cpu=0.02, p95_memory_mib=70.0),
            stat(pod="pod-b", p95_cpu=0.03, p95_memory_mib=60.0),
        ]
        sized = size_container("legacy", pods, ReporterConfig())
        self.assertEqual(sized.pod_count, 2)
        # 30m * 1.3 = 39m -> 40m. Memory 70 * 1.3 + 16 = 107 -> 112Mi.
        self.assertEqual(sized.rec_cpu_m, 40)
        self.assertEqual(sized.rec_memory_mib, 112)
        self.assertAlmostEqual(sized.allocated_cost, 48.18)
        self.assertAlmostEqual(sized.monthly_savings or 0, 48.18 - 2 * 1.049375)

    def test_one_missing_replica_request_flags_workload(self) -> None:
        pods = [
            stat(pod="pod-a", cpu_request=1.0),
            stat(pod="pod-b", cpu_request=None),
        ]
        sized = size_container("legacy", pods, ReporterConfig())
        self.assertEqual(sized.status, "MISSING_REQUESTS")
        self.assertIsNone(sized.cpu_request_m)


class WorkloadAndReportTests(unittest.TestCase):
    def test_workload_aggregation_and_labels(self) -> None:
        labels = {"team": "analytics", "env": "local"}  # cost-center missing
        sized = build_workload_sizing(
            "team-checkout",
            "Deployment",
            "analytics-legacy",
            [stat(pod_labels=labels)],
            ReporterConfig(),
        )
        self.assertEqual(sized.team, "analytics")
        self.assertEqual(sized.cost_center, "CC-1001")  # namespace fallback
        self.assertEqual(sized.env, "local")
        self.assertEqual(sized.labels_missing, ["cost-center"])
        self.assertEqual(sized.status, "OVERPROVISIONED")
        self.assertAlmostEqual(sized.monthly_savings or 0, 23.223125)

    def test_workload_precedence_missing_over_overprovisioned(self) -> None:
        stats = [
            stat(container="app", p95_cpu=0.02, p95_memory_mib=70.0),
            stat(
                container="sidecar",
                cpu_request=None,
                memory_request_mib=None,
                p95_cpu=0.01,
                p95_memory_mib=32.0,
            ),
        ]
        sized = build_workload_sizing(
            "team-checkout", "Deployment", "mixed", stats, ReporterConfig()
        )
        self.assertEqual(sized.status, "MISSING_REQUESTS")
        self.assertIsNone(sized.monthly_savings)
        self.assertIsNone(sized.recommended_cost)
        # The matching over-provisioned side is still available to the patch writer.
        over = patch_container_resources(sized, missing_requests=False)
        self.assertEqual([container.name for container in over], ["app"])

    def test_summarize_teams(self) -> None:
        over = workload_status()
        over_team = WorkloadSizing(
            **{**over.__dict__, "team": "checkout", "cost_center": "CC-1001"}
        )
        missing_sizing = build_workload_sizing(
            "team-checkout",
            "Deployment",
            "analytics-worker",
            [stat(cpu_request=None, memory_request_mib=None, pod_labels={"team": "checkout", "cost-center": "CC-1001", "env": "local"})],
            ReporterConfig(),
        )
        summaries = summarize_teams([over_team, missing_sizing])
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        self.assertEqual(summary.workloads, 2)
        self.assertEqual(summary.overprovisioned, 1)
        self.assertEqual(summary.missing_requests, 1)
        self.assertAlmostEqual(summary.allocated_cost, 24.09)
        self.assertAlmostEqual(summary.potential_savings, 23.223125)

    def test_patch_selection(self) -> None:
        over = workload_status()
        self.assertEqual(
            [c.name for c in patch_container_resources(over, missing_requests=False)],
            ["app"],
        )
        self.assertEqual(
            patch_container_resources(over, missing_requests=True), []
        )
        missing = build_workload_sizing(
            "team-analytics",
            "Deployment",
            "analytics-worker",
            [stat(cpu_request=None, memory_request_mib=None)],
            ReporterConfig(),
        )
        self.assertEqual(
            [c.name for c in patch_container_resources(missing, missing_requests=True)],
            ["app"],
        )

    def test_patch_filename(self) -> None:
        over = workload_status()
        self.assertEqual(
            patch_filename(over),
            "team-checkout-deployment-checkout-legacy.yaml",
        )

    def test_patch_document_is_minimal_strategic_merge_patch(self) -> None:
        over = workload_status()
        containers = patch_container_resources(over)
        document = build_patch_document(
            over,
            containers,
            "reports/patches/team-checkout-deployment-checkout-legacy.yaml",
        )
        self.assertIn("apiVersion: apps/v1", document)
        self.assertIn("kind: Deployment", document)
        self.assertIn("  name: checkout-legacy", document)
        self.assertIn("  namespace: team-checkout", document)
        self.assertIn("      containers:", document)
        self.assertIn("        - name: app", document)
        self.assertIn("cpu: 30m", document)
        self.assertIn("memory: 112Mi", document)
        self.assertIn("cpu: 60m", document)
        self.assertIn("memory: 224Mi", document)
        self.assertIn("kubectl patch deployment checkout-legacy", document)
        # A patch should not carry the whole Deployment spec.
        self.assertNotIn("replicas:", document)
        self.assertNotIn("selector:", document)

    def test_write_patches_creates_and_cleans_files(self) -> None:
        over = workload_status()
        missing = build_workload_sizing(
            "team-analytics",
            "Deployment",
            "analytics-worker",
            [
                stat(
                    cpu_request=None,
                    memory_request_mib=None,
                    pod_labels={"team": "analytics", "cost-center": "CC-2002", "env": "local"},
                )
            ],
            ReporterConfig(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "patches").mkdir()
            (root / "patches" / "stale.yaml").write_text("stale", encoding="utf-8")
            over_patches, missing_patches = write_patches([over, missing], root)
            self.assertEqual(len(over_patches), 1)
            self.assertEqual(len(missing_patches), 1)
            self.assertFalse((root / "patches" / "stale.yaml").exists())
            self.assertTrue((root / "patches" / "team-checkout-deployment-checkout-legacy.yaml").exists())
            self.assertTrue((root / "missing-request-patches" / "team-analytics-deployment-analytics-worker.yaml").exists())
            missing_doc = missing_patches[0][2]
            self.assertIn("kind: Deployment", missing_doc)
            self.assertIn("requests:", missing_doc)
            self.assertIn("cpu: 30m", missing_doc)

    def test_render_markdown(self) -> None:
        over = workload_status()
        missing = build_workload_sizing(
            "team-checkout",
            "Deployment",
            "analytics-worker",
            [
                stat(
                    cpu_request=None,
                    memory_request_mib=None,
                    pod_labels={"team": "checkout", "cost-center": "CC-1001", "env": "local"},
                )
            ],
            ReporterConfig(),
        )
        with tempfile.TemporaryDirectory() as directory:
            over_patches, missing_patches = write_patches([over, missing], Path(directory))
            markdown = render_markdown(
                [over, missing],
                ReporterConfig(),
                over_patches,
                missing_patches,
                generated_at="2026-01-01 00:00 UTC",
            )
        self.assertIn("# Kubernetes FinOps right-sizing report", markdown)
        self.assertIn("| Over-provisioned | 1 |", markdown)
        self.assertIn("| Missing requests (unallocated) | 1 |", markdown)
        self.assertIn("OVERPROVISIONED", markdown)
        self.assertIn("MISSING_REQUESTS", markdown)
        self.assertIn("€24.09", markdown)
        self.assertIn("€23.22", markdown)
        self.assertIn("```yaml", markdown)
        self.assertIn("cpu: 30m", markdown)
        self.assertIn("kubectl patch deployment checkout-legacy", markdown)
        self.assertIn("task finops:apply-missing-patch", markdown)
        self.assertNotIn("Traceback", markdown)

    def test_render_markdown_empty_and_currency(self) -> None:
        markdown = render_markdown([], ReporterConfig(currency="USD"))
        self.assertIn("No running workloads found", markdown)
        self.assertIn("$0.00/month", markdown)
        self.assertIn("USD", markdown)
        self.assertIn("No over-provisioned workloads", markdown)


class ReporterRunTests(unittest.TestCase):
    def test_cli_rejects_bad_arguments_with_exit_1(self) -> None:
        self.assertEqual(reporter.main(["--window", "0m"]), 1)

    def test_cli_unreachable_prometheus_is_a_clean_error(self) -> None:
        self.assertEqual(
            reporter.main(
                [
                    "--prometheus-url",
                    "http://127.0.0.1:1",
                    "--timeout",
                    "0.2",
                    "--output",
                    "-",
                ]
            ),
            1,
        )


if __name__ == "__main__":
    unittest.main()
