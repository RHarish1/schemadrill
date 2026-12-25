import json

import httpx
import psycopg
import pytest

from app.config import Settings
from app.models import QueryRequest, QueryResult, SqlResponse
from app.services.models import ModelPlan
from app.services.query import _pipeline_settings
from evaluation.bird import claude
from evaluation.bird import run as bird
from evaluation.bird.loader import BirdQuestion, load_questions, pick
from evaluation.bird.score import confidence_range, fingerprint, report, same_result


def question(number, db="shop", **changes):
    values = {
        "id": number,
        "db": db,
        "question": f"Question {number}?",
        "evidence": "",
        "gold_sql": "SELECT count(*) FROM orders",
        "difficulty": "simple",
    }
    return BirdQuestion(**(values | changes))


def record(number, correct=True, attempts=1, cause=None, seconds=2.0):
    return {
        "id": number,
        "db": "shop",
        "difficulty": "simple",
        "correct": correct,
        "cause": cause,
        "attempts": attempts,
        "seconds": seconds,
        "sql": "SELECT 1",
        "error": None,
    }


def header(count):
    return bird.new_header(count, Settings(_env_file=None))


# Loading and picking


def write_questions(tmp_path, *items):
    path = tmp_path / "questions.jsonl"
    path.write_text("".join(json.dumps(item) + "\n" for item in items), encoding="utf-8")
    return path


ITEM = {"question_id": 7, "db_id": "shop", "question": "How many?", "SQL": "SELECT 1"}


def test_the_hint_goes_in_front_of_the_question(tmp_path):
    path = write_questions(tmp_path, ITEM | {"evidence": "Count orders."}, ITEM | {"evidence": ""})
    with_hint, without = load_questions(path, sha256=None)
    assert with_hint.prompt == "Count orders.\nHow many?"
    assert without.prompt == "How many?"


def test_another_question_file_is_refused(tmp_path):
    with pytest.raises(ValueError, match="not the expected BIRD file"):
        load_questions(write_questions(tmp_path, ITEM))


def test_an_incomplete_question_is_refused(tmp_path):
    path = write_questions(tmp_path, {"question_id": 1, "db_id": "shop", "question": "How many?"})
    with pytest.raises(ValueError, match="line 1 has no SQL"):
        load_questions(path, sha256=None)


def test_a_sample_keeps_each_databases_share_and_never_changes():
    questions = [question(n, "big") for n in range(80)] + [
        question(n, "small") for n in range(80, 100)
    ]
    sample = pick(questions, 10)
    assert [item.db for item in sample].count("big") == 8
    assert [item.db for item in sample].count("small") == 2
    assert pick(questions, 10) == sample
    assert [item.id for item in sample] != list(range(10))
    for count in range(1, 101):
        assert len(pick(questions, count)) == count
    assert pick(questions, 500) == questions


# Scoring


@pytest.mark.parametrize(
    ("generated", "same"),
    [
        ([(1, "a"), (2, "b")], True),
        ([(2, "b"), (1, "a")], True),
        ([(1, "a"), (2, "b"), (2, "b")], True),
        ([(1.0, "a"), (2, "b")], True),
        ([("a", 1), ("b", 2)], False),
        ([(1, "a")], False),
        ([(1,), (2,)], False),
        ([], False),
        ([(["an", "array"],)], False),
    ],
)
def test_results_are_compared_by_birds_rule(generated, same):
    assert same_result([(1, "a"), (2, "b")], generated) is same


def test_two_empty_results_are_the_same():
    assert same_result([], [])


def test_a_fingerprint_ignores_what_the_score_ignores():
    rows = [(1, 0.1 + 0.2), (2, None)]
    assert fingerprint(rows) == fingerprint([(2, None), (1, 0.3), (1, 0.3)])
    assert fingerprint(rows) != fingerprint([(1, 0.31), (2, None)])
    assert fingerprint([("1",)]) != fingerprint([(1,)])


def test_confidence_range_matches_published_values():
    assert confidence_range(19, 23) == pytest.approx((0.6286, 0.9302), abs=0.0005)
    assert confidence_range(250, 500) == pytest.approx((0.4563, 0.5437), abs=0.0005)
    assert confidence_range(0, 20)[0] == 0
    assert confidence_range(20, 20)[1] == 1


