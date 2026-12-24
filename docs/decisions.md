# Why it's built this way

The questions I'd ask if this were someone else's project, and my answers. Each one names the code it's about, and what the
choice costs.

- [The SQL](#the-sql)
- [Connecting someone's database](#connecting-someones-database)
- [The job queue](#the-job-queue)
- [Measuring it](#measuring-it)
- [Running it](#running-it)
- [Looking back](#looking-back)

## The SQL

### Why parse the SQL instead of asking a second model to check it?

A model can be talked into things. The question can say "ignore your rules", and so can a column name in someone's schema. A
parser can't be persuaded. [`guard_sql()`](../app/sql_guard.py) turns the SQL into a syntax tree and applies fixed rules to
it. The same SQL always gets the same answer, so I can test it, and it doesn't cost a second Gemini call.

The price is that it only knows the rules I wrote. Dangerous functions are blocked by name, in
[`BLOCKED_FUNCTIONS`](../app/sql_guard.py), and at first I missed some. `query_to_xml` runs SQL that is hidden inside a string,
where a parser sees only text. The next missing name is why there are more layers underneath.

### Doesn't a read-only role already make it safe?

Against writes, mostly. It doesn't stop a `SELECT` on a table that has nothing to do with the question, or one that returns
ten million rows. [`guard_sql()`](../app/sql_guard.py) does. The role and the read-only transaction stay underneath, because a
guard can have bugs. Mine did: a query could name a CTE `users` and use it to read the real `users` table.
[`_is_cte_reference()`](../app/sql_guard.py) now works out which one is meant, and the role that runs the SQL can't read that
table anymore.

### Why does a retry only see the last error?

[`messages_for_retry()`](../app/prompting.py) writes the prompt from scratch each time: the question, the tables, the last SQL
and what was wrong with it. My first version kept every failed try in the conversation, so each one cost more than the one
before.

What it costs: on a third try, the model has forgotten the first and can repeat its mistake. The site only tries twice unless
you ask for more, so this rarely matters.

### How many tables does the model see?

All of them, if the definitions fit in 20,000 characters, or about 5,000 tokens. Above that,
[`TenantPgVectorRetrievalProvider`](../app/retrieval.py) picks the 6 that are closest to the question. The guard refuses every
table the model wasn't shown.

It used to be 6 for everyone, because a big schema costs a lot to send and I expected it to distract the model. BIRD showed that
was a bad trade for small databases. Its largest has 13 tables, and none of the 11 needs more than 6,400 characters. Leaving
tables out saved almost nothing, and a needed one was missing for 76 of the 500 questions.

What it costs: 20,000 is a guess, not a measurement. Above it, the search can still miss a table, and a second try doesn't help,
because [`build_pipeline_stages()`](../app/pipeline.py) searches once per question.

### Why doesn't the model see any of the data?

Because it isn't mine to send. The model gets the question and the table definitions, and nothing from the rows.
[`table_ddls()`](../app/schema.py) reads Postgres's catalog. If a column is an enum or has a `CHECK` rule, the allowed values are
part of the definition, so the model sees those.

It costs right answers. If a status is plain text, the model has to guess whether it says `shipped` or `Shipped`. In the BIRD answers
I've sorted, 44 of the 161 that returned the wrong rows filtered on a value the column doesn't have, or found nothing. Example values
would help there. The demo data and BIRD follow the same rule, so no score here comes from help that your database wouldn't get.

### Why can the model say "that's off-topic"?

Because without another way out, it makes something up. Asked something like "who are you?", it wrote `SELECT 'I am an AI...'`. Now
[`SqlResponse`](../app/models.py) lets it answer that a question is off-topic or unclear, and
[`_is_tableless_literal_reply()`](../app/pipeline.py) catches the cases where it chats in SQL anyway. It can also turn away a
question it could have answered. I haven't measured how often.

### Why pgvector, and not a separate vector database?

I already need Postgres, and it only has to compare a question with at most a few hundred table definitions. Demo tables use an
index. User tables don't: [`TenantPgVectorRetrievalProvider`](../app/retrieval.py) compares the question with every table of that
one connection. A shared index is approximate, so other people's tables could push yours out of the results.

## Connecting someone's database

### Why is the connection string never saved, and what does that cost?

It's a username and password for someone else's data. If I kept it, even encrypted, a break-in at my place would become a
break-in at theirs. I first planned to encrypt it with a key service, and then dropped that: the password I don't have can't
leak. The `tenant_connections` table keeps the host, database, role and schema names.

The cost lands in the browser. [`dbCreds.js`](../frontend/src/dbCreds.js) keeps the string in the tab's `sessionStorage`, where
a malicious script on my page could read it, and you paste it again in every new tab. It also means the server can't do
anything with your database once a request is over, which shaped the [queue](#why-does-the-request-read-the-tables-and-not-the-worker).

### Why does it travel in a header?

URLs get saved by browsers, proxies and request logs, and a validation error repeats the request body back. Headers do
neither, and the request logs of Uvicorn and Cloud Run don't include these.

That leaves my own logs, and I got that wrong at first. Now [`RedactingFormatter`](../app/redaction.py) cleans every line on its
way out, stack traces included. For a string that gets rejected, [`connection_error()`](../app/api/errors.py) logs only an error
code. With a typo, a piece of the password can end up where the hostname belongs, and no filter can recognise that. So when
someone can't connect, my log doesn't tell me why. They see the reason, and I have to ask.

### Why only Neon?

If you could enter any address, you could make my server connect to anything, including machines on its own private network.
[`parse_and_validate_db_url()`](../app/connections/validate.py) only accepts hostnames that end in `.neon.tech`, on port 5432.
[`_check_ip_allowed()`](../app/connections/validate.py) then checks every address behind that name, and
[`connect_user_db()`](../app/connections/validate.py) connects to the one that was checked.

It shuts out Supabase, RDS and your own server. `ALLOWED_DB_HOST_SUFFIXES` can add hosts, but I'd want to look at each one
first.

### Why no "Connect Neon" button?

When I looked in November 2026, Neon offered its OAuth sign-in to business partners, and this is a free project. So you
[create a read-only role](wiki/connect-neon.md) and paste its connection string. That's more work for you. In return, you
decide exactly which tables the app can see.

### Why open a new connection for every query?

A pool would keep your password in the server's memory between questions. [`connect_user_db()`](../app/connections/validate.py)
opens a connection, uses it and closes it.

You pay for that in waiting time, twice per question: once for `EXPLAIN` and once to run the query. I could share one
connection between the two without keeping any password longer. I haven't yet.

## The job queue

### Why is the queue a Postgres table, and not Redis or Cloud Tasks?

A connection and its job have to be saved together. [`start_connection()`](../app/connections/service.py) inserts both in one
transaction. With a second system, a crash between the two writes leaves a connection nobody is working on.
[`claim_job()`](../app/connections/jobs.py) uses `FOR UPDATE SKIP LOCKED`, so two workers never take the same job.

The price is that embedding runs on the server that also answers questions, and they share a CPU. If that becomes a problem,
the worker moves to its own service and the table stays as it is.

### Why does the request read the tables, and not the worker?

The worker would need the connection string, and that isn't saved anywhere. So the request does the one step that needs it, in
[`_read_definitions()`](../app/connections/service.py), and the job holds only table definitions. Any server can pick it up.

You still wait for that step, and a sleeping Neon database can take a few seconds to wake. To keep it short,
[`table_ddls()`](../app/schema.py) reads a whole schema in three queries, however many tables it has.

### What if a server dies halfway?

A worker holds a job for 60 seconds at a time and renews that with [`renew_lease()`](../app/connections/jobs.py) while it works.
A dead server stops renewing, so the next worker that looks gets the job. Each claim has its own token. If the first server
was only frozen and wakes up later, its token is old and it can't save anything.
[`finish_job()`](../app/connections/jobs.py) saves all tables in one transaction, so you never query half a database.

Two costs. The new worker starts again from the first table, because saving progress for a few seconds of work wasn't worth the
code. And when no server is running at all, nobody looks until a request comes in. The page that shows your progress sends one
every 3 seconds, and [`get_ingest_job_status()`](../app/api/connections.py) wakes the worker.

### What if someone clicks Connect twice?

The page sends a random `Idempotency-Key`, and the same one again if you retry after an error.
[`_find_earlier_attempt()`](../app/connections/service.py) then returns the first connection instead of adding a second. It runs
before the limit is checked. Otherwise, repeating the request that took your last place would be refused.

The key lives in the page. If you reload and connect again, you can still add the same database twice.

### How does the limit of 3 hold when two requests arrive together?

It didn't. Both could count 2 connections, and both would add a third. When I sent 20 at once, it saved between 5 and 9.

[`_lock_user()`](../app/connections/service.py) now takes a Postgres lock for that user, and
[`_check_connection_limit()`](../app/connections/service.py) counts again while holding it. Your own requests wait for each other
while one saves. Other users' don't.

## Measuring it

### Why compare results and not SQL?

There are many right ways to write the same query. [`compare_result_sets()`](../evaluation/result_compare.py) runs the model's
SQL and the reference SQL, and compares the rows. My first version counted "it ran without an error" as correct, which made
wrong answers look right.

It isn't perfect. Two different queries can return the same rows by luck. And it can be too strict: in the first run of the
small benchmark, 6 of the 7 misses had the right rows and other columns than the reference. The questions hadn't said which columns
they wanted, so I reworded them.

### Does self-correction help?

A little. On [BIRD](../evaluation/bird/README.md), a second try rescued 13 of 500 questions: 27.8% right without it, 30.4% with
it. It only starts when something fails, and nearly all wrong answers run fine and return the wrong rows.

On the 23 Chinook questions, an early run went from 7 right answers to 14. In a later run with better prompts, it was 19 either
way.

### And adding tables that are linked by a foreign key?

I can't say either. It went from 5 to 6 right out of 6 on one small set, and from 7 to 5 out of 23 on another. That's noise. It's
off unless you switch it on. It only matters for databases that are too big to show whole, and BIRD has none.

### Why BIRD, when Chinook was already there?

The Chinook questions were written for this project, about three tables, so they can't tell you much.
[BIRD](../evaluation/bird/README.md) has 500 questions that other people wrote, about 11 databases. A run takes about two hours, because it asks slowly enough to stay
within Gemini's limits.

### Why is an outage not a wrong answer?

If Gemini is busy, that says nothing about the SQL. [`PacedModel`](../evaluation/bird/run.py) waits and asks again, and there's
no score until every question has an answer. So a run can take until the next day.

## Running it

### Why one container?

The page, the API, the embedding model and the worker all start together. There's one thing to deploy, and a request can wake
the worker directly. The cost is that they share a CPU, so preparing a big database can slow down other people's questions. I
haven't measured by how much. That's the load test on the [roadmap](roadmap.md).

### Why does the CPU stay on after a response?

Cloud Run normally takes most of the CPU away once a response is sent, and the worker would stop with it.
`--no-cpu-throttling` in [`cloudbuild.yaml`](../cloudbuild.yaml) keeps it on. Google then bills for as long as a server is up,
not only while it answers.

### What if Redis is down?

Redis counts requests across servers. Without it, [`enforce_query_quota()`](../app/services/quota.py) refuses free questions,
because those spend my Gemini key. The general limit in [`enforce_request_limit()`](../app/services/quota.py) does the opposite
and lets everyone through. Otherwise a Redis outage would take down every page.

### Why is the PDF made in the browser, without a library?

The rows are already there, so sending them back to the server would only cost time.
[`buildPdfBytes()`](../frontend/src/utils/export.ts) writes the file by hand, which saves a dependency and its security updates.
It also means I own several hundred lines of PDF code, and letters outside the Latin alphabet come out as `?`. The CSV export has
no such limit.

## Looking back

### What didn't work?

- **The retry that wasn't told what went wrong.** [`feedback()`](../app/prompting.py) wrote a helpful explanation of each error,
  and the pipeline threw it away. The tests were green, because they only checked that it was called. Now they read the prompt.
- **Foreign keys nobody could see.** Postgres hides them in `information_schema` from roles that can only `SELECT`, and that's
  the only kind of role I accept. So the model never learned how your tables connect. [`table_ddls()`](../app/schema.py) reads
  `pg_catalog` now.
- **Two people signing up at the same moment.** Each sign-up loads the demo data, and Postgres refuses to change the same
  permissions twice at once. One of the two got a 500. [`provision_user()`](../app/tenant.py) takes a lock now.
- **A number that looked great.** The README used to open with self-correction doubling the score. That was 7 more right
  answers, once.

### What would I change first?

1. **Find out why wrong answers are wrong.** The first BIRD score is 30.4%, and almost every miss ran without an error. I'm sorting
   them by cause, so I fix the biggest one first.
2. **Find out what it can handle.** I know how it behaves when a server dies. I don't know how many questions per second it
   answers.
3. **Create tables before the app starts.** [`ensure_tenant_schema()`](../app/tenant.py) creates them when they're first needed,
   so the app has to run as their owner. A migration step would let it run with less.
