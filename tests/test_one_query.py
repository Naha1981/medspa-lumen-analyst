"""
The typed-question fallback: one SELECT, one narration, no planner.

Lumen's coordinator needs four or five model calls to answer a typed question
and a free tier can die in the middle of them. This path has to answer with two
calls, refuse anything that is not a single read-only statement, and stay quiet
(None) rather than invent an answer when it cannot.
"""
from __future__ import annotations

import asyncio

import pytest

import app as app_module
from app import BUSY_LINE, one_query_answer, rows_markdown, safe_sql
from db.init_duckdb import DEFAULT_DATA_DIR, build_database


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    path = tmp_path_factory.mktemp("onequery") / "medspa.duckdb"
    build_database(path, DEFAULT_DATA_DIR)
    return path


class FakeLlm:
    """A provider that returns prepared replies in order."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    async def invoke(self, messages, system="", **kwargs):
        self.calls.append((messages, system))
        if not self.replies:
            raise RuntimeError("no reply left")
        return self.replies.pop(0)


def answer(db, llm, question="How many bookings were there in total?"):
    app_module.build_llm = lambda: llm  # type: ignore[assignment]
    try:
        return asyncio.run(one_query_answer(db, question))
    finally:
        app_module.build_llm = _ORIGINAL_BUILD_LLM  # type: ignore[assignment]


_ORIGINAL_BUILD_LLM = app_module.build_llm


# --------------------------------------------------------------------------- #
# what counts as a query
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("reply, expected", [
    ("SELECT 1", "SELECT 1"),
    ("```sql\nSELECT 1\n```", "SELECT 1"),
    ("Here is the query:\nSELECT COUNT(*) FROM appointments_revenue;", "SELECT COUNT(*) FROM appointments_revenue"),
    ("WITH t AS (SELECT 1 AS a) SELECT a FROM t", "WITH t AS (SELECT 1 AS a) SELECT a FROM t"),
])
def test_a_single_select_is_accepted(reply, expected):
    assert safe_sql(reply) == expected


@pytest.mark.parametrize("reply", [
    "",
    "I cannot answer that question.",
    "DROP TABLE appointments_revenue",
    "DELETE FROM inquiries",
    "SELECT 1; DROP TABLE inquiries",
    "CREATE VIEW x AS SELECT 1",
])
def test_anything_but_one_read_only_statement_is_refused(reply):
    assert safe_sql(reply) is None


def test_the_table_is_markdown_and_short():
    table = rows_markdown(["branch", "bookings"], [("Sandton", 120), ("Bryanston", 98)])
    lines = table.splitlines()
    assert lines[0] == "| branch | bookings |"
    assert lines[1] == "|---|---|"
    assert lines[2] == "| Sandton | 120 |"
    assert len(lines) == 4


# --------------------------------------------------------------------------- #
# the answer
# --------------------------------------------------------------------------- #
def test_two_calls_answer_a_typed_question(db):
    llm = FakeLlm(
        "SELECT COUNT(*) AS bookings FROM appointments_revenue",
        "There were 147 bookings in the records. Monday: check the branch split before setting next month's target.",
    )
    text = answer(db, llm)

    assert len(llm.calls) == 2, "the hot path is two model calls, not four or five"
    assert "147 bookings" in text
    assert "| bookings |" in text
    assert "```sql" in text and "COUNT(*)" in text


def test_a_broken_query_gets_one_cheap_retry(db):
    llm = FakeLlm(
        "SELECT total_spend FROM nowhere",                       # no such table
        "SELECT COUNT(*) AS bookings FROM appointments_revenue",  # corrected
        "There were 147 bookings. Monday: check the branch split.",
    )
    text = answer(db, llm)

    assert "147 bookings" in text
    assert len(llm.calls) == 3
    assert "previous attempt failed" in llm.calls[1][1]


def test_a_model_that_will_not_write_a_query_returns_nothing(db):
    llm = FakeLlm("I am not able to help with that.", "Sorry, I cannot write SQL.")
    assert answer(db, llm) is None


def test_a_provider_that_fails_returns_nothing_rather_than_raising(db):
    class DeadLlm:
        async def invoke(self, messages, system="", **kwargs):
            raise RuntimeError("Every free provider failed on this question")

    assert answer(db, DeadLlm()) is None


def test_the_busy_line_is_plain_and_points_at_the_buttons():
    assert "busy" in BUSY_LINE.lower()
    assert "four questions above" in BUSY_LINE
    assert "quota" in BUSY_LINE
