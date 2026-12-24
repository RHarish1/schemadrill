# API Reference

The HTTP API, defined in `app/api/`. Interactive documentation is at `/docs`
and `/redoc`. The generated OpenAPI schema does not describe the custom headers below.

## Endpoints

| Method and path | Sign-in | Purpose |
| --- | --- | --- |
| `GET /health` | No | Liveness check. Returns `{"status": "ok"}`; does not check the database |
| `GET /api/me` | Yes | The signed-in user's stored profile |
| `GET /api/datasets` | Yes | The demo dataset catalog (the same list for every user) |
| `GET /metrics` | Yes | In-process counters as JSON |
| `POST /api/llm/validate` | Yes | Check a Gemini key and list its models |
| `POST /query` | Yes | Ask a question |
| `POST /api/connections/inspect` | Yes | List schemas in a user's database. Stores nothing |
| `POST /api/connections` | Yes | Create a connection and queue its ingestion |
| `GET /api/connections` | Yes | List the user's connections |
| `POST /api/connections/{id}/reingest` | Yes | Queue a rebuild of a connection's embeddings |
| `GET /api/ingest-jobs/{id}` | Yes | Progress of an ingestion job |
| `DELETE /api/connections/{id}` | Yes | Delete a connection and its embeddings |

When the frontend build is present, it is served at `/`. There is no CORS configuration, so
browser clients are expected to be same-origin.

## Headers

