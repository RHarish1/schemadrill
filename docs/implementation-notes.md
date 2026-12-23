# SchemaDrill Implementation Notes

> **Historical record.** It describes the early retry, pipeline, evaluation and guard work as it
> happened. For current behaviour see [modules.md](modules.md) and [architecture.md](architecture.md).

This document records the implementation decisions, problems encountered, and validation results from the retry-state, pipeline-stage, and SQL-evaluation work.

## Scope And Sequence

The work was completed in three slices:

1. Retry context handling and retrieval-provider boundary.
2. Pydantic-validated pipeline stages.
3. SQL semantic evaluation and benchmark reporting.

The first two slices were committed separately:

- `54c1105` - `refactor: extract retry state and retrieval boundary`
- `7b5a7f7` - `refactor: split pipeline into validated stages`

The SQL evaluator changes followed in `23349c7`.

## Initial Retry-Loop Finding

The original `app/pipeline.py` created one Gemini `messages` list, passed it to every generation call, and appended feedback after parse and dry-run failures. That was conversational message accumulation, not stateless reconstruction. Attempt 3 therefore contained the schema/question plus all earlier failure messages.

The chosen fix was a Pydantic `RetryState` containing only:

- `question`
- `retrieved_ddl`, retrieved once
- `attempt`
- `last_sql`
- `last_error`

`messages_for_retry()` reconstructs the system and user messages from that state for every attempt. The prior SQL and error are included only as the latest retry context. Tests use a deterministic local token estimate so they do not require an API key.

### Retry Problems And Resolutions

- **State declaration order:** `RetryState` initially referenced `DDLBlock` before it was declared. It was moved below `DDLBlock` so Pydantic can evaluate the annotation.
- **Discarded feedback:** after the refactor, `app/pipeline.py` still called `feedback()` but ignored its return value, so the per-failure templates never reached the model. The tests mocked `feedback` and only checked that it was called. The template text is now stored in `last_error`, replacing the previous value on each attempt, and the tests assert on the retry prompt. The user-facing `reason` stays separate. Benchmark results recorded before this change did not include these templates.
- **Token-test ambiguity:** comparing a pristine attempt with a retry is not meaningful because a retry must contain one latest SQL/error pair. The regression test compares equal-sized latest retry contexts, which detects accumulated history without conflating expected retry context with accumulation.
- **Malformed patching:** an intermediate retrieval edit left the function body and provider declarations nested or mis-indented. The module was corrected and immediately checked with focused tests and Ruff.

## Pipeline Stage Refactor

The original runtime was a plain retry waterfall, with no provider health checks or scoring. `app/pipeline.py` now exposes a common `PipelineStage` protocol:

```text
(state: RetryState) -> RetryState
```

`build_pipeline_stages()` returns the ordered list:

```text
retrieve -> generate -> gate -> execute
```

Each stage boundary calls `RetryState.model_validate()` before and after execution. Generation validates the response through `SqlResponse`; gate validates SQL parsing and PostgreSQL dry-run; execution stores the dataframe in the run context and returns the state.

Typed internal signals distinguish retryable failures (`parse_error`, `dry_run_error`, `row_cap`) from terminal execution/database failures. A retry re-enters the same stage list, while retrieval remains fixed for the whole run, including when the provider returns an empty result.

### Stage-Refactor Problems And Resolutions

- **Accidental nested replacement:** an initial patch inserted the new stage implementation inside the old `run_pipeline()` body, causing `RetryState` to become a local name and producing `UnboundLocalError`. The malformed module was deleted and recreated cleanly, then the five pipeline tests were rerun.
- **Behavior preservation:** the existing parse-error, dry-run-error, retry-budget, row-cap, and terminal-execution tests all remained green after the stage conversion.
- **State ownership:** mutable execution output is kept in a small per-run result context; retry state itself remains the serializable Pydantic contract passed between stages.

## Retrieval Abstraction

`app/retrieval.py` defines a `RetrievalProvider` protocol and a configuration-selected provider registry. `Settings.retrieval_backend` selects the provider for demo data; `pgvector` is the only registered backend. User connections always use `TenantPgVectorRetrievalProvider`.

