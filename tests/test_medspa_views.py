"""
Reconcile every DuckDB view against the raw CSVs.

The views are the analytical guardrails: mature versus recent cohorts, walk-ins
kept out of channel attribution, drop-offs valued from the branch's own package
price. If a view and the raw CSV disagree, one of them is lying to the clinic
owner, so every number here is recomputed independently in pandas.

Run: pytest tests/test_medspa_views.py -v
"""
from __future__ import annotations

import datetime as dt
import pathlib

import duckdb
import pandas as pd
import pytest

from db.init_duckdb import build_database, connect_read_only

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "sample"
TODAY = dt.date.today()
MATURE_CUTOFF = TODAY - dt.timedelta(days=30)
RECENT_CUTOFF = TODAY - dt.timedelta(days=14)


@pytest.fixture(scope="module")
def db_path(tmp_path_factory) -> pathlib.Path:
    target = tmp_path_factory.mktemp("medspa") / "test.duckdb"
    return build_database(target, DATA)


@pytest.fixture(scope="module")
def con(db_path):
    connection = connect_read_only(db_path)
    yield connection
    connection.close()


@pytest.fixture(scope="module")
def raw():
    appointments = pd.read_csv(DATA / "appointments_revenue.csv", dtype=str, keep_default_na=False)
    appointments["visit_date"] = pd.to_datetime(appointments["visit_date"]).dt.date
    for column in ("revenue_zar", "consumables_cost_zar", "retail_upsell_zar"):
        appointments[column] = appointments[column].astype(float)
    for column in ("is_promo", "rebooked_within_60d"):
        appointments[column] = appointments[column].str.lower() == "true"

    inquiries = pd.read_csv(DATA / "inquiries.csv", dtype=str, keep_default_na=False)
    inquiries["inquiry_date"] = pd.to_datetime(inquiries["inquiry_date"]).dt.date
    inquiries["converted_to_booking"] = inquiries["converted_to_booking"].str.lower() == "true"

    spend = pd.read_csv(DATA / "marketing_spend.csv", dtype=str, keep_default_na=False)
    spend["date"] = pd.to_datetime(spend["date"]).dt.date
    spend["spend_zar"] = spend["spend_zar"].astype(float)
    return {"appointments": appointments, "inquiries": inquiries, "spend": spend}


def _df(con, sql: str) -> pd.DataFrame:
    return con.execute(sql).df()


# --------------------------------------------------------------------- base
def test_base_tables_match_csv_row_counts(con, raw):
    for table, key in (("appointments_revenue", "appointments"), ("inquiries", "inquiries"), ("marketing_spend", "spend")):
        assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == len(raw[key])


def test_revenue_and_margin_totals_match_the_csv(con, raw):
    appointments = raw["appointments"]
    totals = _df(con, """
        SELECT SUM(revenue_zar) AS revenue,
               SUM(consumables_cost_zar) AS consumables,
               SUM(retail_upsell_zar) AS retail,
               SUM(revenue_zar + retail_upsell_zar - consumables_cost_zar) AS margin
        FROM appointments_revenue
    """).iloc[0]
    assert totals.revenue == pytest.approx(appointments.revenue_zar.sum(), abs=0.01)
    assert totals.consumables == pytest.approx(appointments.consumables_cost_zar.sum(), abs=0.01)
    assert totals.retail == pytest.approx(appointments.retail_upsell_zar.sum(), abs=0.01)
    assert totals.margin == pytest.approx(
        (appointments.revenue_zar + appointments.retail_upsell_zar - appointments.consumables_cost_zar).sum(),
        abs=0.01,
    )


# -------------------------------------------------------------- branch KPIs
def test_kpi_branch_matches_csv(con, raw):
    appointments, inquiries, spend = raw["appointments"], raw["inquiries"], raw["spend"]
    expected = pd.DataFrame({
        "branch": sorted(set(appointments.branch) | set(inquiries.branch) | set(spend.branch)),
    })
    expected["ad_spend_zar"] = expected.branch.map(spend.groupby("branch").spend_zar.sum()).fillna(0.0)
    dropoff = inquiries[
        (~inquiries.converted_to_booking) & inquiries.intake_method.isin(["WhatsApp_DM", "Instagram_DM"])
    ]
    expected["whatsapp_dropoffs"] = expected.branch.map(dropoff.groupby("branch").size()).fillna(0).astype(int)
    expected["rebook_rate_60d_pct"] = expected.branch.map(
        appointments.groupby("branch").rebooked_within_60d.mean() * 100
    )
    expected["net_margin_zar"] = expected.branch.map(
        (appointments.revenue_zar + appointments.retail_upsell_zar - appointments.consumables_cost_zar)
        .groupby(appointments.branch).sum()
    ).fillna(0.0)
    expected["bookings"] = expected.branch.map(appointments.groupby("branch").size()).fillna(0).astype(int)

    actual = _df(con, "SELECT * FROM v_kpi_branch").set_index("branch")
    for branch, row in expected.set_index("branch").iterrows():
        assert branch in actual.index, f"{branch} missing from v_kpi_branch"
        got = actual.loc[branch]
        assert got.ad_spend_zar == pytest.approx(row.ad_spend_zar, abs=0.01)
        assert int(got.whatsapp_dropoffs) == int(row.whatsapp_dropoffs)
        assert got.rebook_rate_60d_pct == pytest.approx(row.rebook_rate_60d_pct, abs=0.05)
        assert got.net_margin_zar == pytest.approx(row.net_margin_zar, abs=0.01)
        assert int(got.bookings) == int(row.bookings)