| Header | Direction | Use |
| --- | --- | --- |
| `Authorization: Bearer <JWT>` | Request | Neon Auth token. Required wherever sign-in is |
| `X-LLM-Api-Key` | Request | The caller's Gemini key. Its presence selects the BYOK tier |
| `X-LLM-Provider` | Request | Optional, default `gemini`. Other providers are not available yet |
| `X-DB-Url` | Request | Percent-encoded PostgreSQL connection string, for connection calls and user-database queries |
| `Idempotency-Key` | Request | Optional, on `POST /api/connections`. Makes repeating the request safe ([how](#repeating-a-connect-request)) |
| `X-Request-Id` | Both | Optional correlation ID, echoed back. Otherwise taken from Cloud Run's trace header or generated |
| `X-RateLimit-Remaining` | Response | Requests left in the tightest bucket, on `/query` |
| `Retry-After` | Response | Seconds to wait, on rate-limit responses |
| `Location` | Response | The job to follow, on a `202` |

**Percent-encode the whole `X-DB-Url` value.** The server decodes it once. Sending a raw string
whose password contains an escape such as `%40` breaks the URL.

## `POST /query`

### Request body

| Field | Type | Default | Rules |
| --- | --- | --- | --- |
| `question` | string | required | Not empty |
| `db` | string | required | Dataset ID, or the schema name on a user connection. Letters, digits and underscores only, not starting with a digit |
| `top_k` | integer | 6 | 1 to 10. Has no effect on a small schema, which is [shown whole](ingestion.md#at-query-time) |
| `fk_expansion` | boolean | `false` | Add tables one foreign key away |
| `max_retries` | integer | 1 | 0 to 3. Free tier is capped at `FREE_TIER_MAX_RETRIES` |
| `model` | string | none | BYOK only. Must be available to the key |
| `fallback_model` | string | none | BYOK only |
| `connection_id` | string | none | Query a user database. Needs `X-DB-Url` and, by default, BYOK |

A schema whose name doesn't match the `db` pattern (for example, one containing a hyphen) can be
ingested but not queried.

```sh
curl -X POST http://localhost:8000/query \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"db":"chinook","question":"List the names of all artists."}'
```

### Response body

| Field | Meaning |
| --- | --- |
| `status` | `success` or `failed`. **A failed query can still be HTTP 200** |
| `kind` | `read` or `change_script` |
| `executed` | `false` for a change script. Not meaningful when `status` is `failed` |
| `sql` | The SQL, after the guard rewrote it. May be null |
| `columns`, `rows`, `table_markdown` | Results |
| `warnings`, `message` | Change-script warnings and instructions |
| `attempts` | Generation attempts made. 0 if the question was rejected before any model call |
| `reason` | Why it failed |
| `hint_code`, `hint_message` | `irrelevant_query`, `needs_detail` or `schema_maybe_stale`, with guidance |
| `execution_trace` | Sanitized stages, timings, retrieved tables and retry reasons. May be null |

## Connections

`POST /api/connections` takes `{"label": "...", "schemas": ["public"]}`: a label of 1 to 100
characters and at least one schema.

Create and re-ingest read the table definitions, then answer `202 Accepted` with the connection, its
`job_id`, and a `Location` header. The embeddings are made in the background. Follow the job until its
`status` is `succeeded` or `failed`:

```json
{"id": "...", "connection_id": "...", "status": "running", "tables_done": 42, "tables_total": 200,
 "attempt": 1, "max_attempts": 3, "error_code": null, "created_at": "...", "finished_at": null}
```

The other statuses are `queued` and `running`. Each check counts toward the limit on all requests, so ask
every few seconds, not faster. See [ingestion.md](ingestion.md).

A connection has `id`, `label`, `host`, `database`, `role_name`, `schemas`, `ingest_status`,
`table_count`, `ingested_at`, `expires_at`, `created_at`, `is_expired`, `needs_credentials` and `job_id`,
which is null unless a job is unfinished. Passwords are never returned. `needs_credentials` is always
`true`, because the server keeps none.

Deleting returns `{"ok": true}`. Another user's connection or job returns `404`, like a missing one.

### Repeating a connect request

If the answer to `POST /api/connections` gets lost, sending it again would add the database twice. To
prevent that, send an `Idempotency-Key` of 1 to 255 characters: a random one for each new connection, and
the same one when you repeat the request.

| Request | Answer |
| --- | --- |
| New key | `202`, a new connection |
| Same key and details, still ingesting | `202`, the same connection and job |
| Same key and details, ingestion ended | `200`, the same connection. No `job_id` or `Location` |
| Same key, different details | `422 idempotency_key_reused` |
| No key | `202`, a new connection each time |

- The details are the label, host, database, role and schemas. The password isn't compared or stored.
- Keys are separate for each user, and last until the connection is disconnected or expires.
- A repeated request is answered even if you have reached the connection limit since.
- It still counts toward the limit of 10 connection changes a minute.

## Errors

Every error has a `detail` for people and a `code` for programs:

```json
{"detail": "Connection not found", "code": "not_found"}
```

`detail` is text, except for `validation_error`, where it is FastAPI's list of invalid fields. Some `/query` errors
also include `execution_trace`.

| HTTP | `code` | When |
| --- | --- | --- |
| 400 | `llm_key_required` | `X-LLM-Api-Key` is missing on key validation |
| 400 | `invalid_llm_provider` | Unknown provider |
| 400 | `model_choice_requires_key` | Choosing a model without your own key |
| 400 | `model_not_available` | The key can't use the chosen model |
| 401 | `auth_required` | No token |
| 401 | `token_expired` | The token has expired |
| 401 | `invalid_token` | The token isn't valid |
| 403 | `byok_required` | Querying a user database on the free tier |
| 403 | `db_credentials_required` | `X-DB-Url` is missing |
| 403 | `db_credentials_rejected` | Bad or disallowed connection string, failed login, or a role that isn't read-only |
| 403 | `connection_mismatch` | The string doesn't match the stored host, database or role |
| 403 | `invalid_llm_key` | Gemini rejected the key |
| 404 | `not_found` | Connection or job not found, its schema wasn't ingested, or an unknown URL |
| 404 | `dataset_not_found` | Demo dataset not available to this user |
| 405 | `method_not_allowed` | Wrong HTTP method for the URL |
| 409 | `connection_limit` | Too many connections |
| 409 | `connection_not_ready` | Ingestion is running or failed |
| 409 | `ingest_in_progress` | Re-ingesting a connection that already has an unfinished job |
| 409 | `schema_stale` | The connection expired. Re-ingest it |
| 422 | `idempotency_key_reused` | The `Idempotency-Key` was already used for a different connection |
| 422 | `too_many_tables` | The selected schemas have more tables than one connection allows |
| 422 | `validation_error` | Missing or invalid fields, or a body that isn't JSON |
| 429 | `free_tier_exhausted` | A free-tier limit was reached |
| 429 | `llm_quota_exceeded` | Gemini limited the caller's key |
| 429 | `llm_rate_limited` | Gemini limited SchemaDrill's own key |
| 429 | `rate_limited` | Request, BYOK, validation or connection-change limit |
| 500 | `internal_error` | Unexpected failure |
| 503 | `auth_not_configured` | Sign-in isn't set up on the server |
| 503 | `rate_limiter_unavailable` | The rate limiter is down |
| 503 | `capacity_busy` | Too many queries on this server |
| 503 | `user_db_busy` | Too many of your queries on your database |
| 503 | `llm_unavailable` | Gemini is unavailable, or the provider is listed but not supported yet |
| 503 | `user_db_unreachable` | The user's database can't be reached |
| 504 | `user_db_timeout` | The user's database took too long |
| 504 | `query_timeout` | The query deadline passed |

## Rate and concurrency limits

| Limit | Default | Scope |
| --- | --- | --- |
| Free-tier queries | 5 per hour and 15 per day | User |
| Free-tier queries | 300 per day | All users |
| BYOK queries | 30 per minute | User |
| Key validations | 5 per minute | User |
| Connection create, re-ingest and delete | 10 per minute | User |
| All signed-in requests, except key validation and `/metrics` | 60 per minute | User |
| Concurrent queries | 8 | Server instance |
| Concurrent user-database queries | 2 | User, per instance |

Windows are fixed, not sliding. A `/query` request is counted before the model-selection and
capacity checks, so a request those reject still uses quota. The limit on all requests is
checked right after sign-in, before the database is used. If Redis fails, free-tier queries are
refused, the limit on all requests is skipped, and the others follow `REDIS_FAIL_OPEN`. Without
`REDIS_URL`, limits are kept in memory per instance.
