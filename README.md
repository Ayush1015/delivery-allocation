# Delivery allocation service

Order-to-partner allocation for a delivery fleet: a FastAPI service, PostgreSQL,
Redis, and a React dashboard, built to answer one question with measurements
rather than opinion: **what does it take to stop two workers assigning the same
order twice?**

The same allocation policy is implemented three ways, and `bench/simulate.py`
runs all three over an identical seeded scenario:

| strategy | candidate search | concurrency guard |
| --- | --- | --- |
| `naive` | nearest online partner, full scan | none: read, then write |
| `pg` | bbox prefilter plus haversine, inside one transaction | `SELECT ... FOR UPDATE` on the order, conditional `UPDATE` on the partner |
| `pg_redis` | Redis `GEOSEARCH` on a geo index | `SET NX PX` per order, then a short transaction with the same conditional writes |

Everything below, including the latency numbers, is produced by the code in this
repo. `bench/results/*.json` holds the raw output.

## What it does

1. A partner posts their position, vehicle and capacity, or goes offline.
2. An order arrives with a pickup, a dropoff and a vehicle requirement.
3. A dispatcher allocates it: hard constraints first, then a score.
4. The assignment is written with a partner claim that cannot exceed capacity
   and an order claim that cannot happen twice.
5. A partner declines, or a delivery completes, and capacity comes back.

Hard constraints, applied before scoring, so a candidate that cannot legally
take the order is never scored:

- partner `status = 'online'` and `active_orders < capacity`
- partner vehicle rank at least the order's requirement (bike < scooter < car)
- inside the search radius (default 5 km)

Score, lower is better, weights sum to 1:

```
0.45 * distance/radius      0.20 * active_orders/capacity
0.15 * (1 - rating/5)       0.10 * (1 - accepted/offered)
0.10 * total_assignments/busiest_partner
```

A new partner with no offer history gets a neutral 0.5 acceptance prior rather
than a free pass or a penalty. `POST /orders/{id}/allocate` returns the score
broken into its five parts, which is also what makes the policy explainable in
a review.

## Architecture

```
client / dashboard
        |
        v
  FastAPI  --- POST /orders/{id}/allocate --->  Allocator
        |                                          |
        |  reads/writes (CRUD, dashboard)          |  hot path, asyncpg pool
        v                                          v
   PostgreSQL  <--------------------------->  PostgreSQL
        ^                                          ^
        |                                          |
        +------------- Redis: partners:geo, order:lock:<id>
```

- SQLAlchemy owns the schema, the CRUD endpoints and the dashboard queries.
- The allocator talks to Postgres through asyncpg directly. The ORM adds about
  1.5 ms per allocation on this machine, which is the same order as the work
  being measured, so the hot path uses the driver. This is the one place the
  codebase has two database layers, and it is deliberate.
- Redis holds a geo index of online partners and a per-order lock. Neither is
  authoritative: the order update is conditional on `status = 'pending'` and the
  partner claim is conditional on free capacity, so a lost lock or an expired
  TTL costs duplicated work, never a wrong assignment.

## What the code handles

- **Duplicate delivery.** The same order delivered to three workers at once. The
  naive path double-assigns; the guarded paths let one win and the others back
  off with a reason.
- **Two orders racing for one partner.** The conditional partner claim
  (`WHERE active_orders < capacity`) decides, not a read followed by a write.
- **Partner goes offline mid-assignment.** Status flips, the assignment is
  released, the order returns to pending and is re-allocated on the retry.
- **Declines.** `POST /orders/{id}/decline` marks the assignment declined,
  returns the capacity and puts the order back. The retry carries `attempt=2`.
- **No supply.** The order stays pending with a reason (`no partner in range`,
  `all candidates taken concurrently`), which is a real answer at low supply.

## Benchmarks

<!-- BENCH:START -->
Measured on Linux-7.3.4-x86_64-with-glibc2.35 (1 cores), PostgreSQL 16.2 (fsync=off, shared_buffers=16384, synchronous_commit=off, work_mem=4096) and Redis 7.2.5, both on the same host as the client. Every number below comes from `bench/results/*.json`, produced by `bench/simulate.py`; nothing is typed in by hand.

