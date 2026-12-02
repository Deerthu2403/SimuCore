# 19 · Demonstration workflow

A walk through the whole system in about 25 minutes. Everything runs on one PC with synthetic data.

## Before the audience arrives

```powershell
docker compose --env-file .env -f infra/docker-compose.yml up -d --build
cd banking-sim
.\.venv\Scripts\python bankctl.py reset
.\.venv\Scripts\python bankctl.py up
.\.venv\Scripts\python bankctl.py workload normal --rps 10 --duration 7200
```

Leave the workload running in its own terminal. Wait about two minutes so that the measuring windows
and the AI's profiles fill, then open http://localhost:8080 (Edge or Chrome, full screen). Keep a
second terminal in `banking-sim` for the faults below.

## 1. Sign-in and roles (2 min)

* The page shows only the sign-in: without a session there is no data at all.
* Sign in as the administrator from `.env`. The top bar shows the user and the role.
* Point out: viewers only look; operators run simulations; only an administrator approves, never
  their own request; everything is in the audit trail.

## 2. The live twin (3 min)

* The 3D data centre: eight banking services as racks, the database, the bank host, the network,
  monitoring, the client entry and the external payment network. Lights moving along the arcs are
  the measured requests.
* Click *Transaction Processing*: live metrics with history, its dependencies, events.
* *Dependencies* (key D): the graph of what it needs and what needs it.
* Grafana (http://localhost:3000) shows the same measurements from PostgreSQL.

## 3. A failure and its propagation (4 min)

```powershell
.\.venv\Scripts\python bankctl.py kill payment
```

* Within about two seconds Payment Gateway turns red (failed), with the reason; an alert and a
  message appear.
* *Failure impact* tab: Payment is the origin; Transaction Processing (high, 60 %) and the client
  entry (moderate) are affected, with the dependency chain; the teal pulse runs along the path.
  Point out what is **not** affected: Database and Notification, because Payment depends on them.
* After 60 s the event is judged: what was predicted against what the measurements showed.

```powershell
.\.venv\Scripts\python bankctl.py start payment
```

* Payment becomes *recovering*, then healthy; the propagation marks disappear.

## 4. Anomaly and prediction (4 min)

```powershell
.\.venv\Scripts\python bankctl.py fault database latency --latency-ms 150 --duration 90
```

* The database turns *warning*; its callers slow down. *AI insights* tab: the Isolation Forest
  marks the database as unusual (purple dashes), with the metrics that make it unusual.

For the prediction, a slow memory leak (run a few times, about every 3 s, with growing magnitude
0.3, 0.5, 0.7, 0.85, 0.95, 1.0):

```powershell
.\.venv\Scripts\python bankctl.py fault account resource_exhaustion --mode memory --magnitude 0.5 --duration 90
```

* Before the account service fails, a pink arc and a message announce a failure predicted within
  two minutes, with its probability and reasons (XGBoost). Then the failure comes.

```powershell
.\.venv\Scripts\python bankctl.py clear
```

## 5. What-if simulation (4 min)

Press W (what-if mode). The scene takes a blue tint: from now on it shows a simulation, not the bank.

* Select Payment Gateway, *Fail it* from 30 s, then *Add virtual server* for the database; *Run
  simulation*. In about 3 seconds: the simulated bank, a timeline to scrub, *Baseline / Alternative*,
  and the comparison per service. Point out that the real Payment Gateway is still healthy.
* Download the Markdown report.

## 6. Optimisation and approval (5 min)

*Optimise* tab: *Find configurations* (population 24, 10 generations, about a minute).

* The two charts: cost against p95 latency, cost against requests lost when a replica fails. The
  square is the current configuration; the coloured points are the four recommendations.
* Read one recommendation's trade-offs: no configuration is best in everything.
* *Inspect in 3D against the current configuration*: the scene shows the added server and
  replicas, at the same peak load; switch Baseline / Alternative.
* *Request approval to apply*. The note says it: an administrator other than the requester decides,
  and SimuCore applies nothing. (To show the four-eyes rule, sign in as a second administrator or
  operator; the requester cannot approve their own request.)
* The audit trail below lists the sign-in, the optimisation, the request.

## 7. Self-calibration (2 min)

*Optimise* tab, *Self-calibration*: the cycles that ran every minute, the latency error before and
after each, the parameters (processing time, its growth with load, CPU). *Calibrate now* runs one.

## 8. Results (1 min)

Show [doc 18](18-testing-and-evaluation.md): the measured results of the ten end-to-end
experiments, the test suites, and what did not work as hoped (the payment crash overestimated by
the simulation, CPU starvation underestimated, NSGA-II only modestly ahead of random search on
this bank).

## Afterwards

```powershell
.\.venv\Scripts\python bankctl.py down
```

If something goes wrong: `docker compose -f infra/docker-compose.yml ps` (every service healthy?),
`docker compose -f infra/docker-compose.yml logs backend --tail 50`, `bankctl.py status`.
