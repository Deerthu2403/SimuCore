# 14 · What-if simulation

Phase 8. A discrete-event simulation (SimPy) of the bank that lets one try alternative situations
and configurations (failures, more workload, slow components, other resources, more servers)
without touching the running infrastructure. It works on a **virtual state**: a copy of the
infrastructure taken from the digital twin and calibrated on its measurements. Nothing in a
simulation writes to the twin or reaches the bank.

| Part | Where |
|---|---|
| Virtual state, taken from the twin | `backend/app/whatif/state.py` |
| The ten kinds of change | `backend/app/whatif/scenarios.py` |
| Discrete-event engine | `backend/app/whatif/engine.py` |
| Calibration, baseline + alternative run | `backend/app/whatif/calibrate.py` |
| Statuses, comparison, report | `backend/app/whatif/compare.py` |
| Service, API | `backend/app/whatif/service.py`, `backend/app/api/whatif.py` |
| Storage | `database/migrations/007_whatif.sql` (table `whatif_run`) |
| 3D what-if mode | `frontend/src/twin/whatif.ts`, `frontend/src/ui/WhatIf.tsx`, scene |
| Tests | `backend/tests/test_whatif.py`, `frontend/src/test/whatif.test.ts`, e2e U40–U42 |
| Validation on the real bank | `backend/live/whatif_validation.py` → `backend/results/whatif_validation.md` |

## 1. The model

Every request is a SimPy process that goes through what the real services do with it
(`banking-sim/bankcommon`):

* **Admission.** A crashed replica refuses the connection (on Windows that takes the client's 0.5 s
  connect timeout; in containers about nothing). A replica in downtime, or whose memory is at
  95 % of its budget, answers 503 at once. When as many requests wait as the service has worker
  slots, a new one is rejected; otherwise it waits for a slot, at most 1 s.
* **Work.** Injected latency (inside the slot, as the fault engine adds it), then the service's own
  processing time, log-normal. The part of it that needs the CPU goes through the replica's
  **interpreter**: a Python process has one interpreter lock, so each replica is a one-core CPU,
  shared in 5 ms slices with everything else that needs it (requests, a CPU fault's burner
  threads); replicas on a server share its cores when there are more processes than cores. While
  other threads compete for it, the event loop must win it back at every await point: 6 times per
  incoming request and 8 per outgoing call (counted in the code, not fitted), within the call's
  timeout.
* **Calls.** For each dependency the measured number of calls per request (a fraction is a
  probability). Each call passes the caller's **circuit breaker** (5 failures open it for 3 s, then
  one probe), the **network** (congestion adds delay; a lost packet costs a 300 ms retransmission)
  and the callee's admission. A call longer than the dependency's **timeout** fails for the caller
  while the callee keeps working on it, as in reality. A failed *required* call fails the request;
  degradable and best-effort ones do not. Best-effort calls that the measurements show to happen
  after the answer (Notification looks up the customer asynchronously) are made outside the slot.
* **Workload.** Poisson arrivals at each service that receives requests from outside: its
  measured requests minus the calls it receives from other services.

Measured like the monitoring measures the bank: requests per second, 5xx share, latency around every
request that reached a live replica (rejections included), busy slots, waiting requests, CPU (one
core = 100 %), memory; per link calls, failures, mean duration and circuit state. Per bucket of
2 s for the timeline, and over the run after a warm-up for the summary.

The engine was checked against queueing theory, where exact answers exist: M/M/1 mean response time,
M/M/c with Erlang C, M/D/1 with Pollaczek–Khinchine, Erlang B loss without a queue, and the
interpreter as an M/M/1 processor-sharing queue. All within 6–10 % over 900 simulated seconds.

## 2. The virtual state and its calibration

`from_twin` copies the twin's structure and dependency map and takes from its measurements, averaged
over a window (default 20 s): calls per request per link, external requests per service, CPU per
request, memory, and each service's own processing time = mean latency minus the time spent in its
calls. `calibrate` then simulates that measured situation and corrects each service's own time
(additively, for the mean) and the spread of its distribution (for the p95/mean ratio), five rounds,
until the simulated latencies match the measured ones. The result is reported: on the running bank
at 10 requests/s the model reproduced the measured mean latency within 3–6 % and the p95 within
5–7 % on average over the eight services, and the requests per second within 3 %.