def test_the_report_separates_first_tries_from_rescued_answers():
    records = [
        record(1),
        record(2, attempts=2),
        record(3, correct=False, attempts=3, cause="sql_error"),
        record(4, correct=False, cause="table_not_found"),
    ]
    text = report(header(4), records)
    assert "| **With self-correction** (the site's setting) | **50.0%** (2 of 4)" in text
    assert "| Without self-correction | **25.0%** (1 of 4)" in text
    assert "| Rescued by self-correction | **25.0%** (1 of 4)" in text
    assert "2 questions needed more than one try" in text
    assert "| The table search missed a table the reference answer uses | 1 |" in text


def test_an_unfinished_run_has_no_accuracy():
    text = report(header(500), [record(number) for number in range(430)])
    assert "Incomplete: 430 of 500" in text
    assert "%" not in text


# The pace


class Clock:
    """Time that only passes when somebody sleeps or asks."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ProviderError(Exception):
    def __init__(self, status, message="busy"):
        super().__init__(message)
        self.status_code = status


OUT_OF_DAILY_QUOTA = ProviderError(429, "quotaId: GenerateRequestsPerDayPerProjectPerModel")


def paced(*outcomes, clock=None, per_minute=6, stop_at=float("inf"), takes=2):
    """A PacedModel whose requests take `takes` seconds and end as listed, then succeed."""
    clock = clock or Clock()
    asked_at = []
    remaining = list(outcomes)

    def ask(messages):
        asked_at.append(clock.now)
        clock.now += takes
        outcome = remaining.pop(0) if remaining else None
        if isinstance(outcome, Exception):
            raise outcome
        return outcome or {"sql": "SELECT 1"}

    gemini = bird.PacedModel(ask, per_minute, stop_at, clock=clock, sleep=clock.sleep)
    return gemini, asked_at


def test_requests_keep_their_distance():
    gemini, asked_at = paced()
    for _ in range(4):
        gemini([])
    assert asked_at == [0, 10, 20, 30]
    assert gemini.lost_seconds == 24  # 3 waits of 8 seconds. The answers themselves don't count.


def test_a_slow_answer_needs_no_extra_wait():
    gemini, asked_at = paced(takes=15)
    gemini([])
    gemini([])
    assert asked_at == [0, 15]
    assert gemini.lost_seconds == 0


def test_a_busy_gemini_gets_longer_and_longer_breaks():
    gemini, asked_at = paced(*[ProviderError(503)] * 4)
    assert gemini([]).sql == "SELECT 1"
    assert asked_at == [0, 62, 184, 426, 908]
    assert gemini.lost_seconds == 908


def test_googles_requested_wait_is_respected():
    error = ProviderError(429, "{'@type': 'RetryInfo', 'retryDelay': '37s'}")
    gemini, asked_at = paced(error)
    gemini([])
    assert asked_at == [0, 39]


def test_a_short_requested_wait_never_beats_the_pace():
    gemini, asked_at = paced(ProviderError(429, "retryDelay: '1s'"))
    gemini([])
    assert asked_at == [0, 10]


def test_an_empty_daily_allowance_is_not_waited_for():
    gemini, asked_at = paced(OUT_OF_DAILY_QUOTA)
    with pytest.raises(bird.OutOfQuota):
        gemini([])
    assert asked_at == [0]


def test_no_wait_goes_past_the_end_of_the_sitting():
    clock = Clock()
    gemini, _ = paced(ProviderError(503), clock=clock, stop_at=50)
    with pytest.raises(bird.OutOfQuota):
        gemini([])
    assert clock.now == 2


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (ProviderError(503), bird.ModelBusy),
        (httpx.ReadTimeout("slow"), bird.ModelBusy),
        (ConnectionResetError(), bird.ModelBusy),
        (ProviderError(429), bird.OutOfQuota),
        (ProviderError(400, "API key not valid"), bird.ModelRefused),
        (ProviderError(403), bird.ModelRefused),
        (ProviderError(404, "no such model"), bird.ModelRefused),
        (ValueError("not a function call"), bird.UnusableAnswer),
    ],
)
def test_each_failure_is_treated_as_what_it_is(error, raised):
    gemini, _ = paced(*[error] * 5)
    with pytest.raises(raised) as caught:
        gemini([])
    assert type(caught.value) is raised


# Running and continuing


@pytest.fixture
def gold(monkeypatch):
    """A database where every query returns one row, unless a test says otherwise."""
    results = {}

    def fetch(sql):
        outcome = results.get(sql, [(1,)])
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(bird, "_fetch", fetch)
    return results


@pytest.fixture
def pipeline(monkeypatch):
    """The pipeline reduced to one Gemini request, with the tables it found."""
    state = {"tables": ["orders"], "attempts": 1, "status": "success"}

    def fake(prompt, db, *, settings, generate_sql, trace):
        trace.retrieved_tables = state["tables"]
        trace.attempts = state["attempts"]
        sql = generate_sql([{"role": "user", "content": prompt}]).sql
        if "raises" in state:
            raise state["raises"]
        return QueryResult(status=state["status"], sql=sql or None, attempts=state["attempts"])

    monkeypatch.setattr(bird, "run_pipeline", fake)
    return state


def run(tmp_path, count, *outcomes, **options):
    questions = [question(number) for number in range(count)]
    path = tmp_path / "results.jsonl"
    _, records = bird.open_results(path, header(count))
    gemini, asked_at = paced(*outcomes, **options)
    status = bird.run(questions, path, records, gemini, Settings(_env_file=None))
    saved = [json.loads(line) for line in path.read_text().splitlines()][1:]
    return status, saved, asked_at


def test_a_finished_run_saves_every_answer(tmp_path, gold, pipeline):
    status, saved, _ = run(tmp_path, 3)
    assert status == bird.COMPLETE
    assert [item["id"] for item in saved] == [0, 1, 2]
    assert all(item["correct"] and item["cause"] is None for item in saved)
    assert all(item["seconds"] < 1 for item in saved)


def test_saved_answers_dont_contain_birds_data(tmp_path, gold, pipeline):
    run(tmp_path, 1)
    text = (tmp_path / "results.jsonl").read_text()
    assert "Question 0?" not in text
    assert "count(*)" not in text.lower()


@pytest.mark.parametrize(
    ("changes", "result", "cause"),
    [
        ({}, [(2,)], "wrong_result"),
        ({}, psycopg.errors.QueryCanceled("statement timeout"), "sql_error"),
        ({"status": "failed"}, [(1,)], "sql_error"),
        ({"tables": ["customers"]}, [(2,)], "table_not_found"),
        ({"raises": KeyError("bug")}, [(1,)], "app_error"),
    ],
)
def test_a_wrong_answer_says_why(tmp_path, gold, pipeline, changes, result, cause):
    pipeline.update(changes)
    gold["SELECT 1"] = result
    status, saved, _ = run(tmp_path, 1)
    assert status == bird.COMPLETE
    assert (saved[0]["correct"], saved[0]["cause"]) == (False, cause)


def test_an_unusable_answer_counts_as_wrong(tmp_path, gold, pipeline):
    status, saved, _ = run(tmp_path, 2, ValueError("not a function call"))
    assert status == bird.COMPLETE
    assert (saved[0]["correct"], saved[0]["cause"]) == (False, "no_sql")
    assert saved[1]["correct"]


def test_a_broken_database_stops_the_run_instead_of_counting_as_wrong(tmp_path, gold, pipeline):
    gold["SELECT 1"] = psycopg.OperationalError("connection refused")
    with pytest.raises(psycopg.OperationalError):
        run(tmp_path, 1)
    pipeline["raises"] = psycopg.OperationalError("connection refused")
    with pytest.raises(psycopg.OperationalError):
        run(tmp_path, 1)


def test_a_question_gemini_was_too_busy_for_is_asked_again_at_the_end(tmp_path, gold, pipeline):
    status, saved, _ = run(tmp_path, 3, *[ProviderError(503)] * 5)
    assert status == bird.COMPLETE
    assert [item["id"] for item in saved] == [1, 2, 0]


def test_a_run_stops_when_gemini_is_down(tmp_path, gold, pipeline):
    status, saved, asked_at = run(tmp_path, 10, *[ProviderError(503)] * 100)
    assert (status, saved) == (bird.UNFINISHED, [])
    assert len(asked_at) == 15


def test_an_unfinished_run_only_asks_what_is_missing(tmp_path, gold, pipeline):
    status, saved, _ = run(tmp_path, 5, None, None, OUT_OF_DAILY_QUOTA)
    assert status == bird.UNFINISHED
    assert [item["id"] for item in saved] == [0, 1]
    status, saved, asked_at = run(tmp_path, 5)
    assert status == bird.COMPLETE
    assert [item["id"] for item in saved] == [0, 1, 2, 3, 4]
    assert len(asked_at) == 3


def test_a_run_stops_when_its_time_is_up(tmp_path, gold, pipeline):
    status, saved, _ = run(tmp_path, 10, stop_at=25)
    assert status == bird.UNFINISHED
    assert len(saved) == 4  # The fourth began before the time was up, so it's finished first.


def test_a_rejected_key_stops_the_run_at_once(tmp_path, gold, pipeline):
    status, saved, asked_at = run(tmp_path, 5, ProviderError(400, "API key not valid"))
    assert (status, saved, len(asked_at)) == (bird.REFUSED, [], 1)


def test_a_line_cut_short_by_a_crash_is_asked_again(tmp_path, gold, pipeline):
    run(tmp_path, 3, None, None, OUT_OF_DAILY_QUOTA)
    path = tmp_path / "results.jsonl"
    path.write_text(path.read_text()[:-20])
    status, saved, asked_at = run(tmp_path, 3)
    assert status == bird.COMPLETE
    assert [item["id"] for item in saved] == [0, 1, 2]
    assert len(asked_at) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"commit": "another"},
        {"questions": 9},
        {"data_sha256": "another"},
        {"settings": {"top_k": 10}},
        {"settings": header(3)["settings"] | {"thinking_level": "medium"}},
    ],
)
def test_two_versions_are_never_mixed(tmp_path, change):
    path = tmp_path / "results.jsonl"
    bird.open_results(path, header(3))
    with pytest.raises(ValueError, match=f"different {next(iter(change))}"):
        bird.open_results(path, header(3) | change)


def test_continuing_keeps_the_first_start_time(tmp_path):
    path = tmp_path / "results.jsonl"
    bird.open_results(path, header(3) | {"started": "2026-01-01T00:00:00+00:00"})
    saved, _ = bird.open_results(path, header(3))
    assert saved["started"] == "2026-01-01T00:00:00+00:00"


# The same settings as the site


def test_bird_uses_the_same_settings_as_a_plain_request_to_the_site():
    settings = Settings(
        _env_file=None,
        top_k=3,
        max_retries=9,
        enable_fk_expansion=True,
        disable_self_correction=True,
    )
    request = QueryRequest(question="How many?", db="shop")
    plan = ModelPlan(settings.model_name, None, request.max_retries, provider_max_attempts=1)
    assert bird.as_on_the_site(settings) == _pipeline_settings(settings, request, plan)


# Checking BIRD's own answers


def test_the_schema_is_added_to_tables_but_not_to_ctes():
    sql, tables = bird.with_schema(
        'WITH o AS (SELECT * FROM "Orders") SELECT * FROM o JOIN users AS u ON u.id = o.id', "shop"
    )
    assert 'FROM shop."Orders"' in sql
    assert "FROM o JOIN shop.users AS u" in sql
    assert tables == {"orders", "users"}


def test_the_check_finds_a_wrong_copy(gold):
    questions = [question(1), question(2, gold_sql="SELECT id FROM orders")]
    right = fingerprint([(1,)])
    assert bird.check(questions, {"1": right, "2": right}) == []
    assert "question 2 (shop)" in bird.check(questions, {"1": right, "2": "other"})[0]
    assert len(bird.check(questions, {})) == 2


def test_the_check_reports_a_missing_table(gold):
    sql, _ = bird.with_schema("SELECT count(*) FROM orders", "shop")
    gold[sql] = psycopg.errors.UndefinedTable('relation "shop.orders" does not exist')
    assert "does not exist" in bird.check([question(1)], {"1": fingerprint([(1,)])})[0]


def test_every_question_has_an_expected_result():
    expected = json.loads(bird.EXPECTED_PATH.read_text())
    assert list(expected) == [str(number) for number in range(500)]


# Claude Haiku in Gemini's place

MESSAGES = [{"role": "system", "content": "Write SQL."}, {"role": "user", "content": "How many?"}]


def haiku(*responses):
    """A ClaudeHaiku with a stand-in for Claude's server, and the requests it received."""
    requests = []
    remaining = list(responses)

    def reply(request):
        requests.append(request)
        return remaining.pop(0) if remaining else claude_says('{"sql": "SELECT 1"}')

    return claude.ClaudeHaiku("test-key", httpx.MockTransport(reply)), requests


