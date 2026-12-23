# Running it

- [On your machine](#on-your-machine)
- [Demo data](#demo-data)
- [Tests](#tests)
- [Deploying to Cloud Run](#deploying-to-cloud-run)

All settings are in [configuration](configuration.md).

## On your machine

You need Docker with Compose. For the full app you also need a Gemini API key and a Neon Auth project with Google as a
provider, because everything except `/health` and the API docs is behind a login.

```sh
cp .env.example .env
docker compose up -d --build
curl --fail http://localhost:8000/health
```

The first start downloads an embedding model of about 130 MB, and the app doesn't answer until it has it. On a slow connection
that takes minutes, so repeat the `curl` until you see `{"status":"ok"}`.

For signing in and asking questions, fill these in before the second command, in `.env`:

| Setting | Value |
| --- | --- |
| `GEMINI_API_KEY` | From Google AI Studio |
| `NEON_AUTH_JWKS_URL` | Ends in `/neondb/auth/.well-known/jwks.json` |
| `NEON_AUTH_ISSUER` | The same address without the path |
| `VITE_NEON_AUTH_URL` | The sign-in address. It's built into the page, so rebuild after changing it |

Add `http://localhost:8000` to the trusted origins in Neon Auth, then open <http://localhost:8000/>. The API docs are at
<http://localhost:8000/docs>.

Compose uses ports 8000 and 5432. If something else has one of them, change the left number under `ports` in
[`docker-compose.yml`](../docker-compose.yml).

To work on the page alone, run `npm install` and `npm run dev` in `frontend/`. It only passes `/query` and `/health` on to the
server, so signing in and connecting databases don't work there. Use port 8000 for those.

## Demo data

The database starts with Chinook, a small music store. The other three datasets are added when the first user signs in. A
dataset can't be queried until its tables are in the search:

```sh
docker compose exec app python -m ingest.schema_ingest chinook
```

After someone has signed in, do the same for `ecommerce`, `organization` and `complex_synthetic`. Run it again whenever you change
a demo table.

## Tests

You need Python 3.12.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
pip install --index-url https://download.pytorch.org/whl/cpu torch   # skips several GB of GPU files
pip install -r requirements-dev.txt

pytest -q
ruff check .
black --check .
```

About 50 of the tests need a real Postgres and are skipped without one. They create and delete their own data, but point them at
a database you can afford to lose:

```sh
docker compose up -d db
TEST_DATABASE_ADMIN_URL=postgresql://schemadrill_admin:schemadrill@localhost:5432/schemadrill pytest -q
```

If your `.env` points at a real database, read [tests and `.env`](configuration.md#tests-and-env) first.

GitHub runs all of this on every push, and checks the page, the Docker image and the evaluator
([`ci.yml`](../.github/workflows/ci.yml)). [`codeql.yml`](../.github/workflows/codeql.yml) looks for security problems. Its version is
pinned, because a newer one kept failing to download its tools in November 2026. Raise it now and then.

## Deploying to Cloud Run

The image contains the page and the API. You bring a Postgres with pgvector, such as Neon, and a Redis if you run more than one
server.

**1. Prepare the database** once, as its owner:

```sh
for file in init tenant tenant_connections load_demo_dbs load_benchmark_datasets; do
  psql "$REMOTE_ADMIN_DATABASE_URL" -v ON_ERROR_STOP=1 -f "scripts/$file.sql"
done
```

`init.sql` gives the `schemadrill_readonly` role the password `schemadrill`. **Change it before anyone else can reach the
database.** Then [load the demo data](#demo-data) with `INGEST_DATABASE_URL` set to the same owner.

**2. Deploy:**

```sh
gcloud run deploy schemadrill --source . --region asia-south1 --allow-unauthenticated \
  --memory 2Gi --cpu 1 --min 0 --max 2 --no-cpu-throttling --timeout 300
```

`--no-cpu-throttling` keeps the [ingestion worker](decisions.md#why-does-the-cpu-stay-on-after-a-response) running after a
response. Google then bills for as long as a server is up, so set a billing alert.

**3. Configure the service.** Keep the secrets in Secret Manager.

| Setting | Value |
| --- | --- |
| `DATABASE_URL` | As `schemadrill_readonly`. The model's SQL runs with this role |
| `INGEST_DATABASE_URL` | As the owner, on the same host |
| `GEMINI_API_KEY` | |
| `REDIS_URL` | The live site uses Upstash's free plan, with its `rediss://` address. Google's own Redis has a fixed monthly price and needs a private network |
| `NEON_AUTH_JWKS_URL`, `NEON_AUTH_ISSUER`, `NEON_AUTH_AUDIENCE` | Leaving out the last two skips those checks |
| `ENVIRONMENT` | `production` |

**After that, a push to `main` deploys.** [`cloudbuild.yaml`](../cloudbuild.yaml) builds the image, runs the tests in it, and asks
Gemini 5 Chinook questions. If one answer is wrong, or Gemini is down, nothing is deployed. It doesn't wait for GitHub's checks, and it doesn't
change the database or load demo data.
