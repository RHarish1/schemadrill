# SchemaDrill

<p align="center">
  <img src="docs/assets/schemadrill-banner.jpg" alt="SchemaDrill — Natural Language to Safe Read-Only SQL" width="720" />
</p>

SchemaDrill is a PostgreSQL text-to-SQL service. It retrieves the relevant database
schema, asks Gemini to generate a read-only query, validates that query with a
deterministic SQL guard and PostgreSQL `EXPLAIN`, then executes it with bounded retries.
The repository also contains a reproducible evaluation harness and a small React client.

## Benchmark & Ablation Results

Chinook scored 82.6% (19/23) result-set accuracy with 100.0% SQL execution success on the 23-question suite. The deploy gate is a separate, smaller check of 5 questions.

The numbers below are historical snapshots, labelled with the commit that added them to this README. Prompts changed afterwards (`3e5cd1a`, `6d2ef95`), so they do not describe the current code.

### 1. Pipeline results as of `3f168f6` (`gemini-3.1-flash-lite`)

| Benchmark Suite | Questions | Result-Set Accuracy | SQL Execution Success | Mean Latency | Median (p50) | p95 Latency | Avg Prompt Tokens |
|:---|---:|:---:|:---:|:---:|:---:|:---:|:---:|
| Chinook Extended Suite (`evaluation/chinook/questions.json`, `no_retry_no_fk`) | 23 | 82.6% (19/23)\* | 100.0% (23/23) | 5.98s | 4.27s | 16.70s | ~240 |
| Chinook Extended Suite (`evaluation/chinook/questions.json`, `retry_no_fk`) | 23 | 82.6% (19/23)\* | 100.0% (23/23) | 7.70s | 5.32s | 19.97s | ~240 |
| Chinook Deploy Gate (`evaluation/chinook/cases.json`) | 5 | 100.0% (5/5) | 100.0% (5/5) | 6.79s (2.6s warm) | 3.02s | 15.73s | 238 |
| E-commerce Multi-Table (6 tables, `top_k=3`, No FK expansion) | 6 | 83.3% (5/6) | 83.3% (5/6) | 8.21s | 5.92s | 26.22s | ~290 |
| E-commerce Multi-Table (6 tables, `top_k=3`, + 1-Hop FK Expansion) | 6 | 100.0% (6/6) | 100.0% (6/6) | 8.65s | 6.10s | 26.50s | ~380 |

\*All 23 Chinook queries executed with 0 SQL errors. The 4 result-set differences were column-selection mismatches, mostly omitted ID columns (e.g., for "List the albums whose titles begin with the letter B" the model returned `SELECT title` while `gold_sql` selects `album_id, title`).

### 2. Historical 2×2 ablation matrix as of `fb28a0e` (23 Chinook questions, before prompt hardening)

Foreign-key retrieval expansion × stateless retries.

| Configuration | Result-Set Accuracy | SQL Execution Success | Mean Latency | Median (p50) | p95 Latency | Avg Prompt Tokens | Accuracy Delta |
|:---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| Vanilla LLM (No retry, No FK expansion) | 30.4% (7/23) | 47.8% | 5.87s | 4.06s | 13.79s | ~1,050 | Baseline |
| + FK-Retrieval alone (No retry, FK expansion) | 21.7% (5/23) | 52.2% | 20.12s | 5.80s | 15.56s | ~2,800 | -8.7 pp |
| + EXPLAIN Retry alone (Self-correction, No FK) | 60.9% (14/23) | 69.6% | 12.76s | 10.12s | 28.84s | ~1,350 | +30.5 pp |
| Full Pipeline (FK-Retrieval + EXPLAIN Retry) | 47.8% (11/23) | 78.3% | 18.47s | 8.04s | 45.23s | ~3,100 | +17.4 pp |

### Key findings (from the snapshots above)

