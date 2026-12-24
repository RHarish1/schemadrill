from types import SimpleNamespace

import pytest

from app.config import Settings
from evaluation import small
from evaluation.bird.run import ModelBusy
from evaluation.datasets import DATASETS

ITEM = {"db": "chinook", "question": "How many artists?", "gold_sql": "SELECT 1"}


@pytest.fixture
def answer(monkeypatch):
    """Score ITEM with a pipeline that returns or raises the given outcome."""

    def score(outcome, *, gold_executed=True):
        def pipeline(*args, **kwargs):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def evaluate(question_id, gold_sql, generated_sql, connection_factory):
            return SimpleNamespace(
                gold_executed=gold_executed, gold_error=None, result_match=generated_sql == gold_sql
            )

        monkeypatch.setattr(small, "run_pipeline", pipeline)
        monkeypatch.setattr(small, "evaluate_sql_pair", evaluate)
        return small.is_right(ITEM, None, Settings(_env_file=None))

    return score


def test_all_41_questions_are_asked():
    counts = {dataset: len(small.small_questions(dataset)) for dataset in DATASETS}

    assert counts == {"chinook": 23, "ecommerce": 6, "organization": 6, "complex_synthetic": 6}


def test_only_a_successful_matching_answer_is_right(answer):
    assert answer(SimpleNamespace(status="success", sql="SELECT 1"))
    assert not answer(SimpleNamespace(status="success", sql="SELECT 2"))
    assert not answer(SimpleNamespace(status="failed", sql="SELECT 1"))
    assert not answer(ValueError("the app crashed"))


def test_an_outage_is_not_a_wrong_answer(answer):
    with pytest.raises(ModelBusy):
        answer(ModelBusy("503"))


def test_a_broken_reference_stops_the_run(answer):
    with pytest.raises(RuntimeError, match="reference SQL failed"):
        answer(SimpleNamespace(status="success", sql="SELECT 1"), gold_executed=False)
