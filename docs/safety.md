# How your data is protected

What could go wrong when you connect your database, what stops it, and what I don't cover yet.

| What could go wrong | What stops it | Where |
| --- | --- | --- |
| It changes or deletes your data | Roles that can write are turned away when you connect | [`verify_readonly_role()`](../app/connections/validate.py) |
| | Every query runs in a read-only transaction | [`connect_user_db()`](../app/connections/validate.py) |
| | Only a single `SELECT` gets through. If you ask for a change, you get a script to look at. It's never run | [`guard_sql()`](../app/sql_guard.py) |
| Someone steals your password from my database | It isn't there. Only the host, database, role, schema names and table definitions are | [`start_connection()`](../app/connections/service.py) |
| Someone finds it in my logs | Two layers, [below](#keeping-credentials-out-of-the-logs) | [`redact_secrets()`](../app/redaction.py) |
| Someone listens on the network | HTTPS to the site. From there to your database, encrypted, with the certificate checked | [`connect_user_db()`](../app/connections/validate.py) |
| Another user reaches your connection | Every lookup asks for the connection *and* its owner. Anyone else gets a 404 | [`_load_connection()`](../app/connections/service.py) |
| Another user's question finds your tables | The table search is limited to one connection and its owner | [`TenantPgVectorRetrievalProvider`](../app/retrieval.py) |
| Someone uses the app to reach private servers | Only `.neon.tech` hosts on port 5432, and never a private address | [`parse_and_validate_db_url()`](../app/connections/validate.py) |
| A query overloads your database | 15 seconds per statement, 1,000 rows, 1 MiB, and 2 questions at a time | [`connect_user_db()`](../app/connections/validate.py), [`execute()`](../app/executor.py), [`query_slots()`](../app/services/slots.py) |
| Your data stays with me | Query results aren't stored or logged. Table definitions expire after 24 hours, and are deleted at the next cleanup | [`reap_expired_and_stale_connections()`](../app/connections/service.py) |

The Gemini key works the same way: sent with each request, never saved. The browser keeps it in memory only, so it's gone when
you reload.

What is kept where, and for how long, is in the [Neon guide](wiki/connect-neon.md#where-your-data-goes).

## Keeping credentials out of the logs

| Layer | Where | Catches | Misses |
| --- | --- | --- | --- |
| Don't write it | [`connection_error()`](../app/api/errors.py) logs only a code when a connection string is rejected | Pieces of a password. With an unencoded `/` or `@`, one can end up as the "host" | Unexpected errors |
| Clean the output | [`RedactingFormatter`](../app/redaction.py) wraps every log handler that exists at startup, Uvicorn's too | This request's own credentials, and anything shaped like one, in any line or stack trace | Pieces, and passwords under 6 characters outside a connection string |

[`tests/test_log_redaction.py`](../tests/test_log_redaction.py) checks the first layer with the second one switched off.

## What isn't covered

**In your browser**

- The connection string sits in the tab's `sessionStorage`. A malicious script on the page could read it. That's the main reason
  for a read-only role made just for this.

**What Gemini sees**

- Your question and your table definitions: all of them for a small database, the closest ones for a big one. No rows. If a
  definition lists the values a column allows, as an enum or a `CHECK` rule, that list is part of it.
- When a query fails, that query and the reason, for the second try. If Postgres can't plan it, the reason is its message, which can
  quote a value from the query. If it fails while running, the message could quote a value from your rows, so
  [`build_pipeline_stages()`](../app/pipeline.py) only passes on the type of error.
- Names and rules from your definitions reach the model as they are, so they could contain instructions. The guard and
  the database role are what limit the damage, not the prompt.

**The read-only check**

- It runs when you connect and when you re-ingest, not on every question. The read-only transaction does apply every time.
- It looks at role attributes, table ownership and table privileges. It doesn't look at single columns, functions or sequences.

**The guard**

- It blocks functions [by name](../app/sql_guard.py), so it can miss one. The role's own permissions are the stronger limit.

**The demo data**

- Everyone shares it, and it's read-only. Demo questions are written to the logs.
- Demo queries have a row limit but no time limit of their own.

**The logs**

- For your own database, neither the question nor the SQL is logged. The names of the tables found for it are, and the database's
  hostname can be.
- If the model asks for a table it may not use, that name is logged too, even when it made the name up.
- If the SQL can't be parsed, only the place of the mistake is logged. [`guard_sql()`](../app/sql_guard.py) keeps the parser's own
  message for the retry, because it quotes the SQL, and that can contain a value from your question.
- A crash I didn't plan for is logged with its error message, or I couldn't find the cause. Credentials are filtered out of it,
  but it could still quote a piece of the SQL.

**The app itself**

- It creates its own tables, so it runs as their owner. The role that runs the model's SQL on demo data is a different one, and
  can't read users or connections.
- If `NEON_AUTH_ISSUER` or `NEON_AUTH_AUDIENCE` isn't set, that part of the sign-in token isn't checked.
- Using, re-ingesting or deleting another user's connection gives a 404. I checked that by hand with two users on a real Postgres.
  Only the page that shows a job's progress has an automated test for it.
