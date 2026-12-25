"""Measure SchemaDrill's accuracy on BIRD Mini-Dev, slowly and in as many sittings as it takes.

evaluation/bird/load.sh prepares the database and the question file. See evaluation/bird/README.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg
import sqlglot
from sqlglot import exp

from app.config import Settings, get_settings
from app.db import readonly_connection
from app.llm_client import ModelRoutingState, generate
from app.models import QueryRequest, SqlResponse
from app.pipeline import run_pipeline
from app.reliability import (
    _iter_exception_chain,
    is_invalid_key_error,
    is_retryable_provider_error,
    provider_retry_after,
    provider_status_code,
    retry_after_seconds,
    sanitize_log_detail,
)
from app.sql_guard import _is_cte_reference, default_guard_config, guard_sql
from app.trace import InternalTrace
from evaluation.bird import claude
from evaluation.bird.loader import DATA_SHA256, BirdQuestion, load_questions, pick
from evaluation.bird.score import fingerprint, report, same_result

EXPECTED_PATH = Path(__file__).with_name("expected.json")
# Used when a request is refused without saying how long to wait.
BUSY_WAITS_SECONDS = (60, 120, 240, 480)
# This many questions in a row without an answer means the model is down, not one odd question.
MAX_UNANSWERED_IN_A_ROW = 3

# Requests per minute. Gemini's free limit is low, and may be shared with the live site.
PACE = {"gemini": 6, "claude": 60}

COMPLETE, UNFINISHED, REFUSED = 0, 3, 4

# Everything that can change the score. A run only continues if all of it is the same.
_SETTINGS = (
    "model_name",
    "thinking_level",
    "embedding_model",
    "retrieval_backend",
    "full_schema_retrieval",
    "full_schema_max_chars",
    "enable_fk_expansion",
    "top_k",
    "max_retries",
    "max_result_rows",
    "provider_timeout_seconds",
)


class ModelBusy(Exception):
    """No answer for this question now. It stays open and isn't scored."""


class OutOfQuota(ModelBusy):
    """Every try was refused, or today's allowance is used up. Asking on won't help today."""


class ModelRefused(Exception):
    """A rejected key or an unknown model. Waiting won't help."""


class UnusableAnswer(Exception):
    """The model answered with something the app can't read. A user would get nothing either."""


def _is_busy(error: Exception) -> bool:
    return is_retryable_provider_error(error) or any(
        isinstance(exc, httpx.TransportError) for exc in _iter_exception_chain(error)
    )


def _requested_wait(error: Exception) -> float | None:
    """How long we're asked to wait. Google says it in the error body, Claude in a header."""
    match = re.search(r"retryDelay\W+(\d+(?:\.\d+)?)s", str(error))
    return float(match[1]) if match else retry_after_seconds(provider_retry_after(error))


