# SchemaDrill

<p align="center">
  <img src="docs/assets/schemadrill-banner.jpg" alt="SchemaDrill" width="720" />
</p>

Ask a Postgres database a question in plain English, and get back the SQL and the rows. Use the demo data, or connect your
own Neon database.

**[Try it](https://schemadrill.cloud.run/)** (Google sign-in) · [Why it's built this way](docs/decisions.md) ·
[How your data is protected](docs/safety.md)

Gemini writes the SQL. Most of this repo deals with what comes after: the SQL might be wrong, the database belongs to
someone else, and the server can die halfway through a job.

## The three parts worth reading

**The SQL guard** · [`app/sql_guard.py`](app/sql_guard.py)

I treat the model's SQL like input from a stranger. [`guard_sql()`](app/sql_guard.py) parses it and lets through a single
`SELECT`, only on tables the model was shown, with a row limit. It checks the whole syntax tree, so a `DELETE` tucked
inside a `WITH` is caught too. After that, Postgres runs it in a read-only transaction.

**Other people's databases** · [`app/connections/`](app/connections/)

You paste a connection string. The server uses it for that request and never saves it. Roles that can write to your tables
are turned away. Ask for someone else's connection and you get a 404, so you can't even tell it exists.

**A job queue in Postgres** · [`app/connections/jobs.py`](app/connections/jobs.py)

Connecting a database with 200 tables used to hold the request open for 14.3 seconds. Now it answers in 0.27 and a worker
does the rest. If that server dies, another one takes over the job within about a minute.

<sub>Measured once before and once after, with one CPU core per server and Postgres on the same machine. A real Neon database
is further away, so expect more.</sub>

## What happens to a question

```mermaid
flowchart LR
    Q([Question]) --> R["Take every table, or the<br/>6 closest in a big database"]
    R --> G["Gemini writes SQL"]
    G --> C["guard_sql()"]
    C --> E["EXPLAIN"]
    E --> X["Run it read-only"]
    X --> A([SQL and rows])
    C -- "refused: try once more" --> G
    E -- "error: try once more" --> G
    X -- "bad value: try once more" --> G
```

The [code tour](docs/code-tour.md) follows a question, and then a new connection, from function to function.

## How good are the answers?

| Test | Score |
| --- | --- |
| Chinook, a small music store | 23 of 23 |
| E-commerce | 5 of 6 |
| Organization | 6 of 6 |
| Complex synthetic, where most joins need two columns | 6 of 6 |
| [BIRD Mini-Dev](evaluation/bird/README.md): 500 public questions, 11 databases | 30.4% (152 right) |

An answer counts as right when its rows match the reference answer's rows. SQL that merely runs doesn't count.

The first four are [easy, and written for this project](evaluation/README.md#small-benchmark). They scored 34 of 41 until I
reworded six questions that didn't say which columns they wanted. BIRD is the hard one, and the one to judge by. 30.4% is my
starting score there, and it's low. Of the 348 wrong answers, 346 ran without an error and returned the wrong rows. So the next
step isn't catching more errors. It's telling the model more about the data.

One thing is fixed already: the app used to show the model only 6 tables per question, which left out a needed one for 76 of the
500. Small databases are now shown whole.

Every deploy also has to answer [5 Chinook questions](evaluation/chinook/cases.json) through the real Gemini and get them all
right. That catches a broken deploy. It says little about accuracy.

## Run it

You need Docker and a Gemini API key. To sign in, you also need a Neon Auth project, because every page of the app is behind
a login.

```sh
cp .env.example .env     # then fill in GEMINI_API_KEY and the NEON_AUTH_* settings
docker compose up -d --build
curl --fail http://localhost:8000/health   # the first start takes a few minutes
```

Without a login or a key, you can still run the tests and the evaluator. The [running guide](docs/running.md) has those
steps, how to load the demo data, and how to deploy.

## Built with

Python, FastAPI, PostgreSQL with pgvector, sqlglot for parsing SQL, Redis for rate limits, and a small React page. It runs as
one container on Google Cloud Run.

## Where to read on

| Question | Page |
| --- | --- |
| Why did you do it like this? | [Decisions](docs/decisions.md) |
| Can I trust it with my database? | [Safety](docs/safety.md) |
| Where is that in the code? | [Code tour](docs/code-tour.md) |
| How do the parts fit together? | [Architecture](docs/architecture.md) |
| What happens when I connect a database? | [Ingestion and the queue](docs/ingestion.md) |
| How do I connect mine? | [Connect Neon](docs/wiki/connect-neon.md), [use your own Gemini key](docs/wiki/byok-keys.md) |
| How do I run, test or deploy it? | [Running it](docs/running.md), [settings](docs/configuration.md) |
| How do I call it? | [API reference](docs/api-reference.md) |
| How is accuracy measured? | [Evaluation](evaluation/README.md) |
| What's next, and what has changed? | [Roadmap](docs/roadmap.md), [changelog](docs/changelog.md) |

[MIT License](LICENSE)
