"""Read BIRD Mini-Dev questions and pick a fair sample of them."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

# birdsql/bird_mini_dev at the revision load.sh downloads. Another file is another benchmark.
DATA_SHA256 = "ff8b561724d8e643bc906434e9e612cc43a782a385764f1c288ffe82c73cbc2c"


@dataclass(frozen=True)
class BirdQuestion:
    id: int
    db: str
    question: str
    evidence: str
    gold_sql: str
    difficulty: str

    @property
    def prompt(self) -> str:
        """The question with BIRD's hint in front, as in BIRD's own prompt."""
        return f"{self.evidence}\n{self.question}" if self.evidence else self.question


def load_questions(path: str | Path, sha256: str | None = DATA_SHA256) -> list[BirdQuestion]:
    content = Path(path).read_bytes()
    if sha256 is not None and hashlib.sha256(content).hexdigest() != sha256:
        raise ValueError(f"{path} is not the expected BIRD file. Run evaluation/bird/load.sh.")
    questions = []
    # Split on \n only: a question may contain other characters that splitlines() treats as breaks.
    for number, line in enumerate(content.decode("utf-8").split("\n"), start=1):
        if not line.strip():
            continue
        item = json.loads(line)
        missing = [name for name in ("question_id", "db_id", "question", "SQL") if name not in item]
        if missing:
            raise ValueError(f"BIRD line {number} has no {', '.join(missing)}")
        questions.append(
            BirdQuestion(
                id=item["question_id"],
                db=item["db_id"],
                question=item["question"],
                evidence=item.get("evidence") or "",
                gold_sql=item["SQL"],
                difficulty=item.get("difficulty") or "unknown",
            )
        )
    return questions


def pick(questions: list[BirdQuestion], count: int) -> list[BirdQuestion]:
    """Pick the same questions every time, with each database keeping its share.

    The file is sorted by database, so the first N questions would leave most databases out.
    """
    if count < 1:
        raise ValueError("Pick at least one question")
    if count >= len(questions):
        return list(questions)
    by_db: dict[str, list[BirdQuestion]] = defaultdict(list)
    for question in questions:
        by_db[question.db].append(question)
    shares = {db: count * len(group) / len(questions) for db, group in by_db.items()}
    sizes = {db: int(share) for db, share in shares.items()}
    by_remainder = sorted(shares, key=lambda db: (sizes[db] - shares[db], db))
    for db in by_remainder[: count - sum(sizes.values())]:
        sizes[db] += 1
    chosen = {
        question.id
        for db, group in by_db.items()
        for question in sorted(group, key=lambda q: hashlib.sha256(str(q.id).encode()).digest())[
            : sizes[db]
        ]
    }
    return [question for question in questions if question.id in chosen]
