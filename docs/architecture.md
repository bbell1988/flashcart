# Architecture

## Overview

```
                         ┌─────────────────────┐
                         │   API Gateway/LB     │
                         │ (Kubernetes Ingress) │
                         └──────────┬───────────┘
                                    │
                         ┌──────────▼───────────┐
                         │   Order API (FastAPI) │
                         │  - Auth (JWT/RBAC)    │
                         │  - Rate limiting      │
                         │  - Orders/Products API│
                         └──────┬───────┬────────┘
                                │       │
                 writes/reads   │       │ publishes events
                                │       │
                 ┌──────────────▼┐   ┌──▼──────────────────┐
                 │  PostgreSQL    │   │  Message Broker     │
                 │  (orders,      │   │  (RabbitMQ)         │
                 │  inventory,    │   │  topics: order.*    │
                 │  users)        │   └──────────┬──────────┘
                 └───────┬────────┘              │
                         │                        │
                 ┌───────▼────────┐      ┌────────▼─────────────┐
                 │  Redis          │      │  Inventory Worker     │
                 │  (inventory     │      │  (consumes order.*,   │
                 │  cache, rate    │      │   reserves stock,     │
                 │  limit buckets) │      │   idempotent, retries,│
                 └────────────────┘      │   DLQ on failure)      │
                                          └────────┬─────────────┘
                                                   │
                                          ┌────────▼─────────────┐
                                          │  Payment Worker       │
                                          │  (mock provider +     │
                                          │   webhook handler,    │
                                          │   idempotency keys)   │
                                          └───────────────────────┘
```

## Data model (Phase 1)

```
users(id, email, password_hash, role)
products(id, name, price_cents, stock_qty, version)   -- version = optimistic lock column, added Phase 2
orders(id, user_id, status, total_cents, created_at, updated_at)
order_items(id, order_id, product_id, qty, unit_price_cents)
```

Added in later phases:
- `idempotency_keys` — dedupe retried requests/webhooks (Phase 2)
- `outbox` — transactional outbox for reliable event publishing (Phase 3)

## Design decisions log

Record the *why* behind non-obvious choices here as you make them. This doubles as interview
prep material — being able to explain a tradeoff you actually weighed is far stronger than
reciting a pattern name.

