# k8s-finops-guardrails

A production-style **local FinOps reference lab** for Kubernetes: make cost visible per team and
service, find waste from real usage, and enforce pragmatic cost guardrails. Everything runs on a
single kind cluster on a laptop, with **no cloud account, no billing API, and no external pricing
service**.

The repo is deliberately compact enough to review in a few minutes, but it exercises the whole
loop: cluster orchestration, Prometheus/cAdvisor/KSM observability, OpenCost with a documented local
EUR price book, a pre-provisioned Grafana dashboard, Kyverno admission policies, automated p95
right-sizing with generated strategic-merge patches, offline policy tests, and CI validation.

## What this demo proves

- **Per-team showback:** namespace labels (`team`, `cost-center`, `env`) connect reserved capacity to
  a cost center. A Grafana dashboard shows monthly allocated cost, p95 usage cost, and OpenCost's
  node-pricing metrics.
- **Waste is detected automatically:** a Python reporter compares p95 CPU/memory usage over a
  configurable window with configured requests, flags over-provisioning and missing requests, and
  calculates monthly savings in EUR (or USD as a display-only currency).
- **Remediation is copy-pasteable:** the reporter emits a Markdown report and strategic-merge YAML
  patches. Applying the patches to the sample workloads reduces the modeled workload spend from
  about **€27.38/month to €4.75/month** in a representative run.
- **Guardrails are preventive and testable:** Kyverno requires chargeback labels and explicit
  requests/limits, warns on absurd bounds/ratios, and ships with 39 offline CLI assertions covering
  allowed, denied, warned, and unmanaged fixtures.

## Architecture

```mermaid
flowchart LR
  subgraph Cluster["kind cluster: finops-lab (single node, local only)"]
    direction TB

    subgraph Teams["Managed team namespaces"]
      direction LR
      H["checkout-api<br/>healthy baseline"]
      O["checkout-legacy<br/>over-provisioned"]
      M["analytics-worker<br/>missing requests"]
      L["analytics-legacy<br/>missing cost-center"]
    end

    KSM["kube-state-metrics<br/>requests, owners, labels"]
    CAD["kubelet / cAdvisor<br/>actual container usage"]
    PROM["Prometheus<br/>30s scrape, 6h retention"]
    OC["OpenCost exporter<br/>custom local price book"]
    GRAF["Grafana<br/>FinOps dashboard"]
    KYV["Kyverno ValidatingPolicy<br/>Audit+Warn or Deny"]
    PR["PolicyReports<br/>namespace compliance"]

    KSM -->|metrics| PROM
    CAD -->|metrics| PROM
    PROM -->|scrapes /metrics| OC
    OC -->|queries Prometheus API| PROM
    PROM -->|datasource| GRAF
    KYV -->|warnings or denials| Teams
    KYV --> PR
  end

  REP["finops_reporter.py<br/>Python stdlib only"]
  PATCH["Strategic merge patch<br/>kubectl patch --type=strategic"]
  REP -->|PromQL: p95 usage vs requests| PROM
  REP -->|Markdown report + YAML| PATCH
  PATCH --> O
  PATCH --> M
```

The reporter and the Grafana dashboard use the same unit rates:

| Resource | Local rate | Unit |
| --- | ---: | --- |
| CPU | €0.025 | per core-hour |
| Memory | €0.004 | per GiB-hour |
| Storage | €0.00005 | per GiB-hour |
| GPU / egress | €0 | not modeled in this lab |
| Month length | 730 | hours (fixed average) |

Example: `checkout-legacy` requests `1` CPU and `2Gi` memory, so its modeled allocated cost is
`(1.0 × €0.025 + 2.0 × €0.004) × 730 = €24.09/month`.

These are documented showback rates, not an invoice or a quote from any provider. See
[ADR 0002](docs/adr/0002-local-pricing-model.md).

## Quickstart

### Prerequisites

- Docker with a Linux VM that can run kind, with at least **6 GiB RAM** (8 GiB recommended) and
  **4 CPUs**. The test environment used OrbStack on macOS with 10 vCPUs and ~5.84 GiB visible to the
  kind node.
