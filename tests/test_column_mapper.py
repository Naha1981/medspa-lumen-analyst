"""
The column mapper has to survive a real clinic export.

These tests feed it files it was not written against: semicolon separators,
preamble rows, ``DD/MM/YYYY`` dates, ``R 1 250,00`` money, different column
names for the same thing, and columns it has never seen. Nothing may crash, and
the totals must survive the round trip.

Run: pytest tests/test_column_mapper.py -v
"""
from __future__ import annotations

import datetime as dt
import pathlib

import duckdb
import pandas as pd
import pytest

from db.init_duckdb import build_database, connect_read_only
from etl.column_mapper import (
    map_csv, map_dataframe, parse_bool, parse_date, parse_money, read_table,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "data" / "examples"
SAMPLE = ROOT / "data" / "sample"


# ------------------------------------------------------------------ parsers
@pytest.mark.parametrize("raw,expected", [
    ("R 1 250,00", 1250.00),
    ("R1,250.00", 1250.00),
    ("1250", 1250.0),
    ("1 250,50", 1250.50),
    ("R 0,00", 0.0),
    ("(R 500.00)", -500.0),
    ("-R250", -250.0),
    ("1.250,00 ZAR", 1250.0),
    ("R199", 199.0),
    ("", 0.0),
    (None, 0.0),
    (349.5, 349.5),
])
def test_parse_money(raw, expected):
    assert parse_money(raw) == pytest.approx(expected, abs=0.001)


@pytest.mark.parametrize("raw,expected", [
    ("2026-10-03", dt.date(2026, 10, 3)),
    ("03/10/2026", dt.date(2026, 10, 3)),
    ("3/10/2026", dt.date(2026, 10, 3)),
    ("03-10-2026", dt.date(2026, 10, 3)),
    ("3 Oct 2026", dt.date(2026, 10, 3)),
    ("03 October 2026", dt.date(2026, 10, 3)),
    ("2026/10/03", dt.date(2026, 10, 3)),
    ("2026-10-03T14:22:00", dt.date(2026, 10, 3)),
    ("", None),
    ("not a date", None),
])
def test_parse_date(raw, expected):
    assert parse_date(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("Yes", True), ("true", True), ("1", True), ("Rebooked", True),
    ("No", False), ("false", False), ("0", False), ("", False), (None, False),
])
def test_parse_bool(raw, expected):
    assert parse_bool(raw) is expected


# ------------------------------------------------------- fresha-style export
def test_fresha_export_maps_without_crashing():
    frame, report = map_csv(EXAMPLES / "fresha_appointments_export.csv")
    assert report["target_table"] == "appointments_revenue"
    assert report["rows_out"] == 30
    assert report["rows_dropped_no_date"] == 1        # the title row is not a booking
    assert report["missing_required"] == []
    assert frame.revenue_zar.sum() == pytest.approx(89451.00, abs=0.01)
    assert set(frame.branch) == {"Sandton", "Bryanston", "Centurion"}   # "Sandton City" normalised
    assert set(frame.booking_source) == {"Fresha", "Booksy"}
    assert frame.is_promo.sum() == 9
    assert frame.visit_date.min() == dt.date(2026, 10, 3)


def test_fresha_export_totals_survive_the_normalisation():
    frame, _ = map_csv(EXAMPLES / "fresha_appointments_export.csv")
    margin = (frame.revenue_zar + frame.retail_upsell_zar - frame.consumables_cost_zar).sum()
    assert margin == pytest.approx(78701.00, abs=0.01)
    assert frame.consumables_cost_zar.sum() == pytest.approx(23890.00, abs=0.01)
    assert frame.retail_upsell_zar.sum() == pytest.approx(13140.00, abs=0.01)


# -------------------------------------------------------- booksy-style export
def test_booksy_export_with_other_names_and_missing_columns(tmp_path):
    path = tmp_path / "booksy.csv"
    path.write_text(
        "Booking ID,Date,Location,Treatment,Price,COGS,Rebooked 60d\n"
        "B-1,2026/10/05,Bryanston,Laser Package,4500,900,Yes\n"
        "B-2,2026/10/06,Centurion,Glow Facial,199,120,No\n"
        "B-3,2026/10/07,Sandton,Body Contour,7200,1800,Yes\n",
        encoding="utf-8",
    )
    frame, report = map_csv(path)
    assert report["target_table"] == "appointments_revenue"
    assert len(frame) == 3
    assert frame.revenue_zar.sum() == pytest.approx(11899.0)
    # No retail column in the file: it is defaulted, not invented.
    assert frame.retail_upsell_zar.sum() == 0
    assert "retail_upsell_zar" in report["defaulted_columns"]
    # No enquiry column: these bookings are unattributed, never called walk-ins.
    assert set(frame.booking_source) == {"Unattributed_NoEnquiryLink"}
    assert frame.service_category.tolist() == ["Package", "Promo", "Package"]


