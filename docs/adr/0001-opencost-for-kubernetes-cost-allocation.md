# ADR 0001: OpenCost for Kubernetes cost allocation

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** Platform / FinOps engineering
- **Scope:** `gitops/platform/opencost`, Grafana pricing panels

## Context

The lab must show cost per team, namespace and workload without a cloud
account, billing export or vendor trial. Chargeback needs an allocation model
that turns Kubernetes requests and node capacity into cost, and that model
must be inspectable by a reviewer running everything on a laptop.

The realistic options were:

1. **Cloud cost exports + Kubernetes billing integrations** (AWS CUR, Azure
   Cost Management, GCP BigQuery billing). Accurate for a real invoice, but
   they require a cloud account, IAM credentials and resources that are being
   billed. That contradicts the zero-cloud requirement and makes the demo
   non-deterministic.
2. **A commercial Kubernetes cost platform** (for example Kubecost with
   enterprise features or a SaaS FinOps product). These provide useful
   showback workflows, but add licensing, accounts, external data flows and a
   larger footprint than a single-node lab needs.
3. **A hand-written PromQL-only cost report.** KSM requests and cAdvisor usage
   can be multiplied by prices, which is enough for a right-sizing script, but
   it does not provide a reusable allocation API, node cost model, or a
   standard set of cost metrics for other tools.
4. **OpenCost**, the open-source CNCF Kubernetes cost monitoring project. It
   computes allocations from Kubernetes and Prometheus data, supports custom
   pricing without cloud billing APIs, and exports Prometheus metrics and an
   allocation API.

## Decision

Use **OpenCost** as the cost allocation engine, installed from the
`opencost/opencost` Helm chart at the pinned version **2.5.37**
(exporter image `ghcr.io/opencost/opencost:1.122.0`) in the `opencost`
namespace.

- OpenCost reads the Prometheus managed by `kube-prometheus-stack` through
  its external Prometheus URL. OpenCost's bundled Prometheus is disabled.
- Cost allocation uses the local custom pricing model from
  [ADR 0002](0002-local-pricing-model.md), not any cloud provider pricing API.
- Cloud cost ingestion is disabled, and the OpenCost UI is disabled so Grafana
  remains the single pane of glass. The exporter still exposes Prometheus
  metrics on port `9003` and the allocation API.
- Prometheus scrapes OpenCost through the chart's `ServiceMonitor`.
- Grafana shows OpenCost's `node_cpu_hourly_cost`, `node_ram_hourly_cost` and
  `node_total_hourly_cost` alongside the request-based team cost panels. The
  Python reporter uses the same unit rates with Kubernetes requests so the
  report and dashboard agree on chargeback.

## Consequences

**Positive**

- The whole cost model is local, reproducible and free of vendor accounts.
- Reviewers can query standard OpenCost metrics and the allocation API to
  verify the numbers instead of trusting an opaque dashboard.
- The same pattern maps directly to a real cluster later: replace the custom
  price book with the provider integration while keeping the Grafana and
  showback layer.

**Trade-offs and limits**

- OpenCost is an allocation model, not an invoice. It does not model
  negotiated discounts, savings plans, taxes, spot interruptions, cross-zone
  network charges or storage tiering in this lab.
- Allocations depend on requests. A pod with missing requests has no reliable
  allocated cost in KSM or OpenCost; the guardrails and reporter treat that as
  a separate defect to fix.
- Upgrading OpenCost or its chart is a deliberate change: chart values and
  metric names must be re-verified against a live cluster.
