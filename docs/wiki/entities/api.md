# API

> FastAPI demo serving synthetic retention recommendations, a campaign review queue, a loyalty club, automation journeys, and store integrations; no messages are sent.

## Routes
- `GET /` — health JSON, or a 307 redirect to `/dashboard` when the request accepts `text/html` (browsers). Docker health checks send no `Accept` header and still receive JSON.
- `GET /demo` — fixed synthetic snapshot metadata.
- `GET /analytics` — dashboard aggregates: matching customers, actionable count, high urgency, action/channel/city distributions.
- `GET /next-best-action` — all decisions with optional `as_of`, `action_type`, `urgency`, `channel`, and `city` filters.
- `GET /next-best-action/{customer_id}` — one decision; missing customer returns 404.
- Campaign queue in `mvp/api/campaigns.py`: `POST /campaigns/preview`, `POST /campaigns`, `GET /campaigns`, `GET /campaigns/summary`, `GET|PATCH /campaigns/{id}`, and `POST /campaigns/{id}/{approve|reject|cancel}`.
- Customer workspace in `mvp/api/customers.py`: `GET /customers` search/tag directory, `GET /customers/{id}` 360 profile, `PUT /customers/{id}/tags`, `POST /customers/{id}/referrals`, `PUT /customers/{id}/feedback`, and `GET /customers/feedback/summary`. Referral rewards are deliberately not issued until an external order confirmation exists.
- Loyalty in `mvp/api/loyalty.py`: `GET /loyalty/segments`, `GET /loyalty/customers/{id}`, `GET|POST /loyalty/points`, `GET|POST /loyalty/customers/{id}/credit`, `POST /loyalty/coupons`, `GET /loyalty/coupons[?customer_id=]`, `GET /loyalty/coupons/{code}`, and `POST /loyalty/coupons/{code}/{validate|revoke}`.
- Automation in `mvp/api/automation.py`: `GET|POST /automation`, `GET /automation/{id}`, `POST /automation/{id}/schedule`, and `POST /automation/{id}/{pause|resume}`.
- Integrations in `mvp/api/integrations.py`: `GET|POST /integrations/tokens`, `DELETE /integrations/tokens/{id}`, `GET /integrations/protected/recommendations` (Bearer token), `GET|POST /integrations/webhooks`, `GET|POST /integrations/webhooks/{id}/deliveries`, and `GET|POST /integrations/branches`.
- Persistence in `mvp/store.py`: SQLite document store keyed by `(tenant, module)`, JSON codec for dataclasses/enums/dates/pydantic models. `mvp/tenancy.py` resolves `X-Tenant-Id` (default `demo`, 400 on invalid) into a context variable.
- Delivery in `mvp/api/delivery.py`: `POST|GET /delivery/sends`, `POST /delivery/sends/{id}/status`, `GET /delivery/caps/{id}`, `POST /delivery/unsubscribe|resubscribe`, `GET /delivery/summary`, `POST /campaigns/{id}/send`.
- Lifetime value and measurement in `mvp/api/growth.py`: `GET /clv[/{id}]`, `GET /cohorts`, `GET /forecast[/{id}]`, `GET /attribution`.
- Growth in `mvp/api/segments.py`: `POST /segments/preview`, `GET|POST /segments`, `GET|DELETE /segments/{id}`, `GET /predictions[/summary|/{id}]`, `GET /portal/{id}`.
- Measurement in `mvp/api/experiments.py`: `GET|POST /experiments`, `GET /experiments/{id}`, `POST /experiments/{id}/assign|outcomes`, `GET /forecast[/{id}]`.
- `GET /dashboard` — serves `landing/index.html`; hidden from the OpenAPI schema. When loading fails, the page keeps its mock data.
- `/openapi.json`, `/docs`, `/redoc` — generated contracts and documentation.

