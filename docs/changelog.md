# Shipped Features and Bugs Solved

Derived from `git log` (2026-09-26 to 2026-11-29). Hashes are abbreviated.

## Timeline of shipped features

| Date | Milestone | Key commits |
| --- | --- | --- |
| 09-26 | **Bootstrap**: FastAPI, pgvector retrieval, Gemini, Docker Compose, CI, Chinook fixture, evaluation pipeline | `af43584`, `d7c3e8b` |
| 09-28 | **Pipeline refactor** into retry-state stages, result-set evaluation, SQL guard, offline Docker builds | `54c1105`, `7b5a7f7`, `23349c7`, `e2650ba`, `b6bdae8`, `c116c1e` |
| 09-29 | More eval questions, configurable self-correction, FK expansion, benchmark matrix runner | `3d5807a`, `6fdd915`, `a50da57`, `2f4a872`, `d3bc8ed` |
| 10-11 | **React frontend**, frontend CI checks, Cloud Run prep, Neon production branch | `4454f40`, `4ecc0b8`, `f397f44`, `62eb9e2` |
| 10-20 | Frontend API status sync, `.gcloudignore` | `10cc984` |
| 10-25 | **Stage instrumentation**, multi-dataset fixtures, dataset catalog, **Redis reliability controls** | `1c9def2`, `c88289a`, `a5027bb`, `efaeda7`, `2928106`, `29ff10b` |
| 11-01 | BIRD loader, embedding warm-up, full-schema baseline, **Neon Auth tenant foundation** | `09a2425`, `f361027`, `2bcea0a`, `22f91ef`, `ff4fa42` |
| 11-03 | Frontend audit blockers resolved | `4555052` |
| 11-06 | **Authenticated default dataset provisioning** | `231e1cb` |
| 11-07 | **Cloud Build CI/CD with live-eval deploy gate**, read-only auth and issuer fixes | `7a13432`, `ffe92c9`, `1d34e0a`, `fb62b1d`, `6f4b804`, `b2a71bf`, `73d9a4e` |
| 11-08 | **v0.2.0**: Google auth completion (profile capture, `GET /api/me`, sign-out and session-expiry UX) | `acf122d` |
| 11-08 | **v0.2.2**: committed CodeQL workflow pinned to `v4.39.1` | `88dacf0` |
| 11-08 | **v0.2.3**: fix production `500` (`IndeterminateDatatype`) on user profile backfill | `faf0bfc` |
| 11-10 | **Reliability**: unwrap provider retries, request-scoped logging, sanitized error responses | `e9bb1c0` |
| 11-10 | **v0.3.0**: sanitized `execution_trace` API and React trace drawer | `54227fc` |
| 11-10 | **v0.3.1**: full-AST SQL guard hardening, `SELECT`-only tenant grants, richer trace details | `5ba478c` |
| 11-10 | **v0.3.2**: repo-local `schemadrill-workflow` agent skill | `6ce8d8e` |
| 11-12 | **v0.4.0**: per-request `top_k`, `fk_expansion` and `max_retries` tuning (API and UI) | `7f25038` |
| 11-12 | **v0.4.1**: Upstash Redis secret wiring for Cloud Run | `d42dffe` |
| 11-12 | **v0.5.0**: Gemini BYOK (browser-held keys), free/BYOK rate-limit tiers, fallback model | `befafd3` |
| 11-13 | **v0.6.0**: connect, ingest and query your own Neon DB; SSRF pinning; unexecuted change scripts | `677c21e` |
| 11-13 | **v0.6.1**: Connections UI for session-held database credentials | `b701bd2` |
| 11-13 | **v0.6.2**: fix Cloud Run `503` by preferring IPv4 for `hostaddr` pinning | `ff0bace` |
| 11-13 | **v0.6.3**: fix `verify-full` TLS under `psycopg-binary` by passing the system CA bundle | `ce0a28a` |
| 11-14 | **v0.6.4**: MIT license | `4f8ac1c` |
| 11-14 | **v0.6.5**: benchmark tables in README; BYOK key moved to memory only (CWE-312) | `fb28a0e` |
| 11-14 | **v0.6.6**: fix Cloud Run `500` on `/api/connections` via `control_plane_database_url` | `3f168f6` |
| 11-14 | **v0.6.7**: create production tenant tables and split the ingest database secret | `d34eac4` |
| 11-14 | **v0.6.8**: failure-postmortem rule and debugging runbook in the agent skill | `ce24d10` |
| 11-15 | **v0.7.0**: client-side PDF export and CSV formula-injection guard | `afe59cb` |
| 11-15 | **v0.7.1**: dark-mode form controls and responsive layout | `6fa91fb` |
| 11-15 | **v0.7.2**: logo mark, README banner and favicons | `37b2974` |
| 11-15 | **v0.7.3**: query relevance and clarity gate with guidance card | `3e5cd1a` |
| 11-28 | **v0.8.0**: SQL guard and user-table access hardening, foreign keys for read-only roles, retry feedback, default `top_k` 6, e-commerce benchmark version 2, code and docs cleanup | `794bb25`, `6d2ef95`, `6db98db`, `244f653`, `03a9e48`, `743d361`, `b7dbf24` |
| 11-29 | **v0.8.1**: documentation only. New ingestion, API and configuration references; rewritten module reference and solution design; corrected setup, expiry and test instructions; known problems recorded | this commit |