class PacedModel:
    """Ask a model at a steady pace, and wait when it says no.

    Gemini's limits belong to the Google project, which may also serve the live site's users.
    """

    def __init__(
        self,
        ask: Callable[[list[dict[str, str]]], Any],
        per_minute: float,
        stop_at: float = float("inf"),
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._ask = ask
        self._gap = 60 / per_minute
        self._stop_at = stop_at
        self._clock = clock
        self._sleep = sleep
        self._next_at = clock()
        self.lost_seconds = 0.0
        """Waiting and refused requests. Not part of how long a question takes."""

    def out_of_time(self) -> bool:
        return self._clock() >= self._stop_at

    def _wait_until(self, moment: float) -> None:
        delay = moment - self._clock()
        if delay > 0:
            self._sleep(delay)

    def __call__(self, messages: list[dict[str, str]], **_: Any) -> SqlResponse:
        for busy_wait in (*BUSY_WAITS_SECONDS, None):
            began = self._clock()
            self._wait_until(self._next_at)
            asked_at = self._clock()
            self.lost_seconds += asked_at - began
            self._next_at = asked_at + self._gap
            try:
                return SqlResponse.model_validate(self._ask(messages))
            except Exception as error:
                self.lost_seconds += self._clock() - asked_at
                status = provider_status_code(error)
                if is_invalid_key_error(error) or (
                    status is not None and 400 <= status < 500 and status != 429
                ):
                    raise ModelRefused(sanitize_log_detail(str(error))) from error
                if not _is_busy(error):
                    raise UnusableAnswer(type(error).__name__) from error
                gave_up = OutOfQuota if status == 429 else ModelBusy
                if status == 429 and "PerDay" in str(error):
                    raise OutOfQuota("Today's Gemini allowance is used up") from error
                if busy_wait is None:
                    raise gave_up(sanitize_log_detail(str(error))) from error
                wait = _requested_wait(error) or busy_wait
                retry_at = self._clock() + wait
                if retry_at >= self._stop_at:
                    raise OutOfQuota("No time left in this sitting to wait") from error
                print(
                    f"  The model is busy ({status or 'network'}), waiting {wait:.0f} s", flush=True
                )
                self._next_at = max(self._next_at, retry_at)
        raise AssertionError("unreachable")


def as_on_the_site(settings: Settings) -> Settings:
    """The settings POST /query uses when a request doesn't choose its own."""
    site = QueryRequest(question="?", db="any")
    return settings.model_copy(
        update={
            "top_k": site.top_k,
            "enable_fk_expansion": site.fk_expansion,
            "max_retries": 1 + site.max_retries,  # Here it counts the first try too.
            "disable_self_correction": False,
        }
    )


def ask_gemini(messages: list[dict[str, str]]) -> SqlResponse:
    """One request. PacedModel does the retrying, so that retries keep the pace too."""
    routing = ModelRoutingState(
        model_name=get_settings().model_name, provider_max_attempts=1, max_total_provider_calls=1
    )
    return generate(messages, routing=routing)


def with_schema(sql: str, schema: str) -> tuple[str, set[str]]:
    """Put the schema in front of each table name, and return the tables used."""
    statement = sqlglot.parse_one(sql, read="postgres")
    tables = [table for table in statement.find_all(exp.Table) if not _is_cte_reference(table)]
    for table in tables:
        table.set("db", exp.to_identifier(schema))
    return statement.sql(dialect="postgres"), {table.name.lower() for table in tables}


def _fetch(sql: str) -> list[tuple[Any, ...]]:
    with readonly_connection() as connection:
        return connection.execute(sql).fetchall()


def answer(question: BirdQuestion, model: PacedModel, settings: Settings) -> dict[str, Any]:
    """Ask one question through the real pipeline and score the SQL it ends up with."""
    gold_sql, needed = with_schema(question.gold_sql, question.db)
    # First, so that a broken database stops the run instead of looking like wrong answers.
    gold = _fetch(gold_sql)
    trace = InternalTrace(db=question.db)
    lost_before = model.lost_seconds
    started = time.perf_counter()
    sql = error = None
    correct = False
    try:
        result = run_pipeline(
            question.prompt, question.db, settings=settings, generate_sql=model, trace=trace
        )
    except (ModelBusy, ModelRefused, psycopg.Error):
        raise
    except UnusableAnswer as unusable:
        cause, error = "no_sql", str(unusable)
    except Exception as failure:
        cause, error = "app_error", type(failure).__name__
    else:
        sql, error = result.sql, sanitize_log_detail(result.reason)
        cause = "sql_error" if sql else "no_sql"
        if result.status == "success":
            cause = "wrong_result"
            try:
                correct = same_result(gold, _fetch(sql or ""))
            except psycopg.OperationalError as failure:
                if not isinstance(failure, psycopg.errors.QueryCanceled):
                    raise
                cause, error = "sql_error", "QueryCanceled"
    seconds = time.perf_counter() - started - (model.lost_seconds - lost_before)
    missing = needed - {name.lower() for name in trace.retrieved_tables}
    if missing:
        cause = "table_not_found"
    return {
        "id": question.id,
        "db": question.db,
        "difficulty": question.difficulty,
        "correct": correct,
        "cause": None if correct else cause,
        "attempts": max(1, trace.attempts),
        "seconds": round(seconds, 3),
        "sql": sql,
        "error": error,
    }


def check(questions: list[BirdQuestion], expected: dict[str, str]) -> list[str]:
    """Run BIRD's own answers as if the model had written them. Returns what went wrong."""

    def problem(question: BirdQuestion) -> str | None:
        name = f"question {question.id} ({question.db})"
        sql, tables = with_schema(question.gold_sql, question.db)
        try:
            gold = _fetch(sql)
            if fingerprint(gold) != expected.get(str(question.id)):
                return f"{name}: the result differs from BIRD's own server"
            allowed = {f"{question.db}.{table}" for table in tables}
            guarded = guard_sql(sql, allowed, default_guard_config(get_settings().max_result_rows))
            if not guarded.allowed:
                return f"{name}: the SQL guard refuses it: {guarded.rejection_reason}"
            if not same_result(gold, _fetch(guarded.sql or "")):
                return f"{name}: the SQL guard changes the result"
        except psycopg.Error as error:
            return f"{name}: {str(error).splitlines()[0]}"
        return None

    with ThreadPoolExecutor(4) as pool:
        return [found for found in pool.map(problem, questions) if found]


def record_expected(questions: list[BirdQuestion], server_url: str) -> dict[str, str]:
    """Fingerprint each reference result on BIRD's own server, which has one database per name."""
    expected = {}
    for question in questions:
        with psycopg.connect(f"{server_url.rstrip('/')}/{question.db}") as connection:
            rows = connection.execute(question.gold_sql).fetchall()
        expected[str(question.id)] = fingerprint(rows)
    return expected


def _commit() -> str:
    command = ["git", "describe", "--always", "--dirty", "--abbrev=40", "--exclude=*"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip()


def new_header(count: int, settings: Settings) -> dict[str, Any]:
    return {
        "commit": _commit(),
        "questions": count,
        "data_sha256": DATA_SHA256,
        "settings": {name: getattr(settings, name) for name in _SETTINGS},
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def open_results(path: Path, header: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Start a results file, or continue one that was made with exactly the same setup."""
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(header) + "\n", encoding="utf-8")
        return header, []
    lines = []
    for line in path.read_text(encoding="utf-8").split("\n"):
        try:
            lines.append(json.loads(line))
        except ValueError:  # The last line is cut short if the run was killed while writing it.
            break
    if not lines or "commit" not in lines[0]:
        raise ValueError(f"{path} is not a BIRD results file")
    saved, *records = lines
    changed = [name for name in header if name != "started" and header[name] != saved.get(name)]
    if changed:
        raise ValueError(
            f"{path} was made with a different {', '.join(changed)}, so continuing it would mix "
            "two versions in one score. Use a new file."
        )
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return saved, records


def run(
    questions: Iterable[BirdQuestion],
    path: Path,
    records: list[dict[str, Any]],
    model: PacedModel,
    settings: Settings,
) -> int:
    """Answer every question that has no record yet, saving each one at once."""
    answered = {record["id"] for record in records}
    todo = [question for question in questions if question.id not in answered]
    total = len(todo) + len(records)
    for _sweep in range(2):  # Questions the model was too busy for get a second chance at the end.
        still_open = []
        in_a_row = 0
        for question in todo:
            if model.out_of_time():
                print("Out of time for this sitting", flush=True)
                return UNFINISHED
            try:
                record = answer(question, model, settings)
            except ModelRefused as error:
                print(f"The model refused the request: {error}", flush=True)
                return REFUSED
            except ModelBusy as error:
                print(f"Question {question.id} stays open: {error}", flush=True)
                still_open.append(question)
                in_a_row += 1
                if isinstance(error, OutOfQuota) or in_a_row == MAX_UNANSWERED_IN_A_ROW:
                    return UNFINISHED
                continue
            in_a_row = 0
            records.append(record)
            with path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(record) + "\n")
            outcome = "correct" if record["correct"] else record["cause"]
            print(
                f"[{len(records)}/{total}] question {question.id} ({question.db}): {outcome}, "
                f"{record['attempts']} tries, {record['seconds']:.1f} s",
                flush=True,
            )
        todo = still_open
    return UNFINISHED if todo else COMPLETE


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default="benchmark-results/bird/questions.jsonl")
    parser.add_argument("--output", type=Path, default="benchmark-results/bird/results.jsonl")
    parser.add_argument("--report", type=Path, help="Also write the report to this file")
    parser.add_argument("--questions", type=int, default=500)
    parser.add_argument("--model", choices=PACE, default="gemini", help="The site uses gemini")
    parser.add_argument("--per-minute", type=float, help="Default: 6 for gemini, 60 for claude")
    parser.add_argument("--max-minutes", type=float, default=float("inf"))
    parser.add_argument("--check", action="store_true", help="Only test BIRD's own answers")
    parser.add_argument("--record-expected", metavar="URL", help="Rewrite expected.json")
    args = parser.parse_args()
    per_minute = PACE[args.model] if args.per_minute is None else args.per_minute
    if args.questions < 1 or per_minute <= 0:
        parser.error("--questions and --per-minute must be positive")
    claude_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if args.model == "claude" and not claude_key:
        parser.error("--model claude needs ANTHROPIC_API_KEY")

    questions = load_questions(args.data)
    if args.record_expected:
        expected = record_expected(questions, args.record_expected)
        EXPECTED_PATH.write_text(json.dumps(expected, indent=0) + "\n", encoding="utf-8")
        return COMPLETE
    if args.check:
        problems = check(questions, json.loads(EXPECTED_PATH.read_text(encoding="utf-8")))
        print("\n".join(problems[:20]))
        print(f"{len(questions) - len(problems)} of {len(questions)} reference answers are right")
        return 1 if problems else COMPLETE

    from app.embedding import embed_query

    settings = as_on_the_site(get_settings())
    haiku = claude.ClaudeHaiku(claude_key) if args.model == "claude" else None
    if haiku:
        used = {
            "model_name": claude.MODEL,
            "thinking_level": "",  # Only Gemini is told how much to think.
            "provider_timeout_seconds": claude.TIMEOUT_SECONDS,
        }
        settings = settings.model_copy(update=used)
    model = PacedModel(haiku or ask_gemini, per_minute, time.monotonic() + args.max_minutes * 60)
    chosen = pick(questions, args.questions)
    header, records = open_results(args.output, new_header(len(chosen), settings))
    embed_query("warm up")  # Loading the model isn't part of the first question's time.
    status = run(chosen, args.output, records, model, settings)
    text = report(header, records)
    if haiku:
        text += f"\n{haiku.cost()}\n"
    print(text)
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    return status


if __name__ == "__main__":
    sys.exit(main())
