# Roadmap: Planned Features and What's Next

**Product direction:** SchemaDrill moves from a demo over curated datasets to a free platform where
**each user brings their own Neon database (via connection string) and their own LLM keys (BYOK)**.

> SchemaDrill is free and non-commercial. It does **not** use Neon OAuth. See
> [why-no-neon-oauth.md](why-no-neon-oauth.md).

## Product flow

CSV / Excel upload and providers other than Gemini are not built yet.

```mermaid
flowchart TD
    A[Sign in with Google] --> B["Add database<br/>(paste a read-only Neon connection string)"]
    B --> V["Validate the role is read-only"]
    V --> S["Introspect schema and embed<br/>(table structure only)"]
    A --> K["Add a Gemini key (BYOK)"]
    S --> D[Pick a database in the dropdown]
    K --> D
    D --> Q[Ask in natural language]
    Q --> R["Generated SQL + results"]
    R --> X["Export CSV / PDF"]
    D -. planned .-> U["Upload CSV / Excel<br/>into own database"]
```

## Status of the core features

| # | Feature | Status | Reality check against the code |
| --- | --- | --- | --- |
| 1 | **Google authentication** | **Shipped** | Neon Auth with Google, JWT verification, user record with email/display name capture, sign-out and session-expiry UX |
| 2 | **Connect your Neon database** | **Shipped** | Session-held credentials via `X-DB-Url`, SSRF validation matrix, read-only check, exact schema vector store, per-request user-DB execution (`v0.6.0`–`v0.6.7`); foreign keys visible to read-only roles (`v0.8.0`) |
| 3 | **BYOK (multi-provider)** | **Gemini shipped; other providers planned** | Key held in browser memory only, one optional fallback model, sticky routing, rate limiting (`v0.5.0`) |
| 4 | **Run SQL through the website** | **Shipped** | Runs on curated shared datasets and user-connected Neon databases (`v0.6.0`), with `change_script` mode for mutations |
| 5 | **Search interface and dataset selector** | **Shipped** | Combined Demo + Neon Connections dataset & schema selector, responsive layout, dark-themed controls, brand logo mark & favicons (`v0.6.1`, `v0.7.1`–`v0.7.2`) |
| 6 | **CSV / PDF export** | **Shipped** | Client-side CSV export with formula-injection protection + zero-dependency multi-page PDF 1.4 report export (`v0.7.0`) |
| 7 | **CSV / Excel upload** | Planned | New tables first |

## Phases

Ticked items are in the code. **Dropped** items were replaced by a different design: the server
stores no database passwords or LLM keys.

### Phase 1: Foundation for tenancy
- [ ] Control-plane tables: `tenant_connections` exists. `llm_keys`, `query_history` and `usage` do not.
- [ ] Separate writer role (`schemadrill_app`) for control-plane tables. The serving role's access to user tables was removed (`v0.8.0`), but the control plane still uses an owner or writer role.
- [x] Deployment secrets come from Secret Manager in `cloudbuild.yaml`.
- [x] Per-request LLM credentials passed through `pipeline` and `llm_client`.
- [x] Per-user, per-connection embeddings (`tenant_schema_embeddings`).
- Dropped: a `credentials` table and KMS envelope encryption.