def claude_says(text, stop_reason="end_turn"):
    body = {
        "stop_reason": stop_reason,
        "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}],
        "usage": {"input_tokens": 1_000_000, "output_tokens": 200_000},
    }
    return httpx.Response(200, json=body)


def claude_refuses(status, message, **headers):
    return httpx.Response(status, json={"error": {"message": message}}, headers=headers)


def paced_haiku(*responses):
    ask, requests = haiku(*responses)
    clock = Clock()
    return bird.PacedModel(ask, 60, clock=clock, sleep=clock.sleep), requests, clock


def test_claude_gets_the_same_prompt_and_its_thinking_is_skipped():
    ask, requests = haiku(claude_says('{"sql": "SELECT 2", "intent": "read", "message": null}'))
    assert ask(MESSAGES).sql == "SELECT 2"
    sent = json.loads(requests[0].content)
    assert requests[0].headers["x-api-key"] == "test-key"
    assert (sent["model"], sent["system"]) == ("claude-haiku-5-5", "Write SQL.")
    assert sent["messages"] == [{"role": "user", "content": "How many?"}]


def test_claude_is_asked_for_exactly_the_fields_the_app_reads():
    schema = SqlResponse.model_json_schema()["properties"]
    assert list(claude.ANSWER_SCHEMA["properties"]) == claude.ANSWER_SCHEMA["required"]
    assert set(claude.ANSWER_SCHEMA["properties"]) == set(schema)
    assert claude.ANSWER_SCHEMA["properties"]["intent"]["enum"] == schema["intent"]["enum"]


