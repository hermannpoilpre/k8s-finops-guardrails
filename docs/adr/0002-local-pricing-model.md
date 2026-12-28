# ADR 0002: Local pricing model instead of cloud billing APIs

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** Platform / FinOps engineering
- **Scope:** `gitops/platform/opencost/values.yaml`,
  `finops-reporter/finops_reporter.py`, Grafana dashboard

## Context

The lab runs on kind with no cloud account, so it has no real invoice, no
billing export and no provider price API credentials. A demo that depends on
cloud billing would fail offline and would show costs for resources that are
not actually the local kind node.

At the same time, cost has to be concrete enough to drive decisions: a
reviewer should see that `checkout-legacy` reserving 2 GiB and 1 CPU costs
real money every month, and the reporter must calculate savings in a currency
that matches the dashboard. Prices therefore need to be explicit, pinned and
easy to audit.

## Decision

Use a documented **local EUR price book** with OpenCost's `custom` provider
and a small Prometheus-native calculator in the reporter.

| Resource | Rate | Unit |
| --- | ---: | --- |
| CPU | €0.025 | per core-hour |
| Memory | €0.004 | per GiB-hour |
| Storage | €0.00005 | per GiB-hour |
| GPU | €0 | per GPU-hour (none in this lab) |
| Zone / region / internet egress | €0 | per GiB |
| Hours per month | 730 | fixed average month |

The rates are intentionally simple, rounded and in the same order of
magnitude as a small cloud instance or on-prem chargeback rate. They are not
a quote for any provider.

Implementation rules:

- OpenCost runs with `customPricing.provider: custom` and a
  `custom-pricing-model` ConfigMap generated from the pinned chart values.
  No cloud metadata or billing API is called.
- Allocated cost is based on **configured requests**, because that is the
  capacity reserved for a team and the basis for chargeback:
  `(cpu_cores × 0.025 + memory_gib × 0.004) × 730`.
- The reporter's "p95 usage cost" applies the same rates to observed p95
  usage. The difference is an estimate of idle reservation, not a forecast of
  a real invoice.
- The reporter defaults to EUR and the same 730-hour month. `--currency USD`
  only changes the display symbol; it does not perform an FX conversion.
  Changing rates is explicit through the reporter flags or the OpenCost
  values file.
- Labels (`team`, `cost-center`, `env`) connect resources to cost centers;
  they do not change prices.

## Consequences

**Positive**

- Costs are deterministic, explainable and reproduce identically offline.
- Reviewers can change one rate and immediately see the savings and dashboard
  panels respond in a predictable way.
- No secrets, cloud credentials or external price lookups are required, which
  also makes the repository safe to fork and run in CI.

**Trade-offs and limits**

- The numbers are a **showback model**, not an accounting statement. Taxes,
  discounts, commitments, licensing, support, cross-AZ traffic and idle
  capacity outside Kubernetes are not represented.
- The price book is duplicated by design in two places: the OpenCost values
  file (for OpenCost metrics) and the reporter defaults (for right-sizing
  recommendations). Both are covered by tests and must be changed together.
- A production deployment should replace the custom price book with the
  provider's cost integration, or load negotiated rates into the same
  OpenCost custom pricing mechanism, while preserving the showback labels and
  reporter workflow.
