#!/usr/bin/env python3
"""
Generate 90 days of synthetic South African med-spa data in ZAR.

Writes three CSVs into ``data/sample/``:

* ``marketing_spend.csv``        weekly ad spend per branch and channel
* ``inquiries.csv``              every DM / form / call enquiry
* ``appointments_revenue.csv``   every paid visit with consumables and retail

All names, clients and amounts are synthetic. There is no personal data of any
kind: clients are ids (``CL-0001``) and nothing else. The seed is fixed so the
same run produces byte-identical files.

Usage:
    python scripts/generate_medspa_data.py [--days 90] [--seed 42] [--end-date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import pathlib
import random

BRANCHES = ["Sandton", "Bryanston", "Centurion"]
PAID_CHANNELS = ["Instagram Ads", "TikTok", "Google Search", "Fresha Boost"]
ALL_CHANNELS = PAID_CHANNELS + ["Referral"]
INTAKE_METHODS = ["WhatsApp_DM", "Instagram_DM", "Website_Form", "Phone"]

# Weekly rand spend per branch and paid channel (the base; jittered per week).
WEEKLY_SPEND = {
    "Sandton": {"Instagram Ads": 1250, "TikTok": 950, "Google Search": 1850, "Fresha Boost": 400},
    "Bryanston": {"Instagram Ads": 900, "TikTok": 620, "Google Search": 1250, "Fresha Boost": 300},
    "Centurion": {"Instagram Ads": 700, "TikTok": 460, "Google Search": 950, "Fresha Boost": 250},
}

BRANCH_WEIGHTS = {"Sandton": 0.45, "Bryanston": 0.32, "Centurion": 0.23}

# Which channel each branch actually spends on, and how the enquiry arrives.
CHANNEL_WEIGHTS = {
    "Sandton": {"Instagram Ads": 0.34, "TikTok": 0.19, "Google Search": 0.21, "Fresha Boost": 0.13, "Referral": 0.13},
    "Bryanston": {"Instagram Ads": 0.30, "TikTok": 0.15, "Google Search": 0.25, "Fresha Boost": 0.16, "Referral": 0.14},
    "Centurion": {"Instagram Ads": 0.28, "TikTok": 0.14, "Google Search": 0.28, "Fresha Boost": 0.17, "Referral": 0.13},
}

INTAKE_BY_CHANNEL = {
    "Instagram Ads": {"Instagram_DM": 0.78, "WhatsApp_DM": 0.16, "Website_Form": 0.04, "Phone": 0.02},
    "TikTok": {"Instagram_DM": 0.55, "WhatsApp_DM": 0.31, "Website_Form": 0.09, "Phone": 0.05},
    "Google Search": {"Website_Form": 0.52, "Phone": 0.33, "WhatsApp_DM": 0.15, "Instagram_DM": 0.0},
    "Fresha Boost": {"Website_Form": 0.46, "Phone": 0.30, "WhatsApp_DM": 0.24, "Instagram_DM": 0.0},
    "Referral": {"Phone": 0.44, "WhatsApp_DM": 0.41, "Website_Form": 0.15, "Instagram_DM": 0.0},
}

# What people ask for, by channel. Cheap promos come from paid social.
SERVICE_BY_CHANNEL = {
    "Instagram Ads": [
        ("R199 Glow Facial", "Promo", 0.62),
        ("R299 Express Peel", "Promo", 0.23),
        ("Laser Hair Removal Package", "Package", 0.10),
        ("Hydrafacial", "Doctor_Injectable", 0.05),
    ],
    "TikTok": [
        ("R199 Glow Facial", "Promo", 0.70),
        ("R299 Express Peel", "Promo", 0.22),
        ("Laser Hair Removal Package", "Package", 0.06),
        ("Hydrafacial", "Doctor_Injectable", 0.02),
    ],
    "Google Search": [
        ("Body Contouring Package", "Package", 0.34),
        ("Laser Hair Removal Package", "Package", 0.27),
        ("Anti-Wrinkle Injectable", "Doctor_Injectable", 0.24),
        ("Dermal Filler", "Doctor_Injectable", 0.11),
        ("R299 Express Peel", "Promo", 0.04),
    ],
    "Fresha Boost": [
        ("R199 Glow Facial", "Promo", 0.34),
        ("R299 Express Peel", "Promo", 0.21),
        ("Hydrafacial", "Doctor_Injectable", 0.22),
        ("Laser Hair Removal Package", "Package", 0.23),
    ],
    "Referral": [
        ("Body Contouring Package", "Package", 0.33),
        ("Laser Hair Removal Package", "Package", 0.30),
        ("Anti-Wrinkle Injectable", "Doctor_Injectable", 0.26),
        ("Dermal Filler", "Doctor_Injectable", 0.11),
    ],
}

# Enquiry to paid booking conversion by channel.
CONVERSION = {
    "Instagram Ads": 0.40,
    "TikTok": 0.34,
    "Google Search": 0.62,
    "Fresha Boost": 0.48,
    "Referral": 0.70,
}

# PRD rule: ~28% of Sandton WhatsApp / Instagram DMs never convert.
SANDTON_DM_CONVERSION = 0.72

TREATMENTS = {
    "Promo": [("R199 Glow Facial", 199, 299, 0.55, 0.62), ("R299 Express Peel", 249, 299, 0.52, 0.60)],
    "Package": [
        ("Laser Hair Removal Package", 3500, 7500, 0.18, 0.25),
        ("Body Contouring Package", 4200, 7200, 0.19, 0.26),
    ],
    "Doctor_Injectable": [("Anti-Wrinkle Injectable", 1800, 3200, 0.30, 0.38), ("Dermal Filler", 2600, 4200, 0.32, 0.40), ("Hydrafacial", 950, 1600, 0.28, 0.36)],
}


def _weighted(rng: random.Random, weights: dict[str, float]) -> str:
    keys = list(weights)
    return rng.choices(keys, weights=[weights[k] for k in keys], k=1)[0]


def _money(value: float) -> str:
    return f"{value:.2f}"


def generate(days: int = 90, seed: int = 42, end_date: dt.date | None = None) -> dict[str, list[dict]]:
    rng = random.Random(seed)
    end_date = end_date or dt.date.today()
    start_date = end_date - dt.timedelta(days=days - 1)

    # ---------------------------------------------------------------- spend
    spend_rows: list[dict] = []
    week = start_date
    while week <= end_date:
        for branch in BRANCHES:
            for channel in PAID_CHANNELS:
                base = WEEKLY_SPEND[branch][channel]
                amount = round(base * rng.uniform(0.85, 1.15), 2)
                spend_rows.append({
                    "date": week.isoformat(),
                    "branch": branch,
                    "channel": channel,
                    "campaign_name": f"{channel.split()[0].upper()}-{branch[:3].upper()}-{week:%d%b}".upper(),
                    "spend_zar": _money(amount),
                })
        week += dt.timedelta(days=7)

    # ------------------------------------------------------------ inquiries
    inquiry_rows: list[dict] = []
    inquiry_count = 230
    for i in range(1, inquiry_count + 1):
        branch = _weighted(rng, BRANCH_WEIGHTS)
        channel = _weighted(rng, CHANNEL_WEIGHTS[branch])
        intake = _weighted(rng, INTAKE_BY_CHANNEL[channel])
        service = _weighted(
            rng, {name: weight for name, _, weight in SERVICE_BY_CHANNEL[channel]}
        )
        category = next(cat for name, cat, _ in SERVICE_BY_CHANNEL[channel] if name == service)
        # More enquiries in recent weeks: the clinic's spend went up.
        offset = int(round((rng.random() ** 0.75) * (days - 1)))
        inquiry_date = start_date + dt.timedelta(days=offset)

        if branch == "Sandton" and intake in ("WhatsApp_DM", "Instagram_DM"):
            converted = rng.random() < SANDTON_DM_CONVERSION
        else:
            converted = rng.random() < CONVERSION[channel]

        inquiry_rows.append({
            "inquiry_id": f"INQ-{i:04d}",
            "inquiry_date": inquiry_date.isoformat(),
            "branch": branch,
            "channel": channel,
            "campaign_name": "" if channel == "Referral" else f"{channel.split()[0].upper()}-{branch[:3].upper()}",
            "intake_method": intake,
            "service_requested": service,
            "service_category": category,
            "converted_to_booking": "True" if converted else "False",
        })

    # -------------------------------------------------------- appointments
    appointment_rows: list[dict] = []
    clients: list[str] = []
    next_client = 1
    booking_no = 1

    def _new_client() -> str:
        nonlocal next_client
        cid = f"CL-{next_client:04d}"
        next_client += 1
        clients.append(cid)
        return cid

    def _add_booking(inquiry: dict | None, visit_date: dt.date) -> None:
        nonlocal booking_no
        if inquiry is None:
            category = _weighted(rng, {"Promo": 0.34, "Package": 0.28, "Doctor_Injectable": 0.38})
            treatment = rng.choice([t for t in TREATMENTS[category]])
            branch = _weighted(rng, BRANCH_WEIGHTS)
            source = "WalkIn_Untracked"
            inquiry_id = ""
            is_promo = "True" if category == "Promo" else "False"
        else:
            category = inquiry["service_category"]
            treatment = next(
                (t for t in TREATMENTS[category] if t[0] == inquiry["service_requested"]),
                rng.choice(TREATMENTS[category]),
            )
            branch = inquiry["branch"]
            source = rng.choices(["Fresha", "Booksy"], weights=[0.68, 0.32], k=1)[0]
            inquiry_id = inquiry["inquiry_id"]
            is_promo = "True" if category == "Promo" else "False"

        name, low, high, cons_low, cons_high = treatment
        revenue = round(rng.uniform(low, high), 2)
        consumables = round(revenue * rng.uniform(cons_low, cons_high), 2)
        if category == "Promo":
            retail = 0.0
            rebook = rng.random() < 0.08
        elif category == "Package":
            retail = round(rng.uniform(850, 1500), 2) if rng.random() < 0.72 else 0.0
            rebook = rng.random() < 0.65
        else:
            retail = round(rng.uniform(250, 600), 2) if rng.random() < 0.35 else 0.0
            rebook = rng.random() < 0.45

        # About 30% of visits are a returning client.
        client_id = rng.choice(clients) if clients and rng.random() < 0.30 else _new_client()

        appointment_rows.append({
            "booking_id": f"BK-{booking_no:04d}",
            "inquiry_id": inquiry_id,
            "client_id": client_id,
            "visit_date": visit_date.isoformat(),
            "branch": branch,
            "service_category": category,
            "treatment_name": name,
            "is_promo": is_promo,
            "booking_source": source,
            "revenue_zar": _money(revenue),
            "consumables_cost_zar": _money(consumables),
            "retail_upsell_zar": _money(retail),
            "rebooked_within_60d": "True" if rebook else "False",
        })
        booking_no += 1

    converted_inquiries = [row for row in inquiry_rows if row["converted_to_booking"] == "True"]
    for inquiry in converted_inquiries:
        inquiry_date = dt.date.fromisoformat(inquiry["inquiry_date"])
        visit = inquiry_date + dt.timedelta(days=rng.randint(0, 21))
        if visit > end_date:
            visit = end_date
        _add_booking(inquiry, visit)

    # Walk-ins: no enquiry, no channel. They must never be credited to an ad.
    walk_ins = max(1, int(round(len(converted_inquiries) * 0.12 / 0.88)))
    for _ in range(walk_ins):
        _add_booking(None, start_date + dt.timedelta(days=rng.randint(0, days - 1)))

    appointment_rows.sort(key=lambda r: r["visit_date"])
    return {
        "marketing_spend": spend_rows,
        "inquiries": inquiry_rows,
        "appointments_revenue": appointment_rows,
    }


def write_csvs(tables: dict[str, list[dict]], out_dir: pathlib.Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, rows in tables.items():
        path = out_dir / f"{name}.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        print(f"{path}: {len(rows)} rows")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--end-date", type=str, default=None, help="YYYY-MM-DD, defaults to today")
    parser.add_argument("--out", type=str, default=None, help="output directory, defaults to data/sample")
    args = parser.parse_args()

    root = pathlib.Path(__file__).resolve().parents[1]
    out_dir = pathlib.Path(args.out) if args.out else root / "data" / "sample"
    end_date = dt.date.fromisoformat(args.end_date) if args.end_date else None

    tables = generate(days=args.days, seed=args.seed, end_date=end_date)
    write_csvs(tables, out_dir)
    total = sum(len(rows) for rows in tables.values())
    print(f"total rows: {total}")


if __name__ == "__main__":
    main()