# ------------------------------------------------------------- channel LTV
def test_channel_ltv_matches_csv(con, raw):
    appointments, inquiries = raw["appointments"], raw["inquiries"]
    mature = inquiries[inquiries.inquiry_date <= MATURE_CUTOFF]
    booked = appointments[appointments.inquiry_id != ""]
    joined = mature.merge(booked, on="inquiry_id", how="left", suffixes=("", "_bk"))

    for (branch, channel), group in joined.groupby(["branch", "channel"]):
        row = con.execute(
            "SELECT * FROM v_channel_ltv WHERE branch = ? AND channel = ?", [branch, channel]
        ).df().iloc[0]
        assert row.leads == group.inquiry_id.nunique()
        assert row.converted_bookings == group.booking_id.nunique()
        promo = group.loc[group.is_promo.fillna(False).astype(bool), "revenue_zar"].sum()
        package = group.loc[~group.is_promo.fillna(True).astype(bool), ["revenue_zar", "retail_upsell_zar"]].sum().sum()
        assert row.promo_rev_zar == pytest.approx(promo, abs=0.01)
        assert row.package_and_retail_rev_zar == pytest.approx(package, abs=0.01)
        margin = (
            group.revenue_zar.fillna(0) + group.retail_upsell_zar.fillna(0) - group.consumables_cost_zar.fillna(0)
        ).sum()
        assert row.gross_margin_zar == pytest.approx(margin, abs=0.01)
        if group.booking_id.nunique():
            rate = 100.0 * group.loc[group.rebooked_within_60d.fillna(False).astype(bool), "booking_id"].nunique() / group.booking_id.nunique()
            assert row.rebook_rate_60d == pytest.approx(rate, abs=0.1)


def test_cohorts_never_mix(con, raw):
    """Mature + recent + in-between must add up to every enquiry, exactly once."""
    inquiries = raw["inquiries"]
    total = len(inquiries)
    mature = con.execute("SELECT SUM(leads) FROM v_channel_ltv").fetchone()[0]
    recent = con.execute("SELECT SUM(recent_inquiries) FROM v_channel_ltv").fetchone()[0]
    between = con.execute(
        "SELECT COUNT(*) FROM inquiries WHERE inquiry_date > ? AND inquiry_date <= ?",
        [MATURE_CUTOFF, RECENT_CUTOFF],
    ).fetchone()[0]
    assert mature + recent + between == total


def test_recent_inquiries_column_matches_csv(con, raw):
    inquiries = raw["inquiries"]
    recent = inquiries[inquiries.inquiry_date > RECENT_CUTOFF]
    expected = recent.groupby(["branch", "channel"]).size()
    actual = _df(con, "SELECT branch, channel, recent_inquiries FROM v_channel_ltv WHERE recent_inquiries > 0")
    for _, row in actual.iterrows():
        assert row.recent_inquiries == expected[(row.branch, row.channel)]


# --------------------------------------------------------------- untracked
def test_untracked_bookings_are_only_those_without_an_enquiry(con, raw):
    appointments = raw["appointments"]
    untracked = appointments[appointments.inquiry_id == ""]
    row = con.execute(
        "SELECT COUNT(*) AS n, SUM(revenue_zar) AS revenue FROM v_untracked_bookings"
    ).df().iloc[0]
    assert row.n == len(untracked)
    assert row.revenue == pytest.approx(untracked.revenue_zar.sum(), abs=0.01)
    # No attributed booking may leak in, and no untracked booking may be missing.
    overlap = con.execute("""
        SELECT COUNT(*) FROM v_untracked_bookings u
        JOIN appointments_revenue a USING (booking_id)
        WHERE a.inquiry_id IS NOT NULL
    """).fetchone()[0]
    assert overlap == 0


def test_untracked_revenue_is_excluded_from_channel_ltv(con, raw):
    """Walk-in money must never appear in a channel's margin."""
    appointments = raw["appointments"]
    attributed = appointments[appointments.inquiry_id != ""]
    attributed_margin = (
        attributed.revenue_zar + attributed.retail_upsell_zar - attributed.consumables_cost_zar
    ).sum()
    ltv_margin = con.execute("SELECT SUM(gross_margin_zar) FROM v_channel_ltv").fetchone()[0]
    assert ltv_margin <= attributed_margin + 0.01
    untracked_margin = con.execute("SELECT SUM(gross_margin_zar) FROM v_untracked_bookings").fetchone()[0]
    assert untracked_margin > 0
    assert ltv_margin + untracked_margin <= attributed_margin + untracked_margin + 0.01


