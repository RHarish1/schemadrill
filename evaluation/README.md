# Measuring accuracy

An answer is right when its rows match the rows of the reference SQL.
[`compare_result_sets()`](result_compare.py) ignores the order of rows. It counts repeated rows, and the order of columns
matters. "It ran without an error" is reported separately, because a wrong answer often runs fine.

| What | Questions | Needs Gemini | When it runs |
| --- | --- | --- | --- |
| Evaluator check: the reference answers against themselves | 5, and 18 more on the other demo datasets | No | Every push |
| Deploy check: [`cases.json`](chinook/cases.json) | 5 | Yes | Every deploy. One wrong answer stops it |
| Small benchmark: Chinook and three made-up databases | 41 | Yes | By hand |
| [BIRD Mini-Dev](bird/README.md) | 500 | Yes | By hand, on GitHub |

Only BIRD says much about accuracy. The others are small, and about tables made for this project.

## Run it

All of these run inside the app's container, after [setting it up](../docs/running.md) and
[loading the demo data](../docs/running.md#demo-data).

Check the evaluator, without Gemini:

```sh
docker compose run --rm app python -m evaluation.runner --gold-as-generated --dataset chinook
```

Ask Gemini the 41 small questions, which takes about 7 minutes:

```sh
docker compose exec app python -m evaluation.small
```

[`small.py`](small.py) uses the same settings and pace as the BIRD run. If Gemini stops answering, there is no score.

Compare with and without a second try, and with and without foreign-key expansion:

```sh
docker compose exec app python -m evaluation.live_matrix \
  --questions evaluation/chinook/questions.json --db chinook --output-dir /tmp/matrix
docker compose cp app:/tmp/matrix ./benchmark-results
```

[`run_benchmark.py`](run_benchmark.py) also measures each stage's time, repeats runs, and can add a run that shows the model every
table (`--matrix --repetitions 3`).

These two use `TOP_K` and `MAX_RETRIES` from the environment, which gives 3 tries by default. The small benchmark and BIRD use the
site's own settings.

## Small benchmark

**40 of 41**, on 24 December 2026, with `gemini-3.1-flash-lite` and commit `0b64fc4`. One run, with the site's settings. No
question needed a second try.

| Database | Tables | First wording | Now |
| --- | --- | --- | --- |
| Chinook | 3 | 19 of 23 | 23 of 23 |
| E-commerce | 6 | 5 of 6 | 5 of 6 |
| Organization | 4 | 6 of 6 | 6 of 6 |
| Complex synthetic | 6 | 4 of 6 | 6 of 6 |

The app didn't get better between the two columns. The questions got clearer. In the first run, on commit `ce66161`, 6 of the 7
misses found the right rows but returned other columns than the reference. "List the artists whose names start with A" expected
the artist's ID too, and didn't say so. I reworded those six and left the reference SQL alone.

The miss that's left is a real mistake. It counts an order as shipped because it has a shipment, though the shipment has no date
yet.

## Old results

These are from earlier versions, with `gemini-3.1-flash-lite`. The prompts have changed since, so they don't describe the code as
it is now. One question is about 4 points on the 23, and 17 on the 6. Most of these differences are too small to mean anything.

| Set | Setup | Right | Ran | Version |
| --- | --- | --- | --- | --- |
| Chinook, 23 | One try | 7 | 11 | `fb28a0e` |
| | One try, foreign keys | 5 | 12 | `fb28a0e` |
| | With retries | 14 | 16 | `fb28a0e` |
| | With retries, foreign keys | 11 | 18 | `fb28a0e` |
| Chinook, 23 | One try | 19 | 23 | `3f168f6` |
| | With retries | 19 | 23 | `3f168f6` |
| E-commerce, 6 | 3 tables | 5 | 5 | `3f168f6` |
| | 3 tables, foreign keys | 6 | 6 | `3f168f6` |

Most of the 4 misses in the later Chinook runs left out a column, such as the album's ID.

## Where is what?

| File | What it does |
| --- | --- |
| [`runner.py`](runner.py) | The check on every push and deploy, with or without Gemini |
| [`small.py`](small.py) | The small benchmark |
| [`live.py`](live.py), [`live_matrix.py`](live_matrix.py) | Runs with Gemini, and the four-way comparison |
| [`evaluator.py`](evaluator.py), [`result_compare.py`](result_compare.py) | Runs both queries and compares them |
| [`run_benchmark.py`](run_benchmark.py), [`benchmark.py`](benchmark.py) | Timed and repeated runs |
| [`datasets.py`](datasets.py) | The demo datasets and their questions |
| [`check_database.py`](check_database.py) | Checks that Postgres, pgvector and Chinook are there. Says nothing about accuracy |
| [`bird/`](bird/README.md) | The BIRD benchmark |