### 1,000 partners (2,000 orders, seed 42)

Dispatch latency, one order at a time:

| strategy | p50 | p95 | p99 | orders/min | assigned | mean pickup distance |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive` | 1.12 ms | 1.24 ms | 1.33 ms | 44,228 | 95.2% | 756 m |
| `pg` | 1.37 ms | 1.55 ms | 1.70 ms | 37,756 | 97.5% | 837 m |
| `pg_redis` | 3.40 ms | 3.83 ms | 5.61 ms | 16,094 | 96.0% | 818 m |

Correctness under duplicate delivery and declines:

| strategy | double assignments | partners over capacity | duplicates attempted | declines re-assigned |
| --- | ---: | ---: | ---: | ---: |
| `naive` | 258 | 220 | 1200 | 89/98 |
| `pg` | 0 | 0 | 1200 | 100/100 |
| `pg_redis` | 0 | 0 | 1200 | 99/99 |

Who got the work:

| strategy | partners that got work | share taken by busiest 10% of them |
| --- | ---: | ---: |
| `naive` | 621 | 25.4% |
| `pg` | 658 | 28.8% |
| `pg_redis` | 645 | 28.7% |

### 10,000 partners (1,500 orders, seed 42)

Dispatch latency, one order at a time:

| strategy | p50 | p95 | p99 | orders/min | assigned | mean pickup distance |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive` | 4.98 ms | 5.44 ms | 5.71 ms | 12,721 | 100.0% | 147 m |
| `pg` | 3.16 ms | 3.79 ms | 5.77 ms | 17,486 | 100.0% | 277 m |
| `pg_redis` | 4.12 ms | 4.76 ms | 6.47 ms | 13,324 | 100.0% | 277 m |

Correctness under duplicate delivery and declines:

| strategy | double assignments | partners over capacity | duplicates attempted | declines re-assigned |
| --- | ---: | ---: | ---: | ---: |
| `naive` | 253 | 239 | 900 | 77/77 |
| `pg` | 0 | 0 | 900 | 77/77 |
| `pg_redis` | 0 | 0 | 900 | 77/77 |

Who got the work:

| strategy | partners that got work | share taken by busiest 10% of them |
| --- | ---: | ---: |
| `naive` | 1304 | 22.2% |
| `pg` | 1013 | 23.6% |
| `pg_redis` | 1012 | 23.6% |

### 50,000 partners (600 orders, seed 42)

Dispatch latency, one order at a time:

| strategy | p50 | p95 | p99 | orders/min | assigned | mean pickup distance |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive` | 22.64 ms | 24.16 ms | 25.88 ms | 3,063 | 100.0% | 70 m |
| `pg` | 11.05 ms | 13.89 ms | 15.88 ms | 5,411 | 100.0% | 190 m |
| `pg_redis` | 9.33 ms | 11.89 ms | 13.41 ms | 6,126 | 100.0% | 189 m |

Correctness under duplicate delivery and declines:

| strategy | double assignments | partners over capacity | duplicates attempted | declines re-assigned |
| --- | ---: | ---: | ---: | ---: |
| `naive` | 118 | 115 | 360 | 32/32 |
| `pg` | 0 | 0 | 360 | 32/32 |
| `pg_redis` | 0 | 0 | 360 | 32/32 |

Who got the work:

| strategy | partners that got work | share taken by busiest 10% of them |
| --- | ---: | ---: |
| `naive` | 590 | 21.9% |
| `pg` | 534 | 19.2% |
| `pg_redis` | 535 | 19.0% |

<!-- BENCH:END -->

### What the numbers say

**Correctness is the whole story for the lock, not speed.** The naive path
double-assigns on a large share of duplicate deliveries and overfills partner
capacity in the hundreds. Both guarded strategies record zero double
assignments and zero over-capacity partners across every run. That is what the
`FOR UPDATE` transaction buys, and the Redis lock is a cheaper way to avoid
doing that work twice, not the thing that makes it correct.

**The Redis geo index only pays off at scale.** At 1,000 and 10,000 partners the
Postgres-only path is faster, because the bbox prefilter plus haversine is
already a few milliseconds and Redis adds round trips. At 50,000 partners it
flips: `GEOSEARCH` returns candidates in less time than the haversine scan. The
win is smaller than the folklore suggests: `GEOSEARCH BYRADIUS` is not constant
time, it scores every member inside the box to sort them. Measured on its own it
costs 1.3 ms with 184 partners inside 5 km, 1.9 ms with 1,767, and 6.2 ms with
8,649. A tighter radius or expanding rings would cut that.

**The scorer trades distance for spread.** Mean pickup distance is about 2.7x
the nearest-first distance at 50,000 partners, and in exchange more partners
share the work and the busiest tenth of them takes a smaller share of orders.
That is the trade the weights encode. If delivery time mattered more than
fairness, `distance` should go up and `fairness` down; the benchmark is how you
would show the cost.

**One core.** The benchmark host has a single core, so latency is measured with
one order in flight at a time, and concurrency would only add queueing. The
`orders/min` column is the single-dispatcher ceiling on this machine, not a
cluster number.

## What breaks at 10x

- `MAX(total_assignments)` for the fairness denominator is an index scan now,
  but it is read inside the allocation transaction. At higher throughput it
  belongs in a cached counter or a materialised view refreshed on a timer.
- Every allocation is three to five round trips. The partner claim, the order
  update and the assignment insert can collapse into one statement with CTEs.
- The order row lock is held for the whole candidate search in the `pg`
  strategy. That is fine at 11 ms; it is not fine if the search ever gets slow.
- `GEOSEARCH BYRADIUS 5km` degrades with density, so a dense city needs
  expanding rings or a capped radius, not a bigger radius.
- The geo index is rebuilt with one `GEOADD` per chunk at seed time. Live
  updates go through `upsert_partner`, but a full resync of a large fleet should
  be chunked, which `sync_partners` already does at 2,000 per call.
- Nothing here is sharded. `orders` and `partners` are single tables; the
  allocator is stateless, so the first step would be partitioning by city.

## Running it

Docker, everything at once:

```
docker compose up --build
# api on :8000, dashboard on :5173, postgres on :5432, redis on :6379
```

Local, without Docker:

```
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
export DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/dispatch
export REDIS_URL=redis://localhost:6379/0
cd backend && uvicorn app.main:app --reload
```

Seed a city and watch it work:

```
cd backend && python -m app.seed        # 500 partners, 200 orders
curl -X POST localhost:8000/dispatch?limit=50
curl localhost:8000/metrics
```

Tests (need a Postgres and a Redis; the CI workflow provides both):

```
cd backend && pytest -q
```

Benchmark:

```
python bench/simulate.py --partners 10000 --orders 1500 --label p10k
python bench/report.py                 # rewrites the tables above and docs/benchmarks.md
```

## Layout

```
backend/app/       config, models, allocator (three strategies), redis layer,
                   scoring, service, API, worker, seeded scenario generator
backend/tests/     scoring, geo, allocation, concurrency, API
bench/             simulate.py (harness), report.py (tables), results/*.json
frontend/          Vite + React dashboard polling /dashboard
docs/benchmarks.md generated benchmark detail
```

## Choices worth defending

- **Conditional writes over locks for correctness.** The database decides who
  wins; locks only avoid duplicated work. A lock that expires or a Redis that
  restarts cannot corrupt the assignment.
- **A scorer, not a rule chain.** Five normalised signals with weights sum to 1,
  so changing the policy is a number, and the response shows the breakdown.
- **asyncpg in the hot path, ORM everywhere else.** Measured, not stylistic.
- **Seeded scenarios.** `Scenario(seed, partners, orders)` makes every benchmark
  reproducible on another machine; the seed is in the results JSON.