- [kind](https://kind.sigs.k8s.io/) (tested with v0.26.0), `kubectl` (tested with v1.36.7),
  `helm` (tested with v4.0.1), `curl`, and Python 3.10+ (standard library only; tested with 3.12
  and 3.15).
- [go-task](https://taskfile.dev/) v3.55.0, the runner for `Taskfile.yml`.

> **Task runner caveat:** `Taskfile.yml` is for **go-task**, not Taskwarrior. If `which task` points
> to Taskwarrior (as on some developer machines), `brew install go-task` conflicts because both
> install a `task` binary. Do not unlink Taskwarrior if you still need it; install the official
> go-task v3.55.0 release binary and put it ahead of Taskwarrior on `PATH` (for example in
> `~/.local/bin/task`), or invoke it by its full path. The commands below assume `task` resolves to
> go-task.

No cloud credentials, registry login, or billing export are needed. All container images and Helm
charts are pinned; see [Pinned versions](#pinned-versions).

### Bring it up

```bash
git clone https://github.com/hermannpoilpre/k8s-finops-guardrails.git
cd k8s-finops-guardrails

# Creates kind cluster finops-lab, installs kube-prometheus-stack, OpenCost, Kyverno,
# loads the Grafana dashboard, applies Audit+Warn policies and four sample workloads.
task up

# Optional: inspect cluster, releases, pods and active policies
task status
```

The first run pulls several images (including a ~465 MB Grafana image) and can take a few minutes.
The kind node image is pinned to `kindest/node:v1.36.4`, which uses containerd 2.3.4 and was stable
during CNI and sandbox setup on OrbStack in testing.

Open the local UIs in separate terminals:

```bash
task ui:grafana     # http://localhost:3000  (admin / admin, local lab only)
task ui:prometheus  # http://localhost:9090
task ui:opencost    # http://localhost:9003/allocation/compute
```

Grafana is pre-provisioned with the **FinOps** folder and the dashboard
**Kubernetes FinOps - Cost & Right-Sizing**.

### Run the FinOps loop

Prometheus scrapes every 30 seconds. The reporter's CPU p95 uses a `2m` `rate()` window, so allow
**2-3 minutes** after `task up` or `task demo:waste` before expecting CPU recommendations.

```bash
# 1. Baseline report: p95 usage vs requests, savings, and patches
task finops:report

# 2. Inspect generated artifacts
ls reports/right-sizing-report.md reports/patches reports/missing-request-patches

# 3. Apply generated patches with kubectl patch --type=strategic
task finops:apply-patch
task finops:apply-missing-patch

# 4. After rollouts, re-run the report; all workloads should be OK
task rollout:wait
task finops:report
```

`reports/` is gitignored and intentionally local. Override defaults with task variables:

```bash
task finops:report WINDOW=30m CURRENCY=USD
```

### Exercise the Kyverno guardrails

The default `task up` installs **Audit + Warn** policies so the intentionally bad demo workloads can
be deployed while still producing warnings and PolicyReports.

```bash
# Offline policy fixtures (39 assertions, no cluster required)
task policies:test

# Live PolicyReports for the managed team namespaces
task policies:violations

# Switch label and requests/limits policies to Deny; bounds stay Audit + Warn
task policies:enforce

# Denied by finops-require-labels
kubectl --context kind-finops-lab apply --dry-run=server \
  -f security/fixtures/denied-missing-cost-center.yaml

# Denied by finops-require-resource-requests-limits
kubectl --context kind-finops-lab apply --dry-run=server \
  -f security/fixtures/denied-missing-resources.yaml

# Allowed with an admission Warning from finops-resource-bounds (never blocked)
kubectl --context kind-finops-lab apply --dry-run=server \
  -f security/fixtures/warned-excessive-requests.yaml

# Return to the safe default
task policies:audit
```

`unmanaged-missing-everything.yaml` targets the `unmanaged-test` namespace, which is not labeled
`finops.example.com/managed: "true"`; all three policies skip it. The offline CLI suite covers that
case.

### Reset the waste profile

```bash
task demo:waste
```

This returns policies to Audit + Warn, **deletes and recreates** the four sample Deployments (so
fields added by a previous strategic patch, such as requests on `analytics-worker`, are actually
removed), waits for rollout, and prints the reminder to wait 2-3 minutes before reporting. A plain
`kubectl apply` would preserve out-of-band fields added by `kubectl patch`.

### Tear down

```bash
task down   # deletes kind cluster finops-lab; reports/ is left untouched
```

The Taskfile only touches the `finops-lab` cluster and the `kind-finops-lab` kube context.

## Sample workloads and expected report

Namespaces `team-checkout` (team `checkout`, cost center `CC-1001`) and `team-analytics` (team
`analytics`, cost center `CC-2002`) are labeled `finops.example.com/managed: "true"`. Each workload
runs a small Python busy/ballast container that uses roughly 10-20m CPU and 50Mi memory.

| Workload | Intent | Labels | Requests / limits |
| --- | --- | --- | --- |
| `team-checkout/checkout-api` | Healthy baseline | complete | `100m` / `128Mi`; `250m` / `256Mi` |
| `team-checkout/checkout-legacy` | Severely over-provisioned | complete | `1000m` / `2Gi`; `1500m` / `3Gi` |
| `team-analytics/analytics-worker` | Missing requests/limits (unallocated) | complete | none |
| `team-analytics/analytics-legacy` | Missing `cost-center` label | missing `cost-center` | `40m` / `128Mi`; `100m` / `256Mi` |

Representative `task finops:report` output after telemetry has been collected:

| Status | Workload | CPU req → p95 → rec | Memory req → p95 → rec | Allocated | Savings |
| --- | --- | --- | --- | ---: | ---: |
| OVERPROVISIONED | `team-checkout/checkout-legacy` | `1000m → 10.8m → 25m` | `2048Mi → 51.5Mi → 96Mi` | €24.09 | €23.36 |
| MISSING_REQUESTS | `team-analytics/analytics-worker` | missing → `9.6m` → `25m` | missing → `51.6Mi` → `96Mi` | €0.00* | — |
| OK | `team-checkout/checkout-api` | `100m → 11m → 25m` | `128Mi → 51.5Mi → 96Mi` | €2.19 | €0.00 |
| OK | `team-analytics/analytics-legacy` | `40m → 5.7m → 25m` | `128Mi → 51.5Mi → 96Mi` | €1.09 | €0.00 |

Summary from that run: **4 workloads analyzed, 1 over-provisioned, 1 missing requests, 2 healthy,
€27.38/month allocated run-rate, €23.36/month potential savings, 1 chargeback label gap**.
`*` Allocated cost excludes missing request components.

Generated strategic merge patch for `checkout-legacy` (also written to
`reports/patches/team-checkout-deployment-checkout-legacy.yaml`):

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: checkout-legacy
  namespace: team-checkout
spec:
  template:
    spec:
      containers:
        - name: legacy
          resources:
            requests:
              cpu: 25m
              memory: 96Mi
            limits:
              cpu: 50m
              memory: 192Mi
```

Apply it with:

```bash
kubectl patch deployment checkout-legacy -n team-checkout \
  --type=strategic \
  --patch-file reports/patches/team-checkout-deployment-checkout-legacy.yaml
```

`task finops:apply-patch` and `task finops:apply-missing-patch` do this for every generated file.
Do **not** apply a patch file with `kubectl apply -f`: it is a partial Deployment, not a complete
manifest.

After both right-sizing and missing-requests patches are applied and rolled out, the sample
workloads' requests fall from **1.14 CPU / 2.25 GiB** to **0.19 CPU / 0.44 GiB** (about 83% less
requested CPU and 81% less requested memory). In a verified run, the second report showed all four
workloads `OK` and total allocated run-rate of **€4.75/month**. P95 values vary slightly between
runs because the demo containers have a small startup/working cycle; thresholds and minimums are
deliberately conservative.

## FinOps reporter

`finops-reporter/finops_reporter.py` uses only the Python standard library. It queries Prometheus
via HTTP, resolves Deployments/ReplicaSets through KSM owner metrics, labels teams from namespace
and pod labels, and emits Markdown plus YAML.

```bash
task finops:report
# equivalent to a direct invocation against a port-forwarded Prometheus:
python3 finops-reporter/finops_reporter.py \
  --prometheus-url http://127.0.0.1:19090 \
  --window 15m --currency EUR \
  --output reports/right-sizing-report.md --patch-dir reports

# Standalone stdout report with a custom window/rate
python3 finops-reporter/finops_reporter.py \
  --prometheus-url http://127.0.0.1:19090 \
  --window 30m --cpu-rate 0.03 --memory-rate 0.005 --output -
```

Useful flags (see `--help` for the full list):

| Flag | Default | Meaning |
| --- | --- | --- |
| `--prometheus-url` | `http://127.0.0.1:19090` | Prometheus base URL |
| `--namespaces` | `team-checkout,team-analytics` | Comma-separated namespace regex members |
| `--window` | `15m` | p95 lookback window |
| `--step` | `30s` | Subquery resolution |
| `--rate-window` | `2m` | CPU `rate()` window |
| `--currency` | `EUR` | `EUR` or `USD` display symbol (no FX conversion) |
| `--cpu-rate` / `--memory-rate` | `0.025` / `0.004` | Unit rates per core-hour / GiB-hour |
| `--hours-per-month` | `730` | Monthly multiplier |
| `--cpu-headroom` / `--memory-headroom` | `1.3` / `1.3` | Recommendation headroom |
| `--memory-overhead-mib` | `16` | Fixed memory overhead added to p95 |
| `--min-cpu-millicores` / `--min-memory-mib` | `25` / `32` | Recommendation floors |
| `--limit-ratio` | `2` | Recommended limit / request ratio |
| `--min-monthly-savings` | `2` | Minimum savings to label `OVERPROVISIONED` |
| `--overprovision-ratio` | `2` | Minimum request / p95 ratio to flag over-provisioning |
| `--output` | `-` | Markdown path or `-` for stdout |
| `--patch-dir` | `reports` | Directory for generated patch YAML |
| `--timeout` | `10` | HTTP timeout in seconds |

Recommendation formulas:

- CPU request = `max(25m, p95 × 1.3)`, rounded up to `10m`.
- Memory request = `max(32Mi, p95 × 1.3 + 16Mi)`, rounded up to `16Mi`.
- Limits = `2×` recommended request (within the 4× bounds guardrail).
- `OVERPROVISIONED` requires both at least `€2/month` savings and a request/p95 ratio of at least
  `2×` on CPU or memory.
- p95 is computed per pod/container; a Deployment uses the worst replica's p95 for its shared pod
  template, and savings/allocated cost are multiplied by running pod count.
- Severity priority is `MISSING_REQUESTS` > `OVERPROVISIONED` > `INSUFFICIENT_DATA` > `OK`.

**KSM duplicate-series note:** OpenCost's `/metrics` endpoint republishes KSM-compatible series in
addition to the `kube-state-metrics` ServiceMonitor. The reporter and the dashboard restrict KSM
queries to `job="kube-state-metrics"` so each container request is counted once. The dashboard's
allocated-cost panel and the report agree at €27.38/month for the waste baseline.

### Tests

```bash
task test:reporter   # 35 stdlib unittest cases
task validate        # reporter tests + 39 Kyverno CLI assertions + Kustomize renders
```

## Kyverno guardrails

Policies are CEL-based `ValidatingPolicy` resources (`policies.kyverno.io/v1`), scoped to
namespaces labeled `finops.example.com/managed: "true"`, with `autogen` covering Deployments,
StatefulSets, DaemonSets, Jobs and CronJobs.

| Policy | Requirement | Base (`task policies:apply` / `policies:audit`) | Enforce overlay (`task policies:enforce`) |
| --- | --- | --- | --- |
| `finops-require-labels` | Non-empty `team`, `cost-center`, `env` on pod template | `[Audit, Warn]` | `[Deny]` |
| `finops-require-resource-requests-limits` | Positive CPU and memory requests **and** limits on every regular and init container | `[Audit, Warn]` | `[Deny]` |
| `finops-resource-bounds` | Requests ≤ `2` CPU / `4Gi`; limits ≤ `4` CPU / `8Gi`; request ≤ limit; limit/request ratio ≤ `4×` | `[Audit, Warn]` | `[Audit, Warn]` |

- **Audit + Warn** evaluates admission, returns a `Warning:` to `kubectl`, writes to Kyverno
  `PolicyReport` objects, and never blocks the request.
- **Deny** rejects the admission request with a webhook error and the policy name in the message.
- Bounds remain advisory even in the enforce overlay: an unusual workload is surfaced as a warning
  and a PolicyReport, without freezing delivery. See
  [ADR 0003](docs/adr/0003-kyverno-audit-vs-enforce.md).
- Background scans run every 5 minutes, so `task policies:violations` updates after a workload or
  policy change within that interval. Use `task policies:test` for immediate offline feedback.

**Kyverno CLI nuance:** `task policies:test` prints `Pass` in its per-rule summary table for
failures that are only Audit/Warn-mode (the CLI reports admission behavior, not just rule
evaluation). The `kyverno-test.yaml` assertions still validate the raw `fail`/`pass`/`skip`
outcome, so the suite reports **39 tests passed and 0 failed**. Flipping an expected failure to
`pass` makes the test fail as intended.

Policies can be changed at any time:

```bash
task policies:test
task policies:audit      # safe default: warn + report
task policies:enforce    # deny missing labels / missing requests+limits; bounds stay warn
task policies:violations
```

## Resource budget for a laptop

Measured from the running lab with all four sample workloads in their waste profile:

| Item | CPU | Memory |
| --- | ---: | ---: |
| kind node capacity (OrbStack test VM) | 10 vCPU | 5.84 GiB |
| Platform namespaces requests (kube-system, monitoring, opencost, kyverno, local-path) | ~1.61 | ~1.76 GiB |
| Sample workloads requests (waste profile) | 1.14 | 2.25 GiB |
| **Total pod requests** | **~2.75** | **~4.01 GiB** |
| Total pod limits (burst ceilings, not simultaneous reservations) | ~6.00 | ~9.08 GiB |
| Sample workloads requests after applying generated patches | 0.19 | 0.44 GiB |

Give Docker at least **6 GiB RAM** (8 GiB recommended for smoother rolling updates of the 2 GiB
`checkout-legacy` pod) and **4 CPUs**, plus roughly 10 GiB free disk for images and Prometheus'
6-hour local retention. Prometheus runs with `6h` retention and a `2Gi` memory limit; Grafana has
no persistent volume, so dashboards are re-provisioned from the ConfigMap on restart.

## Pinned versions

| Component | Pin |
| --- | --- |
| kind node image | `kindest/node:v1.36.4@sha256:099e049362a1526b2db71494e1947aae99bd16290d7c895f2b7ea312e3cbfaed` (Kubernetes v1.36.4, containerd 2.3.4) |
| `kube-prometheus-stack` | chart `96.11.1` (app v0.96.0); Prometheus `v3.17.0-distroless`, Grafana `13.4.1-distroless`, KSM `v2.21.0`, node-exporter `v1.13.1-distroless`, Prometheus Operator `v0.96.0` |
| OpenCost | chart `2.5.37` / app `1.122.0`; exporter `ghcr.io/opencost/opencost:1.122.0@sha256:8e8f5ef74550f15878689de8ed57bafa3205e1a11e2f8c8b71f8f14b17ee65a1` |
| Kyverno | chart `3.10.0` / app `v1.20.0`; Kyverno CLI test image `reg.kyverno.io/kyverno/kyverno-cli:v1.20.0` |
| Sample workload | `python:3.12.12-alpine3.21@sha256:d4f9227f21409479c7fe92288f2e40b1a56ae591c8ad3b5446dfeaef90f67857` |
| Lab tooling tested | kind v0.26.0, kubectl v1.36.7, Helm v4.0.1, go-task v3.55.0, Python 3.12 / 3.15 |

Chart/image pins live in `Taskfile.yml` and the values/manifests under `gitops/`. Upgrading any pin
is a deliberate change: re-run `task validate`, then `task up`, and re-check the dashboard queries
and reporter against live metrics.

## Repository layout

```text
k8s-finops-guardrails/
├── README.md
├── Taskfile.yml                      # up/down, demo:waste, finops:report, policies:*, ui:*, validate
├── kind/
│   └── cluster-config.yaml           # single-node finops-lab cluster, pinned node image
├── docs/adr/
│   ├── 0001-opencost-for-kubernetes-cost-allocation.md
│   ├── 0002-local-pricing-model.md
│   └── 0003-kyverno-audit-vs-enforce.md
├── gitops/
│   ├── platform/
│   │   ├── namespaces.yaml
│   │   ├── kube-prometheus-stack/values.yaml
│   │   ├── opencost/values.yaml      # local custom pricing, external Prometheus, UI disabled
│   │   ├── kyverno/values.yaml       # single-replica laptop-sized controllers, PolicyReports on
│   │   └── dashboards/               # finops-dashboard.json + Kustomize ConfigMap generator
│   └── workloads/                    # team namespaces + four sample workload profiles
├── security/
│   ├── kyverno-policies/
│   │   ├── base/                     # three CEL ValidatingPolicies (Audit + Warn)
│   │   └── overlays/enforce/         # Deny overlay for labels + requests/limits only
│   └── fixtures/                     # allowed/denied/warned/unmanaged cases + kyverno-test.yaml
├── finops-reporter/
│   ├── finops_reporter.py            # PromQL client, p95 sizing, Markdown + YAML patch writer
│   └── test_finops_reporter.py       # 35 stdlib unit tests
├── .github/workflows/ci.yml          # reporter tests, JSON/Kustomize checks, Kyverno CLI, Helm template
└── LICENSE
```

## Task reference

| Command | Purpose |
| --- | --- |
| `task up` | Create cluster, install pinned platform, apply policies and workloads, wait for rollout |
| `task down` | Delete the `finops-lab` kind cluster |
| `task status` | Show nodes, Helm releases, pods and active policy actions |
| `task demo:waste` | Reset sample deployments to the waste profile in Audit + Warn mode |
| `task finops:report` | Query Prometheus, write `reports/right-sizing-report.md` and patch YAML |
| `task finops:apply-patch` | Apply generated over-provisioned right-sizing patches |
| `task finops:apply-missing-patch` | Apply generated missing-requests patches |
| `task policies:test` | Run 39 offline Kyverno CLI assertions in Docker |
| `task policies:audit` / `policies:enforce` | Switch policies between Audit + Warn and Deny overlay |
| `task policies:violations` | Show live PolicyReports for `team-checkout` and `team-analytics` |
| `task ui:grafana` / `ui:prometheus` / `ui:opencost` | Port-forward local UIs |
| `task test:reporter` | Run 35 Python unit tests |
| `task validate` | Reporter tests, Kyverno CLI tests, and Kustomize render checks |

## Architecture decisions

- [ADR 0001: OpenCost for Kubernetes cost allocation](docs/adr/0001-opencost-for-kubernetes-cost-allocation.md)
  — why OpenCost over cloud billing exports, commercial platforms, or a PromQL-only cost report.
- [ADR 0002: Local pricing model instead of cloud billing APIs](docs/adr/0002-local-pricing-model.md)
  — why a documented EUR price book keeps the lab deterministic and offline, and its limits as a
  showback model.
- [ADR 0003: Kyverno audit-first FinOps guardrails](docs/adr/0003-kyverno-audit-vs-enforce.md)
  — why labels/requests start in Audit + Warn, why bounds stay advisory, and how to move to Deny.

## Troubleshooting

| Symptom | Resolution |
| --- | --- |
| `task: command not found`, or `task` prints Taskwarrior errors | Install/use go-task v3.55.0, not Taskwarrior; see the task runner caveat above. |
| Reporter shows `INSUFFICIENT_DATA` or CPU `n/a` right after `up`/`demo:waste` | Wait 2-3 minutes for at least two Prometheus scrapes inside the `2m` CPU rate window, then rerun `task finops:report`. |
| Pods stay `Pending` with `Insufficient memory` | Increase Docker/OrbStack VM memory to at least 6 GiB (8 GiB recommended) and retry. |
| Node image crashes during kind CNI/sandbox setup | Use the pinned `kindest/node:v1.36.4` image; an older `v1.33.0` node image with containerd 2.0.5 crashed under OrbStack in testing. Delete and recreate only the `finops-lab` cluster. |
| Generated patch fails under `kubectl apply -f` | Apply with `kubectl patch <kind> <name> -n <ns> --type=strategic --patch-file <file>`; `task finops:apply-patch` does this automatically. |
| `analytics-worker` still has requests after `demo:waste` | Use the current `demo:waste` task: it deletes and recreates the four sample Deployments so out-of-band strategic-patch fields are cleared. |
| Dashboard change not visible in Grafana | Wait a few seconds for the Kubernetes sidecar to reload; verify the ConfigMap has label `grafana_dashboard=1` and check the Grafana pod logs. |
| Policies changed but `policies:violations` looks stale | Background scans run every 5 minutes; wait for the next scan or run `task policies:test` for immediate offline results. |

## License

MIT. See [LICENSE](LICENSE).