## Feature inventory

- **Query API** (`POST /query`), datasets API (`/api/datasets`), user profile API (`GET /api/me`), metrics, public `/health`.
- **Retrieval**: pgvector HNSW over per-table DDL, exact per-connection search for user databases, optional FK expansion, full-schema baseline.
- **Generation**: Gemini via Instructor, structured `SqlResponse`, stateless bounded self-correction.
- **Safety**: Full-AST SQL guard (57 test cases, rejecting nested mutations/CTEs, `SELECT ... INTO`, `FOR UPDATE`, and `set_config`), `EXPLAIN` gate, read-only transaction and `SELECT`-only serving role, row cap.
- **Reliability**: Redis or in-memory rate limits, concurrency admission, provider backoff and timeouts.
- **Auth and tenancy**: Neon Auth (Google provider) JWT verification, user profile capture/backfill (`email`, `display_name`), per-user dataset registry, idempotent provisioning.
- **Frontend**: React/Vite SPA, dataset dropdown, example questions, API status, signed-in user identity chip, cross-tab sign-out, 401 token refresh, session-expiry prompt with OAuth draft preservation.
- **User databases**: connect, inspect, ingest, query, re-ingest and delete; SSRF, TLS and read-only role checks; change scripts that are never executed.
- **BYOK**: Gemini keys per request, model choice, one fallback model, free and BYOK limits.
- **Export**: client-side CSV and PDF.
- **Evaluation**: result-set accuracy, execution success, AST similarity, retries, tokens, stage latency (mean/median/p95), ablation matrix, repeated runs, BIRD loader, Chinook cases.
- **CI/CD**: GitHub Actions (lint, tests, frontend, Docker smoke) and Cloud Build (pytest and live Gemini 100% gate before deploy).

## Bugs solved

