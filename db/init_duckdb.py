"""
Load the canonical CSVs into DuckDB and build the read-only analytical views.

The three base tables hold exactly what the CSVs hold. Everything an analyst or
the AI agent is meant to query is a *view*: deterministic SQL with the clinic's
guardrails baked in, so the same question always gives the same answer and the
mature / recent cohorts can never be silently mixed.

Views
-----
``v_channel_ltv``               mature inquiries (>30 days) joined to bookings, per branch and channel
``v_untracked_bookings``        bookings with no inquiry: walk-ins, never credited to an ad
``v_whatsapp_dropoff_by_branch``unconverted WhatsApp / Instagram DMs with estimated lost package value
``v_whatsapp_dropoff_detail``   the same drop-offs, one row per enquiry
``v_channel_roas``              ad spend against gross margin per branch and channel
``v_kpi_branch``                the four sidebar KPI cards, per branch
``v_data_gaps``                 what the records cannot prove

Usage:
    python db/init_duckdb.py [--data data/sample] [--db data/medspa.duckdb]
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import tempfile

import duckdb

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = ROOT / "data" / "sample"
DEFAULT_DB = ROOT / "data" / "medspa.duckdb"

TABLES = ("marketing_spend", "inquiries", "appointments_revenue")

TABLE_DDL = {
    "marketing_spend": """
        CREATE OR REPLACE TABLE marketing_spend AS
        SELECT
            date::DATE                AS date,
            branch::VARCHAR           AS branch,
            channel::VARCHAR          AS channel,
            campaign_name::VARCHAR    AS campaign_name,
            spend_zar::DOUBLE         AS spend_zar
        FROM read_csv(?, header=true, all_varchar=true)
    """,
    "inquiries": """
        CREATE OR REPLACE TABLE inquiries AS
        SELECT
            inquiry_id::VARCHAR          AS inquiry_id,
            inquiry_date::DATE           AS inquiry_date,
            branch::VARCHAR              AS branch,
            channel::VARCHAR             AS channel,
            campaign_name::VARCHAR       AS campaign_name,
            intake_method::VARCHAR       AS intake_method,
            service_requested::VARCHAR   AS service_requested,
            converted_to_booking::BOOLEAN AS converted_to_booking
        FROM read_csv(?, header=true, all_varchar=true)
    """,
    "appointments_revenue": """
        CREATE OR REPLACE TABLE appointments_revenue AS
        SELECT
            booking_id::VARCHAR            AS booking_id,
            NULLIF(inquiry_id, '')::VARCHAR AS inquiry_id,
            client_id::VARCHAR             AS client_id,
            visit_date::DATE               AS visit_date,
            branch::VARCHAR                AS branch,
            service_category::VARCHAR      AS service_category,
            treatment_name::VARCHAR        AS treatment_name,
            is_promo::BOOLEAN              AS is_promo,
            booking_source::VARCHAR        AS booking_source,
            revenue_zar::DOUBLE            AS revenue_zar,
            consumables_cost_zar::DOUBLE   AS consumables_cost_zar,
            retail_upsell_zar::DOUBLE      AS retail_upsell_zar,
            rebooked_within_60d::BOOLEAN   AS rebooked_within_60d
        FROM read_csv(?, header=true, all_varchar=true)
    """,
}

VIEWS = {
    "v_channel_ltv": """
        -- Mature inquiries (30+ days old) joined to the bookings they produced.
        -- recent_inquiries keeps the <14 day cohort in its own column so the two
        -- cohorts are never added together.
        CREATE OR REPLACE VIEW v_channel_ltv AS
        WITH mature AS (
            SELECT * FROM inquiries
            WHERE inquiry_date <= (CURRENT_DATE - INTERVAL 30 DAY)
        ),
        recent AS (
            SELECT branch, channel, COUNT(*) AS recent_inquiries
            FROM inquiries
            WHERE inquiry_date > (CURRENT_DATE - INTERVAL 14 DAY)
            GROUP BY 1, 2
        ),
        booked AS (
            SELECT * FROM appointments_revenue WHERE inquiry_id IS NOT NULL
        )
        SELECT
            m.branch,
            m.channel,
            COUNT(DISTINCT m.inquiry_id)                                   AS leads,
            COUNT(DISTINCT b.booking_id)                                   AS converted_bookings,
            ROUND(COALESCE(SUM(CASE WHEN b.is_promo THEN b.revenue_zar END), 0), 2)
                                                                           AS promo_rev_zar,
            ROUND(COALESCE(SUM(CASE WHEN NOT b.is_promo
                                    THEN b.revenue_zar + b.retail_upsell_zar END), 0), 2)
                                                                           AS package_and_retail_rev_zar,
            ROUND(COALESCE(SUM(b.revenue_zar + b.retail_upsell_zar - b.consumables_cost_zar), 0), 2)
                                                                           AS gross_margin_zar,
            ROUND(100.0 * COUNT(DISTINCT CASE WHEN b.rebooked_within_60d THEN b.booking_id END)
                  / NULLIF(COUNT(DISTINCT b.booking_id), 0), 1)             AS rebook_rate_60d,
            COALESCE(MAX(r.recent_inquiries), 0)                            AS recent_inquiries
        FROM mature m
        LEFT JOIN booked b ON b.inquiry_id = m.inquiry_id
        LEFT JOIN recent r ON r.branch = m.branch AND r.channel = m.channel
        GROUP BY 1, 2
    """,
    "v_untracked_bookings": """
        -- Bookings with no inquiry: walk-ins and front-desk bookings. They carry
        -- no channel, so they must never be credited to an ad campaign. An upload
        -- that carries no enquiry id at all lands here too, marked
        -- Unattributed_NoEnquiryLink rather than being called a walk-in.
        CREATE OR REPLACE VIEW v_untracked_bookings AS
        SELECT
            booking_id, client_id, visit_date, branch, service_category, treatment_name,
            booking_source, revenue_zar, consumables_cost_zar, retail_upsell_zar,
            ROUND(revenue_zar + retail_upsell_zar - consumables_cost_zar, 2) AS gross_margin_zar,
            rebooked_within_60d
        FROM appointments_revenue
        WHERE inquiry_id IS NULL
    """,
    "v_whatsapp_dropoff_by_branch": """
        -- Unconverted WhatsApp / Instagram DM enquiries per branch, with the lost
        -- package value estimated from that branch's own average package price.
        CREATE OR REPLACE VIEW v_whatsapp_dropoff_by_branch AS
        WITH pkg AS (
            SELECT branch, ROUND(AVG(revenue_zar), 2) AS avg_package_value_zar
            FROM appointments_revenue
            WHERE service_category = 'Package'
            GROUP BY 1
        ),
        overall AS (
            SELECT ROUND(AVG(revenue_zar), 2) AS avg_package_value_zar
            FROM appointments_revenue
            WHERE service_category = 'Package'
        ),
        dropoffs AS (
            SELECT branch,
                   COUNT(*) AS dropoffs,
                   SUM(CASE WHEN intake_method = 'WhatsApp_DM' THEN 1 ELSE 0 END)  AS whatsapp_dropoffs,
                   SUM(CASE WHEN intake_method = 'Instagram_DM' THEN 1 ELSE 0 END) AS instagram_dropoffs,
                   MIN(inquiry_date) AS oldest_dropoff
            FROM inquiries
            WHERE converted_to_booking = FALSE
              AND intake_method IN ('WhatsApp_DM', 'Instagram_DM')
            GROUP BY 1
        )
        SELECT
            d.branch,
            d.dropoffs,
            d.whatsapp_dropoffs,
            d.instagram_dropoffs,
            d.oldest_dropoff,
            COALESCE(p.avg_package_value_zar, (SELECT avg_package_value_zar FROM overall)) AS avg_package_value_zar,
            ROUND(d.dropoffs * COALESCE(p.avg_package_value_zar,
                  (SELECT avg_package_value_zar FROM overall)), 2)                        AS est_lost_package_value_zar
        FROM dropoffs d
        LEFT JOIN pkg p ON p.branch = d.branch
        ORDER BY est_lost_package_value_zar DESC
    """,
    "v_whatsapp_dropoff_detail": """
        -- The same drop-offs, one row per enquiry, for a follow-up call list.
        CREATE OR REPLACE VIEW v_whatsapp_dropoff_detail AS
        SELECT
            i.inquiry_id, i.inquiry_date, i.branch, i.channel, i.intake_method,
            i.service_requested,
            (SELECT ROUND(AVG(a.revenue_zar), 2) FROM appointments_revenue a
              WHERE a.branch = i.branch AND a.service_category = 'Package') AS est_package_value_zar
        FROM inquiries i
        WHERE i.converted_to_booking = FALSE
          AND i.intake_method IN ('WhatsApp_DM', 'Instagram_DM')
        ORDER BY i.inquiry_date
    """,
    "v_channel_roas": """
        -- Ad spend against the gross margin the mature cohort from that channel
        -- actually produced. Spend is cut to the same window as the mature cohort
        -- (up to 30 days ago) so the two sides of the comparison cover the same
        -- days. Channels with no spend row (referrals) are absent on purpose: no
        -- spend recorded is a tracking gap, not a free channel.
        CREATE OR REPLACE VIEW v_channel_roas AS
        WITH spend AS (
            SELECT branch, channel,
                   ROUND(SUM(spend_zar), 2) AS ad_spend_zar,
                   COUNT(DISTINCT campaign_name) AS campaigns,
                   MIN(date) AS first_spend_date,
                   MAX(date) AS last_spend_date
            FROM marketing_spend
            WHERE date <= (CURRENT_DATE - INTERVAL 30 DAY)
            GROUP BY 1, 2
        )
        SELECT
            s.branch, s.channel, s.ad_spend_zar, s.campaigns, s.first_spend_date, s.last_spend_date,
            COALESCE(l.leads, 0)                     AS leads,
            COALESCE(l.converted_bookings, 0)        AS converted_bookings,
            COALESCE(l.promo_rev_zar, 0)             AS promo_rev_zar,
            COALESCE(l.package_and_retail_rev_zar, 0) AS package_and_retail_rev_zar,
            COALESCE(l.gross_margin_zar, 0)          AS gross_margin_zar,
            COALESCE(l.rebook_rate_60d, 0)           AS rebook_rate_60d,
            ROUND(COALESCE(l.gross_margin_zar, 0) - s.ad_spend_zar, 2) AS margin_after_spend_zar,
            ROUND(s.ad_spend_zar / NULLIF(l.converted_bookings, 0), 2) AS cost_per_booking_zar
        FROM spend s
        LEFT JOIN v_channel_ltv l ON l.branch = s.branch AND l.channel = s.channel
        ORDER BY margin_after_spend_zar
    """,
    "v_kpi_branch": """
        -- The four sidebar KPI cards, per branch. Net margin is revenue plus retail
        -- minus consumables: it is not profit, because rent, salaries and rent-free
        -- rent are not in these records.
        CREATE OR REPLACE VIEW v_kpi_branch AS
        WITH branches AS (
            SELECT branch FROM appointments_revenue
            UNION SELECT branch FROM inquiries
            UNION SELECT branch FROM marketing_spend
        )
        SELECT
            b.branch,
            (SELECT ROUND(COALESCE(SUM(spend_zar), 0), 2) FROM marketing_spend s
              WHERE s.branch = b.branch)                                     AS ad_spend_zar,
            (SELECT COUNT(*) FROM inquiries i
              WHERE i.branch = b.branch AND i.converted_to_booking = FALSE
                AND i.intake_method IN ('WhatsApp_DM', 'Instagram_DM'))      AS whatsapp_dropoffs,
            (SELECT ROUND(100.0 * SUM(CASE WHEN rebooked_within_60d THEN 1 ELSE 0 END)
                          / NULLIF(COUNT(*), 0), 1) FROM appointments_revenue a
              WHERE a.branch = b.branch)                                     AS rebook_rate_60d_pct,
            (SELECT ROUND(COALESCE(SUM(revenue_zar + retail_upsell_zar - consumables_cost_zar), 0), 2)
               FROM appointments_revenue a WHERE a.branch = b.branch)        AS net_margin_zar,
            (SELECT COUNT(*) FROM appointments_revenue a WHERE a.branch = b.branch) AS bookings
        FROM branches b
        ORDER BY net_margin_zar DESC
    """,
    "v_data_gaps": """
        -- What these records cannot prove. Read before cutting any budget.
        CREATE OR REPLACE VIEW v_data_gaps AS
        SELECT 'bookings with no inquiry (walk-ins, no channel)' AS gap,
               COUNT(*)::BIGINT AS records, ROUND(COALESCE(SUM(revenue_zar), 0), 2) AS value_zar
        FROM appointments_revenue
        WHERE inquiry_id IS NULL AND booking_source = 'WalkIn_Untracked'
        UNION ALL
        SELECT 'bookings with no enquiry link (export carried no inquiry id)', COUNT(*)::BIGINT,
               ROUND(COALESCE(SUM(revenue_zar), 0), 2)
        FROM appointments_revenue
        WHERE inquiry_id IS NULL AND COALESCE(booking_source, '') <> 'WalkIn_Untracked' 
        UNION ALL
        SELECT 'inquiries with no campaign name', COUNT(*)::BIGINT, 0
        FROM inquiries WHERE campaign_name IS NULL OR campaign_name = ''
        UNION ALL
        SELECT 'inquiries younger than 14 days (recent cohort, not yet judgeable)', COUNT(*)::BIGINT, 0
        FROM inquiries WHERE inquiry_date > (CURRENT_DATE - INTERVAL 14 DAY)
        UNION ALL
        SELECT 'inquiries between 15 and 30 days old (not yet mature)', COUNT(*)::BIGINT, 0
        FROM inquiries
        WHERE inquiry_date > (CURRENT_DATE - INTERVAL 30 DAY)
          AND inquiry_date <= (CURRENT_DATE - INTERVAL 14 DAY)
        UNION ALL
        SELECT 'paid channels with spend but no bookings', COUNT(*)::BIGINT, 0
        FROM v_channel_roas WHERE converted_bookings = 0
        UNION ALL
        SELECT 'bookings with no branch recorded', COUNT(*)::BIGINT,
               ROUND(COALESCE(SUM(revenue_zar), 0), 2)
        FROM appointments_revenue WHERE branch = 'Unattributed'
    """,
}

VIEW_ORDER = tuple(VIEWS)


def build_database(db_path: str | pathlib.Path = DEFAULT_DB,
                   data_dir: str | pathlib.Path = DEFAULT_DATA_DIR) -> pathlib.Path:
    """Create (or rebuild) the DuckDB file from the canonical CSVs."""
    db_path = pathlib.Path(db_path)
    data_dir = pathlib.Path(data_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    con = duckdb.connect(str(db_path))
    try:
        for table in TABLES:
            csv_path = data_dir / f"{table}.csv"
            if not csv_path.exists():
                raise FileNotFoundError(f"missing {csv_path}; run scripts/generate_medspa_data.py")
            con.execute(TABLE_DDL[table], [str(csv_path)])
        for view in VIEW_ORDER:
            con.execute(VIEWS[view])
    finally:
        con.close()
    return db_path


def connect_read_only(db_path: str | pathlib.Path = DEFAULT_DB) -> duckdb.DuckDBPyConnection:
    """Open the built database read-only."""
    return duckdb.connect(str(db_path), read_only=True)


def session_copy(db_path: str | pathlib.Path = DEFAULT_DB) -> str:
    """
    Give a web session its own throwaway copy of the database.

    The app never writes to the built file; Lumen may create small derived views
    for a chart, and those must not land in the shared database.
    """
    handle, path = tempfile.mkstemp(prefix="medspa-session-", suffix=".duckdb")
    pathlib.Path(path).unlink()
    shutil.copyfile(str(db_path), path)
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the MedSpa DuckDB database and views.")
    parser.add_argument("--data", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--db", default=str(DEFAULT_DB))
    args = parser.parse_args()
    path = build_database(args.db, args.data)
    con = connect_read_only(path)
    try:
        tables = [row[0] for row in con.execute(
            "SELECT table_name FROM information_schema.tables ORDER BY table_type, table_name"
        ).fetchall()]
        print(f"{path} built with {len(tables)} objects: {', '.join(tables)}")
        for table in TABLES:
            count = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            print(f"  {table}: {count} rows")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