A state is recalibrated when it is older than 10 minutes or the twin's structure changed.

## 3. Scenarios

| # | Change | Parameters | Effect in the model |
|---|---|---|---|
| 1 | `service_failure` | service, at, until, crash / downtime | connections refused, or 503 at once |
| 2 | `load_increase` | factor (≤ 20), at, ramp, one service or all | external arrival rate × factor |
| 3 | `database_slowdown` | latency ms | latency inside each database request |
| 4 | `service_latency` | service, latency ms, jitter | same, any service (e.g. the payment gateway) |
| 5 | `cpu_overload` | service, magnitude 0–1 | burner threads on its interpreter, as the fault engine |
| 6 | `memory_exhaustion` | service, magnitude, or leak MB/s | memory budget fills; at 95 % requests are shed |
| 7 | `network_congestion` | delay ms, loss, one link or all | delay and retransmissions on calls |
| 8 | `add_server` | cores, services | a virtual server with one more replica of each |
| 9 | `resource_change` | slots, replicas, memory budget, host cores | other resources for a service |
| 10 | `service_recovery` | service, down at, up at, startup | crash, then restart; callers recover through their breakers |

A scenario is up to 20 changes, 10–900 simulated seconds, a seed. The **baseline** is the same
virtual state without the changes and with the same random numbers, so differences come from the
changes, not from chance. Runs are bounded (6 million events) and one runs at a time, in a worker
thread, so that the twin's synchronisation is never slowed down.