| Area | Problem | Fix | Commit |
| --- | --- | --- | --- |
| Retry loop | Messages accumulated across attempts, so token use grew | Stateless `RetryState` rebuilds each prompt | `54c1105` |
| Retry loop | Pydantic forward-reference and mis-nested patches caused `UnboundLocalError` | Reordered models, recreated module cleanly | `7b5a7f7` |
| Evaluation | "Executed OK" was reported as accuracy | Separate result-set match, execution success, AST diagnostic | `23349c7` |
| Evaluation | Comparator dropped duplicates (`set(rows)`), mishandled ints vs decimals | Multiset comparison and numeric normalization | `23349c7`, `a23e914` |
| Evaluation | Unaliased aggregates produced false mismatches | Compare column count, order, and values (Spider/BIRD style) | `b2a71bf` |
| Evaluation | Smoke tests exited 0 on failed queries | Fail fast when accuracy or success < 1.0 | `7a13432`, `1d34e0a` |
| Docker | Large torch wheel downloads broke the build | Offline `wheels/` cache and `--no-index` install (cache removed later) | `e2650ba` |
| Cloud Build | 331 MB wheel upload | `.gcloudignore` for `*.whl`, PyPI fallback in Dockerfile | `ffe92c9` |
| Cloud Build | Custom service account needed a logs bucket | `CLOUD_LOGGING_ONLY` | `6f4b804` |
| Cloud Build | Eval step needed `DATABASE_URL` and `GEMINI_API_KEY` | Inject from Secret Manager via `availableSecrets` | `73d9a4e`, `0b57863` |
| Ingestion | Remote schema ingestion connection dropped | Keep-alive fix | `7ba112b`, `c227fe0` |
| Frontend | API status out of sync | State sync fix | `10cc984` |
| Frontend | Hardcoded auth URL in image | Export `VITE_NEON_AUTH_URL` only when set | `1d34e0a`, `22f91ef` |
| CI | Frontend `npm audit` blockers | Dependency overrides | `4555052` |
| CI | Secrets printed by compose config | Avoid printing | `07e423d` |
| CI | CodeQL Default Setup hit `504` downloading a new bundle | Commit a workflow pinned to `v4.39.1` | `88dacf0` |
| Database | Read-only role lost its login/password, so 5 min `PoolTimeout` | Restore `LOGIN PASSWORD`/`ALTER ROLE` in `init.sql` | `7a13432` |
| Database | Synthetic datasets unreadable by serving role | `GRANT USAGE/SELECT` in dataset init | `7a13432` |
| Tenancy | 500 `InsufficientPrivilege` on `/api/datasets` and `/query` | Use `INGEST_DATABASE_URL` for provisioning when serving as read-only | `7a13432` |
| Tenancy | `500 IndeterminateDatatype` for existing users | Cast nullable parameters with `%s::text` | `faf0bfc` |
| Auth | JWT issuer mismatch when `/neondb/auth` suffix was configured | Accept configured issuer and normalized origin | `fb62b1d` |
| Tenancy | Dataset id was globally unique | Composite PK `(dataset_id, user_id)` | `2bcea0a`, `231e1cb` |
| Security | CodeQL CWE-312: LLM `apiKey` saved to `sessionStorage` | Keep the key in JS memory only | `fb28a0e` |
| Connections | `500` connecting to `127.0.0.1:5432` on Cloud Run | Resolve through `control_plane_database_url` | `3f168f6` |
| Connections | `500 UndefinedTable` for `tenant_connections` | Apply the schema and add an admin ingest secret | `d34eac4` |
| Frontend | Unstyled light controls on the dark theme | Set `color-scheme: dark` and style form controls | `6fa91fb` |
| Retry loop | Retry feedback templates were built and discarded | Put the template text in the retry prompt | `6d2ef95` |
| Security | CTE names and SQL-in-a-string functions could get past the table policy | Resolve CTEs by scope and block those functions | `6db98db` |
| Security | The role running model SQL could read `users` and `user_datasets` | Revoke access; read them over the control-plane connection | `244f653` |
| Retrieval | Foreign keys were invisible to `SELECT`-only roles; multi-column keys were mispaired | Read `pg_catalog.pg_constraint` | `b7dbf24` |
| Evaluation | A gold query counted one payment once per order item | Total items and payments separately; clarify questions | `03a9e48` |
| Connections | The dialog's role removal SQL failed at `DROP ROLE` | Revoke default privileges first | `a1ddc47` |
| Docs | Wikis and the key dialog misdescribed how credentials are kept | Describe the actual storage | `8335368`, `fa79a09` |