# ----------------------------------------------------------------- dropoffs
def test_whatsapp_dropoff_by_branch_matches_csv(con, raw):
    inquiries, appointments = raw["inquiries"], raw["appointments"]
    dropoff = inquiries[
        (~inquiries.converted_to_booking) & inquiries.intake_method.isin(["WhatsApp_DM", "Instagram_DM"])
    ]
    package_avg = appointments[appointments.service_category == "Package"].groupby("branch").revenue_zar.mean()

    actual = _df(con, "SELECT * FROM v_whatsapp_dropoff_by_branch").set_index("branch")
    for branch, group in dropoff.groupby("branch"):
        row = actual.loc[branch]
        assert row.dropoffs == len(group)
        assert row.whatsapp_dropoffs == (group.intake_method == "WhatsApp_DM").sum()
        assert row.instagram_dropoffs == (group.intake_method == "Instagram_DM").sum()
        avg = round(float(package_avg[branch]), 2)
        assert row.avg_package_value_zar == pytest.approx(avg, abs=0.01)
        assert row.est_lost_package_value_zar == pytest.approx(len(group) * avg, abs=0.05)


def test_dropoff_detail_rows_add_up_to_the_summary(con):
    detail = con.execute("SELECT COUNT(*) FROM v_whatsapp_dropoff_detail").fetchone()[0]
    summary = con.execute("SELECT SUM(dropoffs) FROM v_whatsapp_dropoff_by_branch").fetchone()[0]
    assert detail == summary


# -------------------------------------------------------------- spend / roas
def test_channel_roas_uses_the_same_window_as_the_mature_cohort(con, raw):
    spend = raw["spend"]
    mature_spend = spend[spend.date <= MATURE_CUTOFF]
    expected = mature_spend.groupby(["branch", "channel"]).spend_zar.sum()
    actual = _df(con, "SELECT branch, channel, ad_spend_zar, gross_margin_zar, margin_after_spend_zar FROM v_channel_roas")
    for _, row in actual.iterrows():
        assert row.ad_spend_zar == pytest.approx(expected[(row.branch, row.channel)], abs=0.01)
        assert row.margin_after_spend_zar == pytest.approx(row.gross_margin_zar - row.ad_spend_zar, abs=0.01)


def test_no_spend_row_covers_more_than_the_dataset(con, raw):
    spend = raw["spend"]
    window = con.execute(
        "SELECT MIN(first_spend_date) AS first, MAX(last_spend_date) AS last FROM v_channel_roas"
    ).df().iloc[0]
    assert pd.to_datetime(window["first"]).date() == spend.date.min()
    assert pd.to_datetime(window["last"]).date() <= MATURE_CUTOFF


# --------------------------------------------------------------- guardrails
def test_data_gaps_match_csv(con, raw):
    inquiries, appointments = raw["inquiries"], raw["appointments"]
    gaps = _df(con, "SELECT gap, records FROM v_data_gaps").set_index("gap").records
    walkins = appointments[(appointments.inquiry_id == "") & (appointments.booking_source == "WalkIn_Untracked")]
    assert gaps["bookings with no inquiry (walk-ins, no channel)"] == len(walkins)
    assert gaps["inquiries with no campaign name"] == (inquiries.campaign_name == "").sum()
    assert gaps["inquiries younger than 14 days (recent cohort, not yet judgeable)"] == (
        inquiries.inquiry_date > RECENT_CUTOFF
    ).sum()


def test_analytics_surface_is_read_only_views(con):
    kinds = dict(con.execute("""
        SELECT table_name, table_type FROM information_schema.tables
    """).fetchall())
    for view in (
        "v_channel_ltv", "v_untracked_bookings", "v_whatsapp_dropoff_by_branch",
        "v_whatsapp_dropoff_detail", "v_channel_roas", "v_kpi_branch", "v_data_gaps",
    ):
        assert kinds[view] == "VIEW"


def test_read_only_connection_refuses_writes(db_path):
    connection = connect_read_only(db_path)
    try:
        with pytest.raises(duckdb.Error):
            connection.execute("INSERT INTO appointments_revenue (booking_id) VALUES ('X')")
    finally:
        connection.close()


def test_sample_data_is_synthetic_and_free_of_personal_data(raw):
    """POPIA: the bundled sample must not contain anything that identifies a person."""
    appointments = raw["appointments"]
    assert appointments.client_id.str.fullmatch(r"CL-\d{4}").all()
    text = (DATA / "appointments_revenue.csv").read_text() + (DATA / "inquiries.csv").read_text()
    assert "@" not in text
    for marker in ("+27", "ID number", "medical aid", "Mr ", "Mrs "):
        assert marker not in text