The embedding model remains configuration-selected through `Settings.embedding_model`; the embedding loader already consumes that setting directly. No ablation behavior was added.

## SQL Evaluation Design

The previous benchmark called successful pipeline execution `execution_accuracy`, which could mark an incorrect query as correct. The new evaluation layer separates:

- `generated_executed` / execution success
- `result_match` / primary semantic correctness
- `ast_match` / secondary sqlglot diagnostic
- row counts and result column names
- gold and generated execution errors

`evaluation/models.py` contains the Pydantic `SQLEvalResult` and `SQLEvalSummary` boundary models. `evaluation/evaluator.py` executes gold and generated SQL independently against the same database and records each outcome. `evaluation/live.py` reports canonical result-set accuracy and keeps `execution_match`/`execution_accuracy` aliases for compatibility; `ast_match` remains a separate diagnostic.

### Result Comparison Semantics

`evaluation/result_compare.py` currently uses these explicit rules:

- column order is significant;
- row order is ignored;
- duplicate rows are preserved with a multiset counter;
- SQL NULL is represented explicitly and is not stringified;
- integer, decimal, and float numeric representations are normalized where their numeric values match;
- byte-like values are compared as bytes;
- empty result sets compare equal when their column metadata also matches.

This avoids the common incorrect `set(rows)` implementation, which loses duplicate multiplicity. The result comparator is isolated so benchmark-specific reference semantics can be swapped or verified without changing pipeline execution.

### Evaluator Problems And Resolutions

- **Legacy benchmark test had no database:** the old unit test mocked the pipeline but not SQL execution. The new evaluator correctly attempted both database queries and exposed a connection failure, but the test waited for the pool timeout. The test now injects a deterministic evaluator result, keeping it offline while production still executes both statements.
- **Numeric normalization gap:** the first comparator version treated integer and decimal/float values as different. Integers were added to the numeric normalization path and validated with decimal, float, NULL, unordered-row, and duplicate-row cases.
- **AST versus EX:** an executable-but-wrong query is explicitly tested to produce `generated_executed=True` and `execution_match=False`; AST remains independently reported.
- **Model defaults:** mutable list/dict defaults in `SQLEvalSummary` were changed to Pydantic `default_factory` fields.
- **Failure metadata:** benchmark records now retain generated error text and evaluator error categories where available; `--dataset` now controls the summary dataset name.

## Validation

The checks at the end of that work completed successfully:

- `17 passed`
- Ruff: all checks passed
- Black: all files unchanged after formatting

The evaluator tests cover unordered rows, duplicate preservation, NULL values, numeric representations, executable-but-wrong SQL, execution failures, error-category precedence, empty results, AST diagnostics, and benchmark integration.

## Remaining Limitations

- Gold and generated wall-clock SQL execution times are collected. Plan cost, rows scanned, index usage, and other query-plan metrics are not yet collected; the evaluation models remain extensible for those fields.
- pgvector is the only retrieval backend.
- The comparator's unordered/multiset/column-order policy is explicit and tested, but should still be checked against the exact BIRD or Spider reference evaluator before reporting those benchmark numbers as official.
- A first-pass error categorizer now labels common timeout, missing-object, missing-table, missing-column, invalid-function, type, connection, and other execution errors. Driver-specific SQLSTATE mapping remains a future refinement.
- The benchmark's system metrics such as LLM tokens, latency, retries, and retrieval latency remain separate from SQL correctness and are not folded into EX.

## Docker Build Failure And Fix

The first Docker CI attempts failed while pip streamed the large CPU Torch wheel from the PyTorch index. Increasing pip retries and timeouts did not solve the underlying broken connection; the failure moved between Torch and the later requirements install.

The fix was to make dependency installation offline and deterministic:

1. Populate the local `wheels/` cache with `pip download`, including all transitive requirements and the CPU Torch wheel.
2. Stop excluding `wheels/` from the Docker build context.
3. Copy `wheels/` into the image and install with `pip --no-index --find-links=/app/wheels`.
4. Add the same wheel-download step to CI before `docker compose build`, because the cache is intentionally ignored by Git and is generated in fresh CI workspaces.

