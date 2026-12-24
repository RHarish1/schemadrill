"""Ask Gemini 41 easier questions about four small databases: Chinook and three made-up ones.

Settings, pace and waiting come from the BIRD run, so both scores describe the same app.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg

from app.config import Settings, get_settings
from app.db import readonly_connection
from app.pipeline import run_pipeline
from evaluation.bird.run import (
    PACE,
    ModelBusy,
    ModelRefused,
    PacedModel,
    as_on_the_site,
    ask_gemini,
)
from evaluation.datasets import DATASET_METADATA, DATASETS, dataset_questions
from evaluation.evaluator import evaluate_sql_pair
from evaluation.live import load_questions

CHINOOK_QUESTIONS = Path(__file__).with_name("chinook") / "questions.json"


def small_questions(dataset: str) -> list[dict[str, Any]]:
    if dataset == "chinook":  # dataset_questions() only has the 5 that every deploy asks.
        return load_questions(str(CHINOOK_QUESTIONS), None, None)
    return dataset_questions(dataset)


def is_right(item: dict[str, Any], model: Callable[..., Any], settings: Settings) -> bool:
    """Ask one question through the real pipeline. An outage is raised, not scored."""
    sql = None
    try:
        result = run_pipeline(item["question"], item["db"], settings=settings, generate_sql=model)
        sql = result.sql if result.status == "success" else None
    except (ModelBusy, ModelRefused, psycopg.Error):
        raise
    except Exception as error:  # A user would get no answer either.
        print(f"  {type(error).__name__}", flush=True)
    scored = evaluate_sql_pair(item["question"], item["gold_sql"], sql, readonly_connection)
    if not scored.gold_executed:
        raise RuntimeError(f"The reference SQL failed: {scored.gold_error}")
    print(f"{'right' if scored.result_match else 'WRONG'}  {item['db']}: {item['question']}")
    if not scored.result_match:
        print(f"  {sql or 'no SQL'}")
    return scored.result_match


def main() -> int:
    settings = as_on_the_site(get_settings())
    model = PacedModel(ask_gemini, PACE["gemini"])
    lines = ["| Database | Right |", "| --- | --- |"]
    try:
        for dataset in DATASETS:
            answers = [is_right(item, model, settings) for item in small_questions(dataset)]
            label = DATASET_METADATA[dataset]["label"]
            lines.append(f"| {label} | {sum(answers)} of {len(answers)} |")
    except (ModelBusy, ModelRefused) as error:
        print(f"No score, because Gemini stopped answering: {error}")
        return 1
    print("\n".join(["", f"Model: {settings.model_name}", "", *lines]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