# ---------------------------------------------------------- meta ads export
def test_meta_ads_spend_export_maps_to_marketing_spend(tmp_path):
    path = tmp_path / "meta_spend.csv"
    path.write_text(
        "Reporting starts,Campaign name,Ad set name,Amount spent (ZAR),Publisher platform\n"
        "01/11/2026,Glow-Nov,Sandton 25-34,\"R 1 250,00\",instagram\n"
        "02/11/2026,Glow-Nov,Sandton 25-34,\"R 980,50\",instagram\n"
        "02/11/2026,Laser-Nov,Bryanston 35-44,\"R 2 400,00\",facebook\n",
        encoding="utf-8",
    )
    frame, report = map_csv(path)
    assert report["target_table"] == "marketing_spend"
    assert frame.spend_zar.sum() == pytest.approx(4630.50)
    assert set(frame.channel) == {"Instagram Ads"}
    # A platform export carries no branch: it is reported as unattributed.
    assert set(frame.branch) == {"Unattributed"}
    assert "branch" in report["defaulted_columns"]


# ------------------------------------------------------- whatsapp enquiries
def test_whatsapp_export_maps_to_inquiries(tmp_path):
    path = tmp_path / "whatsapp.csv"
    path.write_text(
        "Conversation ID,First message,Inbox,Labels,Branch\n"
        "c-1,03/11/2026 09:12,Instagram,Glow promo,Sandton\n"
        "c-2,04/11/2026 11:40,WhatsApp,Booked,Bryanston\n",
        encoding="utf-8",
    )
    frame, report = map_csv(path)
    assert report["target_table"] == "inquiries"
    assert len(frame) == 2
    assert set(frame.intake_method) == {"Instagram_DM", "WhatsApp_DM"}
    # No channel column: the file cannot attribute the enquiry to an ad.
    assert set(frame.channel) == {"Referral"}
    assert report["missing_required"] == ["channel"]


# --------------------------------------------------------------- tolerance
def test_unknown_columns_are_reported_not_fatal(tmp_path):
    path = tmp_path / "extra.csv"
    path.write_text(
        "Booking Ref,Appointment Date,Outlet,Service,Total,Marketing Notes,Practitioner\n"
        "X-1,12/12/2026,Sandton,Laser Package,5200,ignore me,Naledi\n",
        encoding="utf-8",
    )
    frame, report = map_csv(path)
    assert len(frame) == 1
    assert "Practitioner" in report["unmapped_source_columns"]
    assert "Marketing Notes" in report["unmapped_source_columns"]


def test_a_file_that_is_not_an_export_raises_a_clear_error(tmp_path):
    path = tmp_path / "notes.csv"
    path.write_text("memo,body\n1,remember to call the supplier\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not look like|could not recognise"):
        map_csv(path)


def test_cp1252_encoding_is_read(tmp_path):
    path = tmp_path / "cp1252.csv"
    path.write_bytes(
        "Booking Ref;Appointment Date;Outlet;Service;Total\n"
        "Y-1;05/12/2026;Sandton;R199 Glow Facial;R 199,00\n".encode("cp1252")
    )
    frame, _ = map_csv(path)
    assert len(frame) == 1
    assert frame.revenue_zar.iloc[0] == pytest.approx(199.0)


def test_blank_rows_are_ignored(tmp_path):
    path = tmp_path / "blanks.csv"
    path.write_text(
        "Booking Ref,Appointment Date,Outlet,Service,Total\n"
        "Z-1,06/12/2026,Sandton,Glow Facial,199\n"
        ",,,\n"
        "Z-2,07/12/2026,Bryanston,Laser Package,4500\n",
        encoding="utf-8",
    )
    frame, report = map_csv(path)
    assert len(frame) == 2


# --------------------------------------------------- upload path, end to end
def test_uploaded_export_rebuilds_a_working_database(tmp_path):
    """
    The exact path the app's upload widget takes: normalise the upload, put it in
    a copy of the sample data folder, rebuild DuckDB, and query the views.
    """
    frame, _ = map_csv(EXAMPLES / "fresha_appointments_export.csv")

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    for name in ("marketing_spend", "inquiries"):
        (data_dir / f"{name}.csv").write_text((SAMPLE / f"{name}.csv").read_text(encoding="utf-8"))
    frame.to_csv(data_dir / "appointments_revenue.csv", index=False)

    db_path = build_database(tmp_path / "upload.duckdb", data_dir)
    con = connect_read_only(db_path)
    try:
        bookings = con.execute("SELECT COUNT(*) FROM appointments_revenue").fetchone()[0]
        assert bookings == 30
        revenue = con.execute("SELECT SUM(revenue_zar) FROM appointments_revenue").fetchone()[0]
        assert revenue == pytest.approx(89451.00, abs=0.01)
        # The views still answer on an uploaded file.
        branches = con.execute("SELECT COUNT(*) FROM v_kpi_branch").fetchone()[0]
        assert branches >= 3
        untracked = con.execute("SELECT COUNT(*) FROM v_untracked_bookings").fetchone()[0]
        assert untracked == 30      # this export carries no enquiry id, and the app says so
        gaps = dict(con.execute("SELECT gap, records FROM v_data_gaps").fetchall())
        assert gaps["bookings with no enquiry link (export carried no inquiry id)"] == 30
        assert gaps["bookings with no inquiry (walk-ins, no channel)"] == 0
    finally:
        con.close()


def test_mapping_report_is_json_serialisable(tmp_path):
    import json
    _, report = map_csv(EXAMPLES / "fresha_appointments_export.csv")
    json.dumps(report)   # the app writes this into the upload panel
