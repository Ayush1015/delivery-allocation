# Benchmarks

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