### Phase 2: Connect your Neon database (connection string)
User guide: [wiki/connect-neon.md](wiki/connect-neon.md).
- [x] `/api/connections` endpoints: inspect, create, list, re-ingest, delete. Responses never include the password.
- [x] Ingest in the background through a job queue, with progress and retries ([how](ingestion.md#how-the-queue-works)).
- [x] Validation: TLS (`verify-full`), Neon hostnames only (SSRF protection), connect and statement timeouts.
- [x] Role check: roles with write or administrative access are rejected, with read-only setup SQL. This replaces showing an access level and warning owners.
- [ ] Drift handling. Schema introspection and embedding on connect, and manual re-ingest, are done ([how](ingestion.md)). Today drift handling is only a re-ingest hint after missing-table or missing-column errors, plus a 24-hour expiry.
- [x] Database dropdown backed by saved connections, with curated demos alongside.
- [x] Cold starts: one connection retry, and a UI message that the database may be waking up.
- [ ] A stored `needs_reconnect` health state. Today the UI offers **Reconnect** when credentials are missing or rejected.
- [ ] **Sign-up redirect (no OAuth):** a "Create a free Neon account" link.
- [ ] In-app link to the connect wiki. The app has a read-only role SQL guide.
- Dropped: storing connection strings encrypted, and a one-time owner-string setup.

### Phase 3: BYOK, multiple LLM providers
User guide: [wiki/byok-keys.md](wiki/byok-keys.md).
- [ ] Providers: the interface and Gemini are done. Anthropic Claude, OpenAI GPT and OpenAI-compatible endpoints are not.
- [x] Gemini model selection, with one optional fallback model.
- [x] Key validation by listing models. If the provider is temporarily unavailable, a built-in list is shown and the key is not verified.
- [x] Backoff and retry on rate limits and temporary provider errors.
- [x] Key redaction in logs and errors, with tests.
- [x] Per-user rate limits.
- [ ] Usage tracking per user and per key.
- Dropped: `/api/llm-keys` endpoints, stored key health states, and fallback across several saved keys.

### Phase 4: Query the user's database and export
- [x] Run the pipeline (retrieve, generate, guard, `EXPLAIN`, execute) against the user's connection.
- [x] Allowed tables derive from the retrieved, introspected schema. The AST guard, read-only transaction, statement timeout, and row cap apply.
- [x] Show generated SQL and results.
- [ ] Editable SQL that goes back through the guard.
- [x] **CSV export** with CSV formula-injection protection (`v0.7.0`).
- [x] **PDF export** of results (client-side PDF 1.4 report with question, SQL, metadata, and row-capped paginated table, `v0.7.0`).

### Phase 5: Write path (CSV / Excel upload)
Writes would be an explicit upload feature. Today, a change request on a user database returns a
script for review, and SchemaDrill never executes it.
- [ ] Separate **writer credential**, never reused for reads.
- [ ] Upload wizard: file size limits, parse CSV/XLSX, preview, type inference, column mapping.
- [ ] **New tables first.** Appending to existing tables later.
- [ ] Transactional load (`COPY` or batched), dry-run summary, explicit confirmation, rollback on error.
- [ ] Re-introspect and re-embed after any schema change.

### Maintenance (found while checking the documentation, 2026-11-29)
- [ ] Ingest demo schemas automatically, and remove rows for dropped tables.
- [ ] Forward `/api` in the Vite development proxy.
- [ ] Make the database-permission test independent of `.env`.
- [x] Keep credentials out of every log line, stack traces included ([how](solution-design.md#keeping-credentials-out-of-the-logs)).
- [ ] Scan the logs for credentials outside the app as well, for example with Google's Sensitive Data Protection. Worth its cost for a paid product.

### Accuracy
- [ ] Measure accuracy on BIRD Mini-Dev, as an honest starting score. The [workflow](../evaluation/bird/README.md) is ready; the score is pending.
- [ ] Find the right tables more often. With `top_k=6`, the search finds every needed table for 424 of BIRD's 500 questions. `top_k=10` or foreign-key expansion would reach 496. Measure the starting score first.
- [ ] Then make the benchmark tougher, and improve the score on it.

### Phase 6: Extensions (discussed ideas, not commitments)
- [ ] Query history and saved queries.
- [ ] Query explanations and optimization hints (using `EXPLAIN` output).
- [ ] Usage dashboard (tokens, estimated cost, quota).
- [ ] Per-user workspaces and sharing.

## Understanding connection strings (not a share link)

A Neon connection string is a **database username and password**, not a Google Drive style link
with permission levels. Access depends on the role in the string: owner (everything), writer,
or read-only. That is why SchemaDrill accepts only a read-only role, and any future write
credential would be kept separate. Details in
[wiki/connect-neon.md](wiki/connect-neon.md).

## Cross-cutting risks

| Risk | Mitigation |
| --- | --- |
| Connection strings and API keys leaking | Not stored on the server; log redaction. The browser keeps connection strings in `sessionStorage`, so a read-only role limits the damage |
| Owner-level strings pasted by users | Rejected by the role check |
| Cross-tenant data access | Per-connection scoping and an ownership check on every request; the serving role has no access to user tables |
| Malicious generated SQL | AST guard plus read-only role and transaction, row cap, and a statement timeout on user databases (demo queries have none in the application code) |
| SSRF through user-supplied connection strings | Neon hosts only, TLS, resolve and validate every address, pin the validated address |
| Prompt injection from schema or data content | Treat schema text as untrusted. The guard and database privileges are the boundary |
| Cost and abuse | Per-user rate limits and concurrency caps. Usage metering is planned |
| Dead credentials (expired DB or LLM key) | Clear errors, with prompts to reconnect or update the key |

## Suggested next steps

Add a second LLM provider behind the existing interface, then
CSV / Excel upload.
