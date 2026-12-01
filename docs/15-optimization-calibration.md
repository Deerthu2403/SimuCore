# 15 · Optimisation and self-calibration

Phase 9. Two parts that build on the what-if simulation (doc 14):

* **NSGA-II** searches configurations of the bank (replicas, worker slots, vCPU, memory, servers)
  for good compromises between latency, cost, utilisation, failure risk and availability, and
  recommends some of them, each with its trade-offs. **Recommendations only**: nothing is applied
  to the bank; a recommendation can be inspected in the 3D what-if mode against the current
  configuration.
* **Recursive least squares** keeps the simulation model calibrated: it compares the model's
  predictions with the bank's measurements and updates the model's parameters step by step,
  with guards against unstable updates, and records every update.

| Part | Where |
|---|---|
| NSGA-II (generic, mixed variables, constraints) | `backend/app/optimize/nsga2.py` |
| The bank as an optimisation problem | `backend/app/optimize/problem.py` |
| Runs, recommendations, trade-offs | `backend/app/optimize/recommend.py`, `report.py`, `service.py` |
| RLS estimator with guards | `backend/app/calibration/rls.py` |
| Self-calibration cycle | `backend/app/calibration/selfcal.py`, `backend/app/whatif/service.py` |
| API | `backend/app/api/optimize.py` |
| Storage | `database/migrations/008_optimization.sql` (`optimization_result`, `calibration_event`) |
| 3D and panel | `frontend/src/twin/optimize.ts`, `frontend/src/ui/Optimize.tsx` |
| Tests | `backend/tests/test_optimize.py`, `test_selfcal.py`, `frontend/src/test/optimize.test.ts`, e2e U43–U45 |
| Experiments | `backend/live/optimization_experiment.py`, `backend/live/selfcal_live.py` |

## 1. The optimisation problem

**Decision variables**, per banking service: replicas (1–3), worker slots (8–128), vCPU share per
replica (0.25–1: a Python process cannot use more than one core), memory per replica
(128–1024 MB); and the number of servers (1–4). The first replica of each service runs on the
bank's host, further replicas are spread over the added servers. 33 variables in all.

**Constraints**, realistic for this bank:

* the vCPUs and memory placed on each server stay within 80 % of it (the rest for the operating
  system); a server has as many cores as the bank's host;
* the monthly cost stays within a budget;
* at normal and at peak load at least the availability target (default 99 %) of customer
  requests succeed;
* the Database Service keeps one replica: it owns one SQLite file and cannot be scaled out by
  copying it.

**Objectives**, all computed by simulating the configuration (doc 14) at the load measured when the
virtual state was taken (*normal*), at a multiple of it (*peak*, default ×3), and with one replica
of each critical service (criticality 4–5) crashing in turn:

| Objective | Computed as |
|---|---|
| latency | customers' p95 latency at peak |
| cost | vCPUs × 25 + GB × 3.4 + servers × 70 USD per month: an illustrative price list of the order of on-demand cloud prices, not a quote |
| CPU and memory utilisation | mean over the busy services of CPU used / vCPU allocated and memory used / memory allocated, at peak |
| failure risk | share of customer requests lost when one replica of a critical service fails, averaged over the critical services |
| unavailability | 1 − share of successful customer requests at normal and peak load (maximising availability) |

All candidates are simulated with the same random numbers, so differences come from the
configurations.

## 2. NSGA-II

Implemented from Deb et al. (2002): fast non-dominated sorting, crowding distance, binary
tournament on (rank, crowding), elitist survival of parents and offspring, constrained domination
(a feasible solution beats an infeasible one; infeasible ones are ranked by their total
violation). Real variables: bounded simulated binary crossover and polynomial mutation; discrete
variables: uniform crossover and a mutation that moves to a neighbouring value (or rarely any).
Deterministic for a seed; evaluations are cached; batches run in parallel processes.

A first version used the unbounded form of simulated binary crossover; on ZDT1 it reached an IGD
of 0.17 after 25 000 evaluations instead of the published ≈ 0.005. With the bounded form of Deb's
reference code it reaches 0.0046.

## 3. Recommendations

The Pareto front holds configurations that are each better than the others in some objective.
Four are recommended, one per priority, with what each gains and gives up against the current
configuration and against the other three:

* **cheapest**: the lowest cost that keeps the availability target;
* **fastest**: the lowest p95 latency at peak;
* **resilient**: the fewest requests lost when a replica fails;
* **balanced**: the knee of the front, closest to the best value of every objective at once
  (objectives scaled to 0–1 over the front).

The current configuration is evaluated the same way and shown next to them, with the number of
front configurations that beat it in every objective at once (often none: then every improvement
costs something, and the report says so). The report never calls a configuration optimal.

## 4. Self-calibration with recursive least squares

Every minute while the bank is live and healthy (and on demand), a cycle:

1. averages the bank's measurements over 20 s;
2. **predicts** that situation with the current model (the measured workload, simulated) and
   computes the errors: mean latency per service (relative, at least 10 ms), CPU (points), calls
   per link (relative);
3. **updates** by RLS, one observation per cycle:
   * own processing time = `own_ms + own_ms_per_rps × load` (new in this phase: services slow
     down with load). Observation: the own time that would have made the prediction right, i.e.
     the one used plus the service's *own* share of the latency error: its error minus the
     latency errors of the services it waits for, times the calls it makes, all measured at the
     services themselves (without the subtraction callers absorbed their callees' errors; with the
     callers' link latency instead, the HTTP client's overhead distorted it on the real bank);
   * CPU % = `idle + load × cpu_ms / 10`, against the measured CPU (this separates background CPU
     from CPU per request, a limit noted in doc 14);
   * calls per request on each link, against the measured calls per second;