1. In the historical matrix, adding `EXPLAIN` retry raised accuracy from 30.4% to 60.9% (+30.5 pp). The 5-question Chinook deploy gate later scored 100.0%.
2. On 6-table E-commerce with `top_k=3`, FK expansion was recorded raising accuracy from 83.3% to 100.0% (+16.7 pp) by adding the missed `products` table. On 3-table Chinook the historical matrix recorded -8.7 pp, and FK expansion is off by default (ADR #3 & ADR #20).
3. Prompts were about 238–380 tokens in the `3f168f6` runs. Requests are bounded by a 90-second query deadline.

## What is implemented

- FastAPI query API with structured results and OpenAPI documentation
- PostgreSQL/pgvector schema retrieval with optional foreign-key expansion
- Gemini SQL generation with bounded, stateless self-correction
- SQL allowlisting, table-scope checks, blocked-function checks, and result-row limits
- Read-only PostgreSQL execution and structured telemetry
- Redis request rate limiting, concurrency admission, and provider retry controls
- Neon Auth (Google) JWT verification and per-user dataset provisioning
- User Neon database connections: read-only role check at connect and ingest time, SSRF checks with DNS pinning, and change scripts that are returned but never executed
- Gemini bring-your-own-key (BYOK): the key is sent per request and never stored on the server
- Cloud Build CI/CD that gates deploys on pytest and a live 100% Chinook evaluation
- React/Vite frontend served by the same container
- Chinook regression fixtures and BIRD Mini-Dev evaluation support
- Evaluation metrics for result-set accuracy, execution success, AST similarity,
  retries, token usage, stage timing, and mean/median/p95 latency

The checked-in Chinook fixture is deterministic and intended for smoke tests. BIRD
Mini-Dev is external and must be downloaded separately. See
[evaluation/bird/README.md](evaluation/bird/README.md).

## Architecture

```mermaid
flowchart LR
    Client --> API[FastAPI]
    API --> Retrieval[Schema retrieval]
    Retrieval --> Prompt[Gemini prompt]
    Prompt --> Guard[SQL guard]
    Guard --> Explain[PostgreSQL EXPLAIN]
    Explain --> Execute[Bounded read-only execution]
    Execute --> API
    Questions[Gold questions] --> Evaluation[Evaluation runner]
    Evaluation --> Metrics[Result accuracy and latency metrics]
```

The full system diagram, request sequence, data model, CI/CD flow, and decision log are in
[docs/architecture.md](docs/architecture.md).

## Documentation

| Doc | Contents |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | Diagrams, architectural decisions (ADR log), known gaps, target architecture |
| [docs/ingestion.md](docs/ingestion.md) | When table embeddings are created, where they are stored, limits, failures and known problems |
| [docs/api-reference.md](docs/api-reference.md) | Endpoints, headers, fields, error codes and limits |
| [docs/configuration.md](docs/configuration.md) | Every environment variable, database roles, and running tests safely |
| [docs/changelog.md](docs/changelog.md) | Shipped features timeline and bugs solved, from git history |
| [docs/roadmap.md](docs/roadmap.md) | Shipped features and planned work, including multi-provider BYOK and CSV / Excel upload |
| [docs/solution-design.md](docs/solution-design.md) | What was designed, built and still planned: credentials, isolation, SSRF, LLM providers, ingestion, uploads |
| [docs/wiki/connect-neon.md](docs/wiki/connect-neon.md) | How to copy your Neon connection string, create a read-only role, and how long it is kept |
| [docs/wiki/byok-keys.md](docs/wiki/byok-keys.md) | How to use your own Gemini key, where it goes, and what the limits are |
| [docs/why-no-neon-oauth.md](docs/why-no-neon-oauth.md) | Why this free project does not use Neon OAuth |
| [docs/modules.md](docs/modules.md) | Every module, the pipeline stages and the SQL guard |
| [docs/implementation-notes.md](docs/implementation-notes.md) | Technical history of retry, pipeline, and evaluation work |

## Roadmap summary

Shipped: Google sign-in (via Neon Auth), connecting your own Neon database by connection
string, and Gemini BYOK. Next: multi-provider BYOK and CSV / Excel upload.
See [docs/roadmap.md](docs/roadmap.md).

## Local development

Requirements: Docker with Compose, Python 3.12, Node.js 20 for frontend development,
a Gemini API key for live generation, and a Neon Auth project for sign-in. Every endpoint
except `/health`, `/docs`, `/redoc` and `/openapi.json` needs a signed-in user, so without Neon
Auth you can run the evaluation commands but not the query API or UI.

```sh
cp .env.example .env
# Set GEMINI_API_KEY, NEON_AUTH_JWKS_URL, NEON_AUTH_ISSUER and VITE_NEON_AUTH_URL in .env.
docker compose up -d --build
docker compose ps
curl --fail http://localhost:8000/health
```

The database seed creates the Chinook tables. The other demo tables (`ecommerce`,
`organization`, `complex_synthetic`) are created when the first user signs in. None of them has
embeddings until you ingest it, and queries on a schema without embeddings fail. After signing in
once, run:

```sh
for schema in chinook ecommerce organization complex_synthetic; do
  docker compose exec app python -m ingest.schema_ingest "$schema"
done
```

Run it again after changing a demo schema. See [docs/ingestion.md](docs/ingestion.md).

Use the API with a Neon Auth JWT. Without one it returns `401`. (The browser sends it in the
`Authorization` header, visible in the network tab while signed in.)

```sh
curl -X POST http://localhost:8000/query \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"db":"chinook","question":"List the names of all artists."}'
```

Open <http://localhost:8000/> for the frontend or <http://localhost:8000/docs> for
Swagger. For frontend-only development:

```sh
cd frontend
npm install
npm run dev
```

The Vite proxy forwards only `/query` and `/health`. Calls to `/api/*` (profile, datasets,
connections, key validation) don't reach the backend, so sign-in features don't work on port 5173.
Use port 8000 for those, or add `/api` to the proxy in `frontend/vite.config.js`.

The public health indicator does not require sign-in. The first authenticated request
creates the user record and provisions the default datasets idempotently. Add
`http://localhost:8000` (or `http://localhost:5173` for Vite) to the Neon Auth trusted
origins if Google sign-in is being tested locally. `NEON_AUTH_ISSUER` must be the Neon
Auth host URL; `NEON_AUTH_JWKS_URL` includes the `/neondb/auth/.well-known/jwks.json`
path.

## Evaluation and ablations

The evaluator compares generated and gold SQL by executing both against the same
database. Result-set accuracy is the primary correctness metric: row order is ignored,
duplicate rows and `NULL` values are preserved, numeric representations are normalized,
and column order remains significant. AST similarity is reported separately as a
diagnostic. Timing fields measure the actual run; they are not claims about a fixed
production SLA.

Run the deterministic Chinook evaluator without Gemini:

```sh
docker compose run --rm app \
  python -m evaluation.runner --gold-as-generated --dataset chinook
```

Run a live benchmark:

```sh
docker compose exec app python -m evaluation.live \
  --questions evaluation/chinook/questions.json \
  --dataset chinook \
  --output /tmp/schemadrill-results.jsonl
```

Run the retry and foreign-key retrieval ablation matrix:

```sh
docker compose exec -T app python -m evaluation.live_matrix \
  --questions evaluation/chinook/questions.json \
  --db chinook \
  --output-dir /tmp/schemadrill-ablation
docker compose cp app:/tmp/schemadrill-ablation ./benchmark-results
```

The matrix compares four independently recorded configurations:

1. no retry, no foreign-key expansion
2. retry, no foreign-key expansion
3. no retry, foreign-key expansion
4. retry, foreign-key expansion

Each report includes result-set accuracy, SQL execution success, retries, token usage
when available, stage timings, and mean/median/p95 elapsed time.

To repeat every configuration three times and include the full-schema baseline:

```sh
docker compose run --rm app python -m evaluation.run_benchmark \
  --questions evaluation/chinook/cases.json \
  --dataset chinook \
  --matrix \
  --repetitions 3 \
  --gold-as-generated \
  --output-dir /tmp/schemadrill-ablation
```

`full_schema` reads every stored table DDL directly and does not embed the question.
The other configurations use the pgvector top-k path. The repeated JSONL files and
summary metadata are kept separately so run-to-run variance is visible.

### BIRD Mini-Dev

BIRD is not bundled because its license and database dumps are external. After placing
the standard split at `evaluation/bird/dev.json` and loading the corresponding schemas
into the configured PostgreSQL instance:

```sh
python -m evaluation.runner \
  --bird-root evaluation/bird \
  --split dev \
  --gold-as-generated
```

For live generation and JSONL output:

```sh
python -m evaluation.runner \
  --bird-root evaluation/bird \
  --split dev \
  --output benchmark-results/bird-dev.jsonl
```

The loader accepts the standard BIRD fields `question`, `evidence`, `SQL`, and `db_id`.
The BIRD databases must be available to the configured connection; the loader does not
silently convert or invent database fixtures.

## Google Cloud Run

The Dockerfile builds the frontend and serves it from FastAPI. Cloud Run supplies
`PORT`, while local Compose continues to use port 8000. Use a managed PostgreSQL
service with pgvector, such as Neon, for the runtime database; Cloud Run does not
provide PostgreSQL.

Prepare the remote database by applying [scripts/init.sql](scripts/init.sql),
[scripts/tenant.sql](scripts/tenant.sql),
[scripts/tenant_connections.sql](scripts/tenant_connections.sql),
[scripts/load_demo_dbs.sql](scripts/load_demo_dbs.sql) and
[scripts/load_benchmark_datasets.sql](scripts/load_benchmark_datasets.sql) as an owner role.
`init.sql` sets the `schemadrill_readonly` password to `schemadrill`; change it before exposing the
database. Then ingest each demo schema:

```sh
INGEST_DATABASE_URL="$REMOTE_ADMIN_DATABASE_URL" \
  .venv/bin/python -m ingest.schema_ingest chinook   # repeat for the other schemas
```

Deploy from the repository root:

```sh
gcloud auth login
gcloud config set project YOUR_PROJECT_ID
gcloud config set run/region asia-south1
gcloud run deploy schemadrill \
  --source . \
  --region asia-south1 \
  --allow-unauthenticated \
  --memory 2Gi \
  --cpu 1 \
  --min 0 \
  --max 2 \
  --no-cpu-throttling \
  --timeout 300
```

`--no-cpu-throttling` lets the ingestion worker run after a response has been sent. Cloud Run then
bills for as long as an instance is up, not only while it handles requests.

Configure `DATABASE_URL` (as `schemadrill_readonly`), `INGEST_DATABASE_URL` (the control-plane
role on the same host), `GEMINI_API_KEY`, the `NEON_AUTH_*` settings, `ENVIRONMENT=production`,
and `REDIS_URL` on the service. All settings are in
[docs/configuration.md](docs/configuration.md). Store credentials in Secret Manager rather
than in the image or repository. A shared managed Redis instance is required for
consistent rate limiting across multiple Cloud Run instances; set `REDIS_FAIL_OPEN`
deliberately if availability should take precedence over enforcement during Redis
outages.

Verify the deployment:

```sh
curl --fail https://YOUR_SERVICE_URL/health
curl --fail https://YOUR_SERVICE_URL/
curl --fail https://YOUR_SERVICE_URL/query \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"db":"chinook","question":"List the names of all artists."}'
gcloud run services logs read schemadrill --region asia-south1 --limit 100
```

The embedding model is preloaded during application startup by default, so the first
query does not pay the model-load cost. Set `PRELOAD_EMBEDDING_MODEL=false` only when
you prefer faster container startup over predictable first-query latency. Gemini is a
remote provider and is not locally warmable; the first request can still include
provider/network latency. Configure a billing alert and keep the minimum instance count
at zero for a low-traffic demo.

## Quality checks

The CI workflow runs Ruff, Black, the Python tests, frontend build checks, Docker
validation, pgvector smoke tests, and deterministic Chinook evaluation. BIRD remains an
explicit manual or scheduled evaluation because its data and database setup are not
checked into the repository.

```sh
python -m pytest -q
ruff check .
black --check .
```

One test connects to the `DATABASE_URL` in your `.env`. If that is a real database, override it as
shown in [docs/configuration.md](docs/configuration.md#tests-and-env).

If the repository virtual environment is present, use `.venv/bin/python` or activate it:

```sh
source .venv/bin/activate
python -m pytest -q
```

### Authentication

The API protects every application route except `/health` with Neon Managed Auth JWTs.
Configure `NEON_AUTH_JWKS_URL`, `NEON_AUTH_ISSUER`, and `NEON_AUTH_AUDIENCE` for
the backend (leaving the issuer or audience empty skips that check), and `VITE_NEON_AUTH_URL` for the frontend. Enable Google as a
provider in Neon Auth and add each deployed frontend origin to its trusted
domains. `/health` remains public for Cloud Run health checks.

### Why credentials travel in headers

The API takes database connection strings in `X-DB-Url` and Gemini keys in `X-LLM-Api-Key`, over HTTPS.
URLs are saved by browsers, proxies and Cloud Run's request logs, and a validation error repeats the
request body back. Neither Uvicorn's nor Cloud Run's request logs include these headers. The app doesn't
log rejected connection strings, and it filters credentials out of everything it does log
([how](docs/solution-design.md#keeping-credentials-out-of-the-logs)).

### BYOK (Bring Your Own Key) & Tiers

Signed-in users can run queries on the built-in **Free tier** (using the server's
Gemini key) or supply their own Gemini API key (**BYOK**) for higher limits, model
selection, and optional model fallback.

| Feature | Free tier (no key) | BYOK (`X-LLM-Api-Key`) |
| --- | --- | --- |
| Rate limits | `FREE_TIER_HOURLY_LIMIT=5`/hr, `FREE_TIER_DAILY_LIMIT=15`/day, `FREE_TIER_GLOBAL_DAILY_LIMIT=300`/day | `BYOK_RATE_LIMIT_PER_MINUTE=30`/min |
| Redis outage behavior | Fails closed (`503`) | Follows `REDIS_FAIL_OPEN` |
| No-Redis fallback | In-process fixed-window limiter (never unlimited) | In-process fixed-window limiter |
| Model selection | Fixed (`FREE_TIER_MODEL` or `MODEL_NAME`) | Any `generateContent` model validated for your key |
| Fallback model | Disabled | Optional sticky fallback on provider exhaustion |
| Retry budget | Capped (`FREE_TIER_MAX_RETRIES=2`, `FREE_TIER_PROVIDER_MAX_ATTEMPTS=2`) | Full (`max_retries` up to 3, `PROVIDER_MAX_ATTEMPTS`) |

#### Entering your API key

1. Sign in with Google in the SchemaDrill UI and click the tier badge (e.g. **Free tier**)
   or **Add your key to use your own quota** to open **LLM API Key Settings**.
2. Paste your Gemini API key (for example from Google AI Studio, `AIza...`) into the
   password-masked input and click **Validate** (`POST /api/llm/validate`).
3. Choose your **Primary model** and an optional **Fallback model** from the list
   fetched with your key.
4. For direct API calls, pass `X-LLM-Api-Key: <your-key>` (and optional
   `X-LLM-Provider: gemini`) as HTTP headers on `/api/llm/validate` and `/query` —
   never in the JSON body or URL.

#### Security model

- **Never stored on the server, filtered from logs:** Your key is wrapped in `SecretStr` on
  entry, used only to build a per-request client, with redaction in logs and traces;
  it transits server memory per request only.
- **Browser memory-only secret isolation (CWE-312 mitigation):** The raw API key is held
  strictly in ephemeral JavaScript module closure memory; it is never written to
  `sessionStorage`, `localStorage`, cookies, IndexedDB, or URLs. Non-sensitive model preferences
  are preserved in `sessionStorage`, and memory is wiped on **Clear key**, sign-out, cross-tab
  `SIGNED_OUT`, or a `403 invalid_llm_key` response.

#### BYOK & Tiering environment variables

The main ones; the full list is in [docs/configuration.md](docs/configuration.md).

| Variable | Default | Purpose |
| --- | --- | --- |
| `FREE_TIER_MODEL` | `""` (falls back to `MODEL_NAME`) | Model used for free-tier queries |
| `FREE_TIER_HOURLY_LIMIT` | `5` | Per-user free-tier hourly cap |
| `FREE_TIER_DAILY_LIMIT` | `15` | Per-user free-tier daily cap |
| `FREE_TIER_GLOBAL_DAILY_LIMIT` | `300` | Global daily free-tier cap across all users |
| `FREE_TIER_MAX_RETRIES` | `2` | Max SQL self-correction retries on free tier |
| `FREE_TIER_PROVIDER_MAX_ATTEMPTS` | `2` | Max provider retry attempts on free tier |
| `BYOK_RATE_LIMIT_PER_MINUTE` | `30` | Per-user BYOK requests per minute |
| `KEY_VALIDATE_LIMIT` | `5` | Per-user `/api/llm/validate` calls per minute |
| `LLM_KEY_FINGERPRINT_PEPPER` | `""` | Server pepper for HMAC-SHA256 model-list cache keys |
| `QUERY_DEADLINE_SECONDS` | `90.0` | End-to-end monotonic query deadline |
| `MAX_TOTAL_PROVIDER_CALLS` | `12` | Max total provider calls per request (including fallback) |

## License

This project is open-source software licensed under the [MIT License](LICENSE).

