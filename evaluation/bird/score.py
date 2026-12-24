"""BIRD's scoring rule, and the report built from a run's records."""

from __future__ import annotations

import hashlib
import statistics
from collections import Counter
from collections.abc import Iterable
from math import sqrt
from typing import Any

CAUSES = {
    "table_not_found": "The table search missed a table the reference answer uses",
    "no_sql": "The model gave no usable SQL",
    "sql_error": "The SQL was refused or failed",
    "wrong_result": "The SQL ran, but the result is wrong",
    "app_error": "The app itself failed",
}


def same_result(gold: list[tuple[Any, ...]], generated: list[tuple[Any, ...]]) -> bool:
    """BIRD's own rule: row order and repeated rows don't matter, column order does."""
    try:
        return set(gold) == set(generated)
    except TypeError:  # Arrays and JSON can't be compared this way. BIRD counts them as wrong.
        return False


def fingerprint(rows: Iterable[tuple[Any, ...]]) -> str:
    """Identify a result the way same_result() compares it, without storing BIRD's data.

    Floats are rounded because the last digits of a sum depend on the order rows are read in.
    """

    def text(value: Any) -> str:
        return f"{value:.6g}" if isinstance(value, float) else repr(value)

    lines = sorted({"|".join(text(value) for value in row) for row in rows})
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]


def confidence_range(successes: int, total: int) -> tuple[float, float]:
    """95% Wilson interval. Unlike the simple formula, it stays inside 0 to 1."""
    if total == 0:
        return 0.0, 1.0
    z = 1.959964
    share = successes / total
    center = (share + z * z / (2 * total)) / (1 + z * z / total)
    margin = (
        z * sqrt(share * (1 - share) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def _score(successes: int, total: int) -> str:
    low, high = confidence_range(successes, total)
    return f"**{successes / total:.1%}** ({successes} of {total}) | {low:.1%} to {high:.1%}"


def _breakdown(title: str, records: list[dict[str, Any]], key: str) -> list[str]:
    totals = Counter(record[key] for record in records)
    correct = Counter(record[key] for record in records if record["correct"])
    rows = [
        f"| {name} | {correct[name]} of {total} | {correct[name] / total:.0%} |"
        for name, total in sorted(totals.items())
    ]
    return ["", f"| {title} | Correct | Accuracy |", "|---|---|---|", *rows]


def report(header: dict[str, Any], records: list[dict[str, Any]]) -> str:
    """Describe a run in Markdown. An unfinished run gets no accuracy, so nobody can quote one."""
    settings = header["settings"]
    lines = ["# BIRD Mini-Dev (PostgreSQL)", ""]
    total = header["questions"]
    if len(records) < total:
        lines += [
            f"**Incomplete: {len(records)} of {total} questions answered.** "
            "There is no accuracy until every question has an answer."
        ]
    else:
        correct = [record for record in records if record["correct"]]
        first_try = sum(record["attempts"] == 1 for record in correct)
        retried = sum(record["attempts"] > 1 for record in records)
        rescued = len(correct) - first_try
        seconds = sorted(record["seconds"] for record in records)
        slowest = seconds[min(len(seconds) - 1, int(len(seconds) * 0.95))]
        lines += [
            "| | Execution accuracy | 95% range |",
            "|---|---|---|",
            f"| **With self-correction** (the site's setting) | {_score(len(correct), total)} |",
            f"| Without self-correction | {_score(first_try, total)} |",
            f"| Rescued by self-correction | {_score(rescued, total)} |",
            "",
            f"{retried} questions needed more than one try. "
            f"A question took {statistics.median(seconds):.1f} s (median), "
            f"and the slowest 5% took {slowest:.1f} s or more. Waiting for the model's limits "
            "is left out.",
        ]
        causes = Counter(record["cause"] for record in records if not record["correct"])
        if causes:
            lines += ["", "| Why answers were wrong | Questions |", "|---|---|"]
            lines += [f"| {CAUSES[cause]} | {count} |" for cause, count in causes.most_common()]
        lines += _breakdown("Database", records, "db")
        lines += _breakdown("Difficulty", records, "difficulty")
    lines += [
        "",
        f"Commit `{header['commit']}`, model `{settings['model_name']}`, "
        f"started {header['started']}. Settings: "
        + ", ".join(f"`{name}={value}`" for name, value in sorted(settings.items()))
        + ".",
        "",
        "Questions and databases: BIRD Mini-Dev by the BIRD team (CC BY-SA 4.0), "
        f"file `{header['data_sha256'][:12]}`.",
    ]
    return "\n".join(lines) + "\n"
