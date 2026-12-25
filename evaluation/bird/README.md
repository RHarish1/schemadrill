# BIRD Mini-Dev

[BIRD](https://bird-bench.github.io/) is a public text-to-SQL benchmark. This folder measures
SchemaDrill on its Mini-Dev edition for PostgreSQL: 500 questions about 11 databases with 75 tables.

**Score: 30.4%.** The first full run, on 24 December 2026, with `gemini-3.1-flash-lite` and commit `0ddd313`:

| | Right | Accuracy | 95% range |
| --- | --- | --- | --- |
| With self-correction, as on the site | 152 of 500 | 30.4% | 26.5% to 34.6% |
| Without it | 139 of 500 | 27.8% | 24.1% to 31.9% |

Of the 348 wrong answers, 346 ran and returned the wrong rows. The other 2 were refused or failed. BIRD marks 460 of the 500
questions as challenging.

Questions and databases are by the BIRD team, under
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). They aren't in this repository.
`load.sh` downloads one fixed version of each. `expected.json` holds only a hash of each reference
result, computed on BIRD's own server.

## Run it on GitHub

**Actions → BIRD → Run workflow.** It needs the `GEMINI_API_KEY` secret. Try 20 questions first. The
report appears on the run's page, and the answers are saved as an artifact for 90 days.

- It asks 6 times a minute by default, so 500 questions take about 2 hours. Gemini's limits belong to
  the key's whole Google project, which may also serve the live site.
- If it can't finish (a daily limit, an outage, or almost 6 hours of work), a daily timer continues it
  with the same commit, at 6 requests a minute, for up to a week after it began.
- The timer only looks at the newest run. Starting another run gives up on an unfinished one.
- It never runs on a push.
- **thinking** sets how much Gemini thinks before it writes the SQL. The site uses the default, which is minimal. Each
  request then gets 120 seconds instead of 30. The report shows the level as `thinking_level`.

### With Claude Haiku instead of Gemini

Choose `claude` as the model. It needs an `ANTHROPIC_API_KEY` secret. The tables, the SQL guard, the
second try and the scoring stay the same, so the difference between the two scores is the model. Only
the benchmark can use Claude: [`ClaudeHaiku`](claude.py) isn't part of the site.

- It asks up to 60 times a minute, and the report says what the run cost.
- Its answers are saved under their own name, and it can run next to a Gemini run.
- The timer doesn't continue it. If it stops, start it again.

## Run it yourself

You need Docker, port 5432, and Python with `requirements.txt` installed.

```sh
evaluation/bird/load.sh
export DATABASE_URL=postgresql://schemadrill_readonly:schemadrill@localhost:5432/bird_benchmark
python -m evaluation.bird.run --check          # BIRD's own answers must score 100%. No Gemini.
python -m evaluation.bird.run --questions 20   # Needs GEMINI_API_KEY
THINKING_LEVEL=medium PROVIDER_TIMEOUT_SECONDS=120 \
  python -m evaluation.bird.run --questions 20 --output thinking.jsonl
python -m evaluation.bird.run --questions 20 --model claude --output claude.jsonl   # ANTHROPIC_API_KEY
```

`load.sh` creates its own `bird_benchmark` database and replaces only that one. Results go to
`benchmark-results/bird/results.jsonl`. Run the same command again to continue. The exit code is 0
when every question has an answer, 3 when some are still open, and 4 when the key or the model was
refused.

## How it's scored

| Rule | |
| --- | --- |
| Correct | Both queries return the same set of rows. Row order and repeated rows don't matter, column order does. This is BIRD's own execution accuracy (EX) |
| Wrong | A different result, an SQL error, no usable SQL, or more than 30 seconds in the database |
| Not scored | The model was busy, over its limit or unreachable. The question is asked again. There is no accuracy until every question has an answer |
| Hints | BIRD's hint is put in front of the question, as in BIRD's own prompt |
| Tries | 2 per question, the site's default. `as_on_the_site()` in `run.py` takes this, `top_k` and foreign-key expansion from `QueryRequest`, so the benchmark follows the site |
| Without self-correction | The same run, counting only answers that worked on the first try. The first try is identical either way, so a second run would only add luck |
| Smaller samples | Each database keeps its share, and the same questions are picked every time |

Everything goes through the real pipeline with its normal settings, including the SQL guard. BIRD's
published model scores aren't directly comparable: they show the model example values and a
description for each column.

## What BIRD doesn't test

The table search. All 11 databases are small enough to be shown whole. The largest definitions take
6,400 characters, and the limit is 20,000. Before that limit existed, the search picked 6 tables and
found every needed one for 424 of the 500 questions.

## Updating to another BIRD release

Change the image and revision in `load.sh` and `DATA_SHA256` in `loader.py`. Start BIRD's image, then
rewrite the expected results from it:

```sh
python -m evaluation.bird.run --record-expected postgresql://postgres:PASSWORD@localhost:PORT
```
