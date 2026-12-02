# 20 · Algorithms

A short explanation of every algorithm in SimuCore: what it does here, its key settings, and
where it is described and tested in detail.

## 1. Health statuses (digital twin core)

Every component of the twin has one of six statuses: healthy, warning, overloaded, failed,
recovering, unknown. They are rules on measurements, never on predictions:

* **failed**: unreachable, or at least half of the requests fail (5xx);
* **overloaded**: worker slots, queue, CPU or memory near their limits;
* **warning**: latency or errors above the service's normal range, or a dependency failed;
* **recovering**: was failed and works again; healthy after five good observations;
* **unknown**: no current measurement (contact lost, or the source is stale).

An unreachable service is failed at once; failing requests must persist for two observations (one
every 2 s), so a single odd sample does not flip a status. *Root causes* follow failed dependencies down to the components that explain the others.
Details and thresholds: [doc 10](10-digital-twin-core.md).

## 2. Isolation Forest: is this moment unusual?

Unsupervised. An isolation forest builds random trees that split the data on random features at
random values; an unusual point is isolated in few splits, so its average path length *h(x)* is
short. Score: *s(x) = 2^(−E[h(x)] / c(n))*, near 1 for anomalies, around 0.5 or below for normal
points (*c(n)* is the average path length of an unsuccessful search in a binary tree of *n*
points).

Here: one forest per service, trained only on normal operation of the simulated bank. Inputs: eight
metrics normalised with the service's own normal profile, plus CPU and bytes per request and the
largest and typical deviation. An anomaly is confirmed when the score stays above the service's
threshold; the largest contributions name the kind of condition (traffic, resources, latency,
errors, database, connections). It describes *now*, not the future.
[doc 12](12-ai-module.md)

## 3. XGBoost: will it degrade or fail within two minutes?

Supervised gradient-boosted decision trees: each new tree fits the gradient of the loss of the
trees before it; the sum of all trees, through a logistic function, gives a probability. Here two
classifiers (degradation, failure), trained on labelled synthetic recordings: for a moment *t* the
label is 1 if the condition begins in (*t* + 4 s, *t* + 120 s]. Features over the last 60 s (level,
means, change, trend, fluctuation, distance to limits, state of dependencies). Probabilities are
calibrated by isotonic regression; a warning opens when the probability exceeds the threshold (set
for 80 % precision) twice in a row. The reasons shown are the features' contributions
(`pred_contribs`, SHAP values of the trees). [doc 12](12-ai-module.md)

## 4. Failure propagation: dependency graph and BFS

A directed graph: a node per component, an edge *a → b* when *a* depends on *b*, built from the
twin's current structure. Edge strength = mode × weight of the dependency map (required 1.0,
degradable 0.5, best effort 0.1; runs-on 1.0, network 0.7, monitoring 0.25).

From each failed component (impact 1) a breadth-first search walks to its dependents; the impact
reaching a node is the product of the strengths along the path, and the strongest path wins (a node
is visited again only if a stronger path is found, so it also ends on cycles; paths below 0.05 are
not followed). Several failures combine as independent causes: 1 − Π(1 − impactᵢ). Levels: severe
≥ 0.75, high ≥ 0.4, moderate ≥ 0.15, low ≥ 0.05. Score = impact × criticality. Each live failure
opens an event that is judged 60 s later against what the components' own measurements showed.
[doc 13](13-failure-propagation.md)

## 5. Discrete-event simulation (SimPy)

Every request is a SimPy process that goes through what the real services do: admission (crashed:
connection refused; downtime or full memory: 503; waiting queue as long as the worker slots, for
at most 1 s), work (injected latency, log-normal own processing time, CPU through a one-core
interpreter shared in 5 ms slices), and calls to dependencies (calls per request, circuit breakers,
network delay, timeouts after which the callee keeps working). Workload: Poisson arrivals at the
services customers call. Baseline and alternative run with the same random numbers. Checked
against M/M/1, M/M/c (Erlang C), M/D/1 (Pollaczek–Khinchine), Erlang B and processor sharing.
Calibrated on measurements: own processing times and their spread are corrected until the simulated
latencies match the measured ones. [doc 14](14-whatif-simulation.md)

## 6. NSGA-II: multi-objective optimisation

NSGA-II (Deb et al., 2002) keeps a population of candidate configurations and, each generation:
creates children by tournament selection, crossover and mutation; sorts parents and children into
Pareto fronts (fast non-dominated sorting: a solution dominates another if it is no worse in every
objective and better in one); fills the next population front by front; and in the last front
prefers solutions in sparse regions (crowding distance), which keeps the front spread out.
Constraints by constrained domination (feasible beats infeasible; infeasible ones by total
violation).

Here: 33 decision variables (per service replicas, worker slots, vCPU share, memory; number of
servers), five objectives computed by simulation (p95 latency at peak, cost, utilisation,
requests lost when a replica fails, failed requests), constraints on server capacity, budget and
availability. Four recommendations are taken from the front for different priorities, each with
its trade-offs. Checked on ZDT1, ZDT2 and DTLZ2 against their known fronts.
[doc 15](15-optimization-calibration.md)

## 7. Recursive least squares: self-calibration

Estimates θ in *y = φᵀθ* one observation at a time:

* error *e = y − φᵀθ*; gain *K = Pφ / (λ + φᵀPφ)*; update *θ ← θ + K e*;
* covariance *P ← (P − K φᵀ P) / λ*, with forgetting factor λ = 0.98 (older observations count
  less, so the estimate follows slow changes).

Here: per service, own processing time = θ₀ + θ₁ × load and CPU = idle + load × CPU per request; per
link, calls per request. Observations come from comparing the simulation's prediction of the
measured situation with the measurement, each service's error reduced by what its dependencies'
errors explain. Guards: a 3 % dead band, rejection of observations beyond 4 standard deviations,
step limits, parameter bounds, a capped covariance, and undoing any update that does not reduce
the error. [doc 15](15-optimization-calibration.md)

## 8. Where they meet

Measurements → statuses (rules) → propagation (BFS) on every change; the same measurements → AI
opinions (Isolation Forest, XGBoost), shown beside the statuses; a calibrated copy → simulation
(SimPy) → optimisation (NSGA-II); measurements against simulated predictions → RLS → the
simulation's parameters. Each algorithm is judged against measurements of the running bank in its
document and in [doc 18](18-testing-and-evaluation.md).