| Decision | Options considered | Why |
|---|---|---|
| Optimistic locking (`version` column + conditional `UPDATE ... WHERE version = :expected`) for stock decrements | Optimistic locking vs. pessimistic locking (`SELECT ... FOR UPDATE`) | Contention on a single product row is expected to be low-to-moderate and each order's critical section is short, so paying the cost of an explicit row lock held for the transaction's duration wasn't worth it. Optimistic locking lets the common case (no conflict) run at full speed with zero blocking, and only pays a retry cost in the rare case two requests actually collide. The conflict itself is detected via Postgres's own row-lock-on-write + `WHERE` re-evaluation under `READ COMMITTED` — no explicit locking call needed, just a version check baked into the `UPDATE`'s `WHERE` clause. |
| Bounded retry (3 attempts) + re-check stock on conflict, rather than unbounded retry or immediate failure | Immediate `409` on first conflict vs. unbounded retry loop vs. bounded retry | A single conflict doesn't necessarily mean "no stock left" — it might just mean another request updated the row a moment earlier. Retrying a small, fixed number of times absorbs that kind of transient collision without making the client handle a `409` for something that would have succeeded on a second attempt. An unbounded retry risked spinning indefinitely under sustained contention; a fixed cap bounds the worst case and falls back to `409` once retries are exhausted. |
| Idempotency keys scoped per-user (`UniqueConstraint(user_id, key)`) rather than globally unique | Global uniqueness on `key` alone vs. composite `(user_id, key)` | The key is an arbitrary client-chosen string, not something the server issues — two unrelated users could independently pick the same key (e.g. `"order-1"`). Scoping uniqueness to the pair gives every user their own independent key namespace, matching how idempotency keys are scoped in practice by real payment/commerce APIs (keyed per account/credential, not globally). |
| Idempotency keys only persisted on a successful (`200`) order, not on `400`/`404`/`409` failures | Persist every outcome vs. persist only successes | The entire reason idempotency keys exist is to handle *ambiguous* outcomes — the client sent a request and doesn't know if it succeeded. A `400`/`404` is not ambiguous: the client got a clear, synchronous, correct answer the first time, with nothing to "replay." Limiting storage to the success path keeps the mechanism focused on the problem it exists to solve, rather than turning every validation error into permanent state. This mirrors Stripe's own documented idempotency behavior, which explicitly does not save results for requests that failed for input-validation reasons. |
| Idempotency conflict detection via a hash of the request body, not the raw request body | Store/compare raw body text vs. a SHA-256 hash of the parsed body | Hashing the *parsed, validated* Pydantic model (not raw bytes) means two requests with identical meaning but incidental differences (key ordering, whitespace) are correctly treated as the same request. A fixed-length hash is also cheap to store and compare regardless of how large the actual request body is. |
| Idempotency key insert and order insert combined into a single commit (flush + refresh before the single `db.commit()`, instead of committing the order and then committing the idempotency record separately) | Two sequential commits (order, then idempotency record) vs. one commit covering both | The original two-commit version left a real correctness gap: a crash between the two commits would leave an order persisted with no matching idempotency record, so a client retry with the same key would be treated as brand new and create a duplicate order — the exact problem idempotency keys exist to prevent. `db.refresh()` only requires a prior *flush*, not a *commit*, to re-read generated IDs/timestamps/relationships — so the order can be fully materialized and serialized for the idempotency record's `response_body` *before* the single commit that makes everything durable together. |
| **Phase 3, Task 1 — async order finalization**: `POST /orders` stays synchronous for stock reservation only; a simulated payment/fulfillment step is finalized asynchronously by a worker that transitions `Order.status` from `pending` to `completed` or `failed` | Do the entire order lifecycle synchronously (status quo) vs. split reservation (sync) from finalization (async) | Stock reservation is fast, local, and deterministic — there's no reliability problem to solve by making it async. A payment/fulfillment step is the part that, in a real system, would be slow and could fail for reasons outside this service's control (a third-party call) — that's the specific kind of unreliability the outbox/broker/worker machinery exists to isolate from the request path. Moving *only* that step off the request path, rather than the whole order flow, keeps the already-correct Phase 2 behavior untouched and scopes Phase 3 to the problem it's actually meant to demonstrate. |
| Success/failure of the simulated finalization step decided deterministically (a hash of the order id against a fixed threshold), not by true randomness | True randomness (e.g. `random.random() < 0.2`) vs. a deterministic hash-based outcome | True randomness makes the failure path untestable in any repeatable way — a test asserting "this order ends up `failed`" can't rely on a coin flip. Hashing the order id gives the same *realistic variety* across many orders (a believable mix of outcomes) while making any specific order's outcome reproducible, so both the success and failure paths can be asserted deterministically in tests. |
| Business failure (simulated payment declined) and technical failure (worker crash, timeout, broker redelivery) treated as two separate concerns, not conflated into one "something went wrong" path | One unified failure path vs. two independent failure axes | A business decline is a legitimate, expected outcome — the order should move to `failed` and release its stock, with nothing to retry; retrying a genuine decline wouldn't change the outcome. A technical failure is infrastructure noise with no business meaning yet — it's what bounded retries and the DLQ (Task 6) exist to absorb. Conflating the two would mean either retrying declines pointlessly or silently swallowing real infrastructure failures as if they were business outcomes. |
| `order.created` outbox event payload carries only `order_id`, not a snapshot of the order/items | Minimal identifier-only payload vs. a full order snapshot embedded in the event | The order row is the single source of truth; a worker that trusts a snapshot embedded in the event risks acting on data that's already stale by the time the event is consumed (the gap between "order committed" and "event consumed" is unbounded). Carrying just the id and having the worker re-read current state from Postgres means the worker always acts on truth, at the cost of one extra read it was always going to need to validate against anyway. |
| Stock released immediately, in the same transaction that marks an order `failed`, using the same conditional `UPDATE ... WHERE version = :expected` pattern as the Phase 2 reservation | Immediate, same-transaction release vs. delaying/batching the release | Delaying the release creates a window where stock sits reserved against an order that's already definitively failed — understating real availability for no corresponding benefit. Releasing it atomically with the `failed` transition, via the same optimistic-locking pattern already proven correct in Phase 2, keeps the compensating action as consistent and race-safe as the original reservation. |

## Phases
1. **Core API** — CRUD, Postgres, JWT auth, RBAC, tests, Docker
2. **Concurrency correctness** — optimistic locking, idempotency keys
3. **Event-driven flow** — outbox pattern, RabbitMQ, async workers, DLQ
4. **Performance** — Redis caching, rate limiting, load testing
5. **Platform** — Kubernetes, CI/CD, Prometheus/Grafana