**Statuses** of virtual components use the twin's six words, decided from simulated values:
failed (unreachable most of the time, or at least half of its requests fail); overloaded (90 % of
slots busy, requests waiting, or requests turned away); warning (5 % of requests fail, or p95 at
least twice the baseline's and 50 ms more); healthy otherwise.

## 4. API

| | |
|---|---|
| `GET /api/v2/whatif/scenarios` | the ten changes, status rules, limits |
| `GET /api/v2/whatif/state` | the virtual state (calibrated if recent) |
| `POST /api/v2/whatif/calibrate?seconds=20` | average the twin's measurements and fit the model |
| `POST /api/v2/whatif/run` | baseline + scenario + comparison; stored |
| `GET /api/v2/whatif/runs`, `/runs/{id}` | stored simulations |
| `GET /api/v2/whatif/runs/{id}/report?format=markdown\|json` | comparison report |

The two POSTs are the only writing requests of the 3D page. They write to SimuCore's own database,
never to the bank.

## 5. What-if mode in 3D

Toolbar button or key **W**. The *What-if* tab: choose a service (or click it in the scene),
add changes (fail it, slow it down, CPU overload, fill its memory, fail and recover, more workload,
worker slots, replicas, a virtual server, slow database, congested network), run. The scene then
shows the simulated bank instead of the live one:

* everything takes a cool blueprint tint with faint scan lines, and a banner says *simulated, the
  bank is not touched* the whole time;
* statuses, loads, flows and failing connections are the simulated ones, at the moment chosen on
  the timeline (scrub or play);
* a virtual server appears as its own machine with the replicas placed on it; the real racks stay
  where they are;
* labels add *simulated: p95 …, … % busy, … % errors*;
* **Baseline / Alternative** switches the scene between the two runs; the tab shows the customers'
  success rate, throughput and p95 for both, a chart of successful requests over time, and every
  service's status, p95, errors, busy slots and waiting requests, baseline → alternative;
* saved simulations open again; each has a Markdown report.

Leaving the mode (W, or *back to the live bank*) shows the live twin again; a virtual object that
was selected is deselected.

## 6. Validation

See section 7 for results. Method (`backend/live/whatif_validation.py`): the bank runs on fresh
synthetic data at 10 requests/s; the model is calibrated once on 30 s of normal load. For each
experiment the prediction is made first and stored unchanged; then the same situation is caused in
the real bank (workload, fault injection, a crash) and measured through the twin for 60 s after
15 s for the 10 s measuring windows to fill; prediction and measurement are compared per service.

## 7. Results

Last run ([full report](../backend/results/whatif_validation.md)): calibration within 3.2 % (mean
latency) and 4.6 % (p95). Median absolute error over the services with at least 1 request/s.

| | Experiment | Mean latency | p95 | Requests/s | Error rate (max diff) | Statuses |
|---|---|---|---|---|---|---|
| V01 | No change, other moment | 1.7 % | 3.5 % | 16.7 % | 0 points | 8/8 |
| V02 | Workload ×2 | 1.4 % | 2.7 % | 13.9 % | 0 points | 8/8 |
| V03 | Workload ×3 | 10.7 % | 8.7 % | 12.3 % | 0 points | 8/8 |
| V04 | Database +150 ms | 3.9 % | 8.2 % | 3.0 % | 0 points | 8/8 |
| V05 | Payment gateway +400 ms | 2.5 % | 9.5 % | 20.9 % | 0 points | 8/8 |
| V06 | Payment gateway crash | 3.8 % | 7.0 % | 12.5 % | **43.6 points** | 7/8 |
| V07 | CPU overload, transaction 80 % | **52 %** | **38 %** | **143 %** | **100 points** | 7/8 |
| V08 | Memory exhaustion, account | 5.4 % | 41.6 % | 20.9 % | 0 points | 8/8 |
| V09 | 2 database slots, database +100 ms | 8.4 % | 25.1 % | 6.0 % | 7.8 points | 8/8 |

**V10 recovery** (account down for 25 s): transaction errors while it was down predicted 100 %,
measured 100 %; errors below 1 % again after the restart: predicted after 15 s, measured after
19 s (both as 10 s windows, as the twin measures).

How to read it:

* Latency and statuses are right in eight of the nine steady experiments, mostly within 10 %.
  The larger p95 errors of V08 and V09 are in services with few requests, where a p95 over 60 s
  rests on a handful of values.
* **Requests per second** are off by 12–21 % already in V01, where nothing changed, and by about the
  same factor at every service: the workload itself sent fewer requests after the calibration
  window (it logs all its synthetic customers in at the start, then reuses their tokens). That is a
  difference in the input, not in the model.
* **V06, the payment crash**: the model predicts 88 % failed transactions, the bank had 44 %. The
  twin measures 1.04 calls from Transaction to Payment per request on average, and the model spreads
  them over all requests. In reality only payments call the gateway (several times each); transfers
  do not. Aggregate measurements cannot tell request types apart, so a failure of a dependency that
  only some requests use is overestimated. Per-route measurements would fix this.
* **V07, the CPU overload, is a failure of the model.** It predicts the transaction service slow
  (1.3 s mean) but working. In reality it failed completely: its interpreter was so starved that
  its calls exceeded their timeouts, its circuit breakers opened, and the twin could not even read
  its metrics. The model's interpreter (a fair queue of 5 ms slices) is far more generous than
  CPython's lock against spinning threads on Windows. Validation found two structural errors here
  (hand-overs of the interpreter after every await, and that they count against the call's
  timeout); both were corrected from the structure of the code, without fitting numbers, but V07
  was run again afterwards and is therefore no longer an independent test, and still wrong.

## 8. Limits

* The model is as good as its calibration: it reproduces the situation it was calibrated on and
  extrapolates with the mechanisms above. What the services do that is not modelled (retries on
  stale connections, connection pools of the HTTP clients, the event loop's own overhead, garbage
  collection, the operating system's scheduler) shows up as error under load.
* CPU per request is measured as process CPU / requests, so background work (metrics, health
  checks) is counted as request work; at low load this overstates the CPU a request needs.
* **Request types**: calls per request are averages over all requests (V06 above).
* **CPU starvation** is badly underestimated (V07 above): do not trust CPU-overload predictions.
* Network congestion and added servers cannot be reproduced in a bank of local processes, so these
  two are not validated against measurements.
* A request's calls are made one after another, in the order of the dependency map; the services
  may order them differently, which changes latencies only when calls fail.