def test_the_cost_adds_up_over_a_sitting():
    ask, _ = haiku()
    ask(MESSAGES)
    ask(MESSAGES)
    assert "2,000,000 input and 400,000 output tokens, about $0.40" in ask.cost()


def test_a_busy_claude_is_waited_for_as_long_as_it_asks():
    model, requests, clock = paced_haiku(
        claude_refuses(429, "rate limit", **{"retry-after": "7"}), claude_refuses(529, "overloaded")
    )
    assert model(MESSAGES).sql == "SELECT 1"
    assert (len(requests), clock.now) == (3, 7 + 120)


@pytest.mark.parametrize(
    ("response", "raised", "message"),
    [
        (claude_refuses(401, "invalid x-api-key"), bird.ModelRefused, "401: invalid x-api-key"),
        (claude_refuses(400, "credit balance"), bird.ModelRefused, "400: credit balance"),
        (claude_says('{"sql": "SEL', "max_tokens"), bird.UnusableAnswer, "StoppedEarly"),
        (claude_says("", "refusal"), bird.UnusableAnswer, "StoppedEarly"),
        (claude_says("no JSON"), bird.UnusableAnswer, "ValidationError"),
    ],
)
def test_what_claude_cannot_answer_is_treated_as_what_it_is(response, raised, message):
    model, requests, _ = paced_haiku(response)
    with pytest.raises(raised, match=message):
        model(MESSAGES)
    assert len(requests) == 1


def test_an_error_page_from_something_in_between_is_a_busy_claude():
    model, requests, _ = paced_haiku(*[httpx.Response(502, text="<html>")] * 5)
    with pytest.raises(bird.ModelBusy):
        model(MESSAGES)
    assert len(requests) == 5


def test_claude_needs_its_own_key(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["run", "--model", "claude"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    with pytest.raises(SystemExit):
        bird.main()
    assert "needs ANTHROPIC_API_KEY" in capsys.readouterr().err
