# ADR 0003: Kyverno audit-first FinOps guardrails

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** Platform / FinOps engineering
- **Scope:** `security/kyverno-policies`, `security/fixtures`,
  `gitops/platform/kyverno/values.yaml`

## Context

Admission control can prevent unlabeled or resource-less workloads from
reaching the cluster, which is exactly the preventive FinOps goal. But a
blocking policy is not free:

- A workload without requests or required labels may be an existing service
  being migrated, a one-off job, or a legitimate exception. Blocking it can
  take down a deployment or an incident response.
- Organization-specific limits and request-to-limit ratios are judgement
  calls. A JVM warm-up, batch job or GPU inference service can need a very
  different ratio from a stateless HTTP API.
- A FinOps label policy is often a data-quality policy rather than a security
  boundary. If it blocks all writes before teams have migrated, the platform
  team becomes the bottleneck and the labels still do not appear.

Kyverno v1.20 / chart 3.10.0 also uses CEL-based `ValidatingPolicy`
(`policies.kyverno.io/v1`) for this feature set; legacy `ClusterPolicy`
manifests are not the right foundation for a new policy set.

## Decision

Use **Kyverno with an audit-first, namespace-scoped policy set**:

1. Three `ValidatingPolicy` resources in
   `security/kyverno-policies/base`:
   - `finops-require-labels` requires non-empty `team`, `cost-center` and
     `env` labels on the pod template.
   - `finops-require-resource-requests-limits` requires positive CPU and
     memory requests and limits on every regular and init container.
   - `finops-resource-bounds` warns on requests above 2 CPU / 4 GiB, limits
     above 4 CPU / 8 GiB, requests greater than limits, or a limit/request
     ratio above 4×.
2. Policies only apply to namespaces labeled
   `finops.example.com/managed: "true"`. Platform namespaces and the
   `unmanaged-test` fixture are skipped. Controller Pods are covered through
   `autogen` for Deployments, StatefulSets, DaemonSets, Jobs and CronJobs.
3. The base install uses `validationActions: [Audit, Warn]`. Violations are
   evaluated, returned to `kubectl` as admission warnings, recorded in Kyverno
   `PolicyReport` objects and visible to the dashboard/reporter workflow, but
   admission is not blocked.
4. `security/kyverno-policies/overlays/enforce` switches **only** the label
   and requests/limits policies to `[Deny]`. The bounds/ratio policy remains
   `[Audit, Warn]` until a team has a justified exception process.
5. Background scans run every 5 minutes so existing workloads are re-evaluated
   after policy changes. The CLI fixture suite (`task policies:test`) must pass
   before either mode is applied.

## Consequences

**Positive**

- Teams can adopt labels and requests incrementally while admission warnings
  and PolicyReports make gaps visible and measurable.
- Enforcement can be enabled for the objective, low-ambiguity rules without
  turning the platform team into a gatekeeper for every resource sizing
  decision.
- Audit and enforce are one overlay apart, and the transition is testable
  offline with 39 Kyverno CLI assertions.

**Trade-offs and limits**

- Audit mode does not prevent cost waste; it makes violations visible as
  admission warnings and PolicyReports. The reporter and Grafana remain
  necessary until enforcement is switched on.
- Enforce mode applies cluster-wide to every managed namespace, including
  existing workloads when their controllers next reconcile. Roll it out with
  `task policies:enforce` only after checking `task policies:violations`.
- The bounds policy is intentionally advisory. Production use would add an
  exception mechanism (for example a namespace/policy exception list) and
  tune thresholds from actual p95 data.
- Kyverno evaluates CEL against the submitted object. A partial `kubectl
  apply` that omits resource fields can still be unsafe as a patch; generated
  right-sizing patches must be applied with `kubectl patch --type=strategic`
  or `--patch-file`, as the reporter documents.