4. **predicts again**: the errors after. If the latency error did not go down (within 2 %), the
   whole update is undone. The next cycle's errors before are the honest out-of-sample test.

**Guards against unstable updates**: below 3 % latency error a cycle changes nothing (the rest is
measurement noise); only services that are healthy, busy (≥ 0.5 requests/s), error-
free and without a queue take part; an observation whose error is beyond 4 standard deviations of
what the estimator expects is rejected (four in a row are taken as a real change, and the
covariance is widened); each parameter moves at most 50 % (at least a set minimum) per cycle and
stays within physical bounds; the covariance is kept symmetric with a capped trace; forgetting
factor 0.98. A batch calibration (doc 14) restarts the estimators from its result.

Every cycle is stored (`calibration_event`): parameters before and after, errors before and
after, eligible services, each estimator's decision and reason.

## 5. API

| | |
|---|---|
| `GET /api/v2/optimize/model` | variables, objectives, constraints, prices |
| `POST /api/v2/optimize` | start an optimisation (peak factor, budget, availability target, population, generations, seed) |
| `GET /api/v2/optimize/jobs/{id}` | progress |
| `GET /api/v2/optimize/runs`, `/runs/{id}`, `/runs/{id}/report` | results and report |
| `GET /api/v2/whatif/calibration` | current parameters, estimators, recent cycles |
| `POST /api/v2/whatif/calibration/cycle` | one cycle now |
| `GET /api/v2/whatif/calibration/history` | stored cycles |

The POSTs calculate and store; none reaches the bank.

## 6. In the 3D interface

The *Optimise* tab: settings and a run with progress; two charts of the front, cost against p95 at
peak and cost against failure risk, with the current configuration and the four recommendations
marked (hover for all five objectives, click to select); the recommendations with their
trade-offs and changes; current → selected for every objective and every service's resources;
the self-calibration: last cycle, error before and after over the cycles, parameters, *calibrate
now*.

**Inspect in 3D against the current configuration** runs both in the what-if mode at the same peak
load: the scene shows the optimised configuration (added servers with their replicas, simulated
statuses), *Baseline / Alternative* switches to the current configuration, and the what-if tab
compares them service by service. Nothing is applied.

## 7. Results

Repeatable experiments on the simulation ([report](../backend/results/optimization.md)) and a live
run on the bank ([report](../backend/results/selfcal_live.md)).

**NSGA-II on benchmarks** (five seeds, 25 100 evaluations): IGD 0.0046 on ZDT1, 0.0049 on ZDT2
(published NSGA-II ≈ 0.005), 0.067 on DTLZ2 with three objectives.

**NSGA-II against random search on the bank**, the same number of simulated configurations (≈ 243)
for both, hypervolume over five seeds:

| Peak load | NSGA-II | Random search | NSGA-II better in |
|---|---|---|---|
| ×3 | 0.152 ± 0.012 | 0.153 ± 0.004 | 3 of 5 seeds |
| ×8 | 0.139 ± 0.016 | 0.136 ± 0.003 | 4 of 5 seeds |

At this budget NSGA-II is **not clearly better than random search** on the bank. At the bank's
light load almost every configuration has the same latency (the transaction service's calls one
after another set its floor), so the front is shaped by cost and resilience, which random sampling
covers nearly as well; a population of 24 also keeps fewer front points than random search
retains. Where resources start to matter (×8) NSGA-II is ahead in four of five seeds, modestly.
The algorithm itself meets published quality on the benchmarks; its advantage on this problem
would need a harder setting or a larger budget to show clearly.

**Robustness**: the recommendations, simulated again with three other random seeds, keep their
character: the resilient one stays at 0 % requests lost when a replica fails, the cheapest one
stays the cheapest at about the same latency (254 ms found, 251–259 ms with other seeds).

**Self-calibration on a simulated "true" bank** whose services slow down with load: held-out
prediction error from 28.6% to 8.5% on average over five seeds, after twelve cycles.

**Self-calibration on the real bank** (learning at 10, 20 and 30 requests/s, tested at 15 and 25):

| Load | Latency error, batch-calibrated only | with RLS | CPU error (points), batch / RLS |
|---|---|---|---|
| 15 req/s | 1.2 % | 1.6 % | 1.76 / 1.52 |
| 25 req/s | 3.1 % | 1.8 % | 2.22 / 1.82 |

The batch-calibrated model of Phase 8 already fits the bank within about 3 % across these loads:
the bank's services do not measurably slow down with load in this range. Eleven of twelve cycles
therefore changed nothing (dead band); one update was accepted. RLS brings little here, but it no
longer harms. **The first live run did harm**: with the callers' link latency in the error
attribution (which includes the HTTP client's own overhead) the RLS model was 7–11 % off where the
batch model was 1–2 %; eleven of twelve updates were undone, but the one accepted made the model
worse at the test loads. Attributing errors where they are measured, at each service, and the dead
band fixed it; the synthetic experiment had not shown the problem because there the measurements
come from the model itself.

## 8. Limits

* Every objective is a simulation result: the model's accuracy and limits (doc 14) apply. CPU
  overload is underestimated and failures of dependencies used by only some requests are
  overestimated there.
* At the bank's light load almost every configuration has the same latency; the front is shaped by
  cost and resilience. Recommendations for much higher loads extrapolate the model.
* Prices are illustrative. Replicas on added servers are assumed to be reachable like local ones
  (no extra network delay).
* Self-calibration learns only from normal operation; it cannot improve how the model behaves
  under faults. On this bank there was little to learn: its gains were shown on a simulated bank
  with a known load dependence, and on the real bank it mainly keeps the error from growing.
