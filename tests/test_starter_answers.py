"""
The four starter answers have to be readable on a phone.

The wide answers carry a markdown table. At 390px that table is drawn in a
296px chat bubble and every column collapses to forty or fifty pixels, which
broke "Booked" into "Bo ost". The narrow answers stack the same numbers as
labelled lines instead. These tests hold both shapes to the same figures, so a
phone loses the columns and none of the content.
"""
from __future__ import annotations

import pathlib
import re

import pytest

from app import starter_answer
from db.init_duckdb import DEFAULT_DATA_DIR, build_database

QUESTIONS = {
    "channels": "Which marketing channel actually drove repeat clients and retail sales "
                "(not just R199 promo clicks)?",
    "dropoffs": "How many WhatsApp & Instagram DM inquiries never converted into a paid "
                "booking by branch?",
    "margin": "Compare net margin after consumables for Promos vs. Packages across "
              "Sandton, Bryanston, and Centurion.",
}

MONEY = re.compile(r"R[ \u00a0](?:\d|[ \u00a0])*\d")


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    path = tmp_path_factory.mktemp("starter") / "medspa.duckdb"
    build_database(path, DEFAULT_DATA_DIR)
    return path


def wide(db, key):
    return starter_answer(db, QUESTIONS[key], narrow=False)


def narrow(db, key):
    return starter_answer(db, QUESTIONS[key], narrow=True)


@pytest.mark.parametrize("key", list(QUESTIONS))
def test_the_wide_answer_still_has_its_table(db, key):
    text = wide(db, key)
    assert "|---" in text
    assert any(line.startswith("| ") for line in text.splitlines())


@pytest.mark.parametrize("key", list(QUESTIONS))
def test_the_phone_answer_has_no_table(db, key):
    text = narrow(db, key)
    assert "|---" not in text
    assert not any(line.startswith("|") for line in text.splitlines()), (
        "a pipe table would be squeezed to forty-pixel columns at 390px"
    )


@pytest.mark.parametrize("key", list(QUESTIONS))
def test_the_phone_answer_keeps_every_figure(db, key):
    """Same money, same percentages: only the shape changes."""
    wide_text, narrow_text = wide(db, key), narrow(db, key)
    def figures(text):
        return sorted(f.replace("\u00a0", " ") for f in MONEY.findall(text))

    assert figures(wide_text) == figures(narrow_text)
    wide_pct = re.findall(r"\d+\.\d%", wide_text)
    narrow_pct = re.findall(r"\d+\.\d%", narrow_text)
    assert sorted(wide_pct) == sorted(narrow_pct)


@pytest.mark.parametrize("key", list(QUESTIONS))
def test_the_phone_answer_labels_every_row(db, key):
    text = narrow(db, key)
    assert text.count("\n- ") >= 6, "each row should carry its labelled figures"
    for label in ("Enquiries", "Booked") if key == "channels" else ("Never booked",) if key == "dropoffs" else ("Bookings",):
        assert f"- {label}: " in text


@pytest.mark.parametrize("key", list(QUESTIONS))
def test_the_phone_answer_keeps_the_monday_action(db, key):
    assert "Monday:" in narrow(db, key)


def test_the_phone_answer_names_every_channel_and_branch(db):
    channels = narrow(db, "channels")
    for name in ("Google Search", "Referral", "Instagram Ads", "TikTok", "Fresha Boost"):
        assert f"**{name}**" in channels
    dropoffs = narrow(db, "dropoffs")
    for name in ("Sandton", "Bryanston", "Centurion"):
        assert f"**{name}**" in dropoffs
    margin = narrow(db, "margin")
    for name in ("Sandton - Promo", "Bryanston - Package", "Centurion - Promo"):
        assert f"**{name}**" in margin


def test_the_phone_answer_is_plain_markdown_lines(db):
    """No HTML and no table syntax: Panel renders this as a Markdown bubble."""
    for key in QUESTIONS:
        text = narrow(db, key)
        assert "<table" not in text and "<td" not in text
        assert text.startswith("**")