The `wheels/` cache was later removed. Cloud Build never used it, because `.gcloudignore` excluded the wheels, and installed from the package indexes. The Dockerfile now always does that, and first upgrades pip to a version that resumes a download broken partway (`--resume-retries`), which was the original failure.

The Dockerfile already copied `app/`, `ingest/`, `eval/`, and `scripts/`; this preserved the earlier `ModuleNotFoundError: No module named 'ingest'` fix. Compose still publishes host port 8000. A separate Quarry port conflict was not present during final verification; when another service owns that port, stop that service or change only the host side of the mapping.

Final container verification passed locally:

- offline wheel resolution passed;
- Docker image build passed;
- `python -m eval.benchmark` (now `evaluation.check_database`) passed with the pgvector extension, HNSW index, and Chinook tables detected;
- `import ingest.schema_ingest` passed inside the image;
- the API container reached healthy state and `/health` returned `{"status":"ok"}`.

The five-case packaged Chinook sanity run also returned `execution_accuracy=1.0`, `ast_match_rate=1.0`, and successful execution for both gold and generated SQL when the gold SQL was used as the controlled generated input. This validates the evaluator and database fixture independently of Gemini generation.

## Dataset And CI Split

The dataset-oriented entry point is `python -m evaluation.runner`. Chinook cases live in `evaluation/chinook/cases.json` and remain the fast deterministic regression set. BIRD Mini-Dev is documented under `evaluation/bird/` as an opt-in dataset; its data is not committed. The older `eval/` package has since been merged into `evaluation/`.

Normal CI runs unit/evaluator tests, Docker/pgvector infrastructure checks, and `evaluation.runner --gold-as-generated` for the seeded Chinook cases. That smoke test validates evaluator correctness without requiring Gemini credentials. A live generation benchmark should be run manually or nightly once credentials, model availability, and a regression threshold are configured; BIRD is intentionally not a required push check yet.

## Step 7 SQL Guard

`app/sql_guard.py` is deterministic and has no LLM, embedding, retrieval, or network dependency. It uses only the generated SQL, the PostgreSQL AST, the supplied allowed-table set, and `SQLGuardConfig`.

The guard rejects multiple statements, every non-SELECT top-level statement (allowing `SELECT`, `UNION`, `INTERSECT`, and `EXCEPT`), and any nested mutation, DDL, locking, transaction, or command AST node anywhere in the tree (such as data-modifying CTEs `WITH d AS (DELETE ... RETURNING *) SELECT ...`, `SELECT ... INTO`, `FOR UPDATE`, `MERGE`, `TRUNCATE`, `COPY`, `CALL`, and `SET`). Change scripts are handled separately, for user databases only (see [modules.md](modules.md#sql-guard)). It extracts physical tables recursively through joins, subqueries, CTEs, nested CTEs, EXISTS, IN, and UNION nodes, while excluding CTE aliases themselves. It inspects AST function nodes against a denylist: file and large-object access, `dblink`, `set_config`, sleep and backend control, and functions that run SQL or read tables named in a string, so blocked names in string literals do not trigger false positives.

Safe statements receive an AST-based maximum LIMIT. Existing limits/fetch counts within policy are preserved; excessive or non-literal limits are rejected. Guard output is a Pydantic `SQLGuardResult` containing the transformed SQL, statement type, referenced tables, blocked functions, rejection reason, and limit-injected flag.

The pipeline passes retrieved DDL tables as the default scope and accepts an explicit `allowed_tables` override. Internal rejection details remain available in the structured result, while user-facing authorization failures use `You do not have access to the requested data.` without revealing restricted object names.

The suite in `tests/test_sql_guard.py` (57 cases at v0.8.0) covers statement allowlisting, nested mutation/DDL/locking AST checks, multiple statements, nested authorization bypasses, blocked PostgreSQL capabilities, legitimate queries, literals, LIMIT policy, determinism, and end-to-end authorization-safe responses.