## Contracts / Edge cases
- Both list routes accept optional `as_of=YYYY-MM-DD`; invalid dates return 422, omitted dates use today.
- List filters are exact matches; an unknown value returns an empty list/zeroed analytics counts rather than broadening the result.
- Analytics counts are calculated from the same filtered recommendation set, so `matching_customers` equals the sum of `action_counts`.
- The date changes signal evaluation, not customer aggregate history; this is not historical backtesting.
- Response models use the `NextBestAction` dataclass, including its OpenAPI schema.
- CSV data is read per request, without caching or a database. No authentication: use synthetic data only.
- The dashboard fetches `/next-best-action` on the same origin and keeps its mock data if the request fails or returns an empty list; no `as_of` is sent, so it shows today's evaluation date.
- CORS is opt-in through the comma-separated `VAFA_CORS_ORIGINS` environment variable; without it, cross-origin browsers are blocked by default.
- Campaign state is tenant-scoped and persisted in SQLite; there is no authentication, so the tenant header is not a security boundary. Suppressed customers are rejected with 422; duplicate pending campaigns return 409; only pending campaigns can be edited, approved, rejected, or cancelled.
- `original_message_fa` preserves the engine's template after an edit; rejecting requires a non-empty reason.
- Customer directory normalizes Persian ي/ی and ك/ک for search and tags; 360 responses are synthetic and include only events up to `as_of`.
- Referral records are one-to-one for the referred customer, cap a referrer at five active referrals, reject self/cycles/duplicates, and return `reward_issued: false`; no financial reward is created.
- Feedback scores are integer 0–10; summary reports NPS as promoters (9–10) minus detractors (0–6) over responses, or null with no responses.
- RFM scores R (≤30/≤90/≤365 days), F (orders), and M (avg order value) from 1 to 5; segments are champion, loyal, new, at_risk, dormant. The 2026-07-24 split is 3 champion, 2 loyal, 8 new, 4 at_risk.
- Points: 1 per 10,000 toman spent plus a club bonus for champion (500) and loyal (250); 1 point converts to 1,000 toman of credit with a 90-day default expiry, debiting points in the same lock.
- Coupons are per customer, capped at 500,000 toman with 1–90 day expiry; validation rejects revoked or expired codes with 422 after computing the discounted order value.
- Automation triggers derive from the same `decide()` output (cart actions, care, churn ratio > 1). Steps run after a 0–30 day delay; conditions are `always|consent|high_urgency`; quiet hours 21:00–09:00 push a send to 09:00; at most 2 sends are planned per run and later steps are recorded as `capped`. Paused journeys return 409.
- Integration tokens are scoped to `customers:read|recommendations:read|campaigns:read|webhooks:write`; a missing token is 401 and a missing scope is 403. Webhooks require https URLs and known events, sign bodies with HMAC-SHA256, and expose the retry schedule; simulated failures send nothing and three consecutive failures mark the webhook `failing`.
- All mutable state is tenant-scoped and persisted; `reset(tenant)` clears one tenant. Restarting the process keeps data, and two tenants can reuse the same customer IDs and record numbers.
- `POST /delivery/sends` requires an `Idempotency-Key` header; replaying a key returns the same send. Consent, channel validity and a rolling 30-day cap of 4 are enforced before a send is recorded. The engine reads message counts and opt-outs from this ledger, so recorded sends can raise fatigue but never lower the CSV baseline.
- Only `approved` campaigns can be sent (409 otherwise). Delivery status moves `queued` to a terminal state once; later changes return 409.
- CLV is AOV × purchases-per-year × 2-year horizon × (1 − churn probability), labelled `is_estimate`. Cohorts report the share of each first-purchase month still inside its usual cycle, not a historical retention curve.
- Attribution is computed only for experiments with a holdout variant; experiments without one are omitted rather than estimated. Incremental revenue = (variant rate − holdout rate) × exposures × revenue per conversion.
- Experiments support a single holdout (needs ≥3 variants, control first) and an optional power plan. Results stay non-conclusive until each variant reaches the planned sample.
- Dynamic segments accept only the whitelisted fields and operators; unknown fields, bad operators, non-numeric comparisons, and empty rule lists return 422. Saved segment names are unique (409) and capped at 50.
- Churn probability is a rule-based logistic over the churn ratio plus complaint and fatigue signals, clipped to 0.02–0.97; bands are low/medium/high/critical. It is labelled an estimate, not a trained model.
- Experiments assign by CRC32 of experiment id and customer id, so assignment is stable across requests; outcomes require a prior assignment (409). Variant results include lift vs. the first variant controls and a two-proportion p-value; significance needs p < 0.05 with at least 5 exposures per side.
- Forecast revenue uses a documented per-action acceptance-rate and incentive-cost table; responses carry `is_estimate: true` and the assumptions inline so no figure can be mistaken for measured revenue.
- Tests use in-process HTTP through TestClient; no browser or persistent server is needed.

## Container runtime
- `Dockerfile:1` packages Python 3.12, API/engine code, synthetic CSV fixtures, and `landing/index.html`; runs UID/GID 10001 with one worker and a `GET /` health check.
- `compose.yaml:1` binds loopback port 8000, uses host networking only for the image build, drops capabilities, uses a read-only root filesystem and temporary `/tmp`; all application state remains process-local and is lost on restart.
- `.dockerignore:1` allowlists runtime inputs only. Image build/run requires a Docker host; no connected build server was available during packaging.

## Dependencies
- [[entities/next-best-action-engine]] — decisions and batch execution.
- [[entities/data-model]] — synthetic CSV snapshots.
- Runtime: FastAPI and Uvicorn; test requirements additionally include HTTPX.

## Code sources
- `mvp/api/main.py:1` — app, routers, filters, and analytics.
- `mvp/api/campaigns.py:1` — campaign preview, review, and summary routes.
- `mvp/api/customers.py:1` — customer directory, 360 view, tags, referrals, feedback.
- `mvp/api/segments.py:1` — dynamic segments, churn/reorder predictions, customer portal.
- `mvp/api/experiments.py:1` — A/B experiments, power planning, forecast assumptions.
- `mvp/api/delivery.py:1` — send ledger, caps, unsubscribes.
- `mvp/api/growth.py:1` — CLV, cohorts, attribution, forecast routes.
- `mvp/store.py:1` — SQLite document store and codec.
- `mvp/tenancy.py:1` — tenant header middleware.
- `mvp/api/loyalty.py:1` — RFM segments, points, wallet credit, coupons.
- `mvp/api/automation.py:1` — journeys, quiet hours, weekly cap.
- `mvp/api/integrations.py:1` — tokens, signed webhooks, branches.
- `mvp/test_mvp.py:111` — endpoint and campaign regression tests; loyalty, automation, and integration suites follow.
