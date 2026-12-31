"""
Normalise messy real-world clinic exports into the canonical MedSpa schema.

Real exports do not share column names, date formats or money formats. Fresha,
Booksy, Sage, Xero, Meta Ads and WhatsApp each produce their own shape, and a
South African Excel export is usually semicolon separated with ``R 1 250,00``
amounts and ``DD/MM/YYYY`` dates.

This module turns any of them into the three canonical tables the DuckDB views
expect:

* ``appointments_revenue``
* ``inquiries``
* ``marketing_spend``

Nothing here crashes on an unexpected column: unknown columns are reported,
missing optional columns are filled with a documented default, and only a
genuinely unusable file raises.

Command line:
    python -m etl.column_mapper export.csv --table auto --out normalised.csv --report report.json
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import pathlib
import re
import sys
import unicodedata

import pandas as pd

ALIAS_PATH = pathlib.Path(__file__).with_name("column_aliases.json")
_RAW_ALIASES: dict[str, dict[str, list[str]]] = {
    table: cols
    for table, cols in json.loads(ALIAS_PATH.read_text(encoding="utf-8")).items()
    if not table.startswith("_")
}


def _key(value: object) -> str:
    """Lowercase and strip every non-alphanumeric character from a header or value."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    return re.sub(r"[^a-z0-9]", "", text.lower())


# Every alias is reduced to the same form as a header, so "Booking ID",
# "booking_id" and "BookingID" all land on "bookingid".
ALIASES: dict[str, dict[str, list[str]]] = {
    table: {column: [_key(alias) for alias in aliases] for column, aliases in cols.items()}
    for table, cols in _RAW_ALIASES.items()
}

CANONICAL_COLUMNS = {table: list(cols) for table, cols in ALIASES.items()}

REQUIRED = {
    "appointments_revenue": ["visit_date", "revenue_zar"],
    "inquiries": ["inquiry_date", "channel"],
    "marketing_spend": ["date", "channel", "spend_zar"],
}

DEFAULTS = {
    "appointments_revenue": {
        "booking_id": None,          # generated
        "inquiry_id": "",
        "client_id": "UNKNOWN",
        "branch": "Unattributed",
        "service_category": None,    # derived from treatment or price
        "treatment_name": "Unspecified service",
        "is_promo": None,            # derived from category
        "booking_source": "Unattributed_NoEnquiryLink",  # never guessed from a missing enquiry link
        "consumables_cost_zar": 0.0,
        "retail_upsell_zar": 0.0,
        "rebooked_within_60d": False,
    },
    "inquiries": {
        "inquiry_id": None,
        "branch": "Unattributed",
        "campaign_name": "",
        "intake_method": "Website_Form",
        "service_requested": "Unspecified",
        "converted_to_booking": False,
    },
    "marketing_spend": {
        "branch": "Unattributed",
        "campaign_name": "",
    },
}

DATE_FORMATS = (
    "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d %b %Y", "%d %B %Y",
    "%d/%m/%y", "%d-%m-%y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
    "%d/%m/%Y %H:%M", "%d %b %Y %H:%M", "%b %d, %Y", "%d.%m.%Y",
)

# Value vocabularies: real exports say 'IG', 'instagram_ads', 'Insta' ...
VALUE_MAPS = {
    "channel": {
        "instagramads": "Instagram Ads", "instagram": "Instagram Ads", "ig": "Instagram Ads",
        "igads": "Instagram Ads", "insta": "Instagram Ads", "meta": "Instagram Ads",
        "facebook": "Instagram Ads", "facebookads": "Instagram Ads", "fb": "Instagram Ads",
        "metads": "Instagram Ads", "metaads": "Instagram Ads",
        "tiktok": "TikTok", "tiktokads": "TikTok", "tik tok": "TikTok", "tt": "TikTok",
        "googlesearch": "Google Search", "google": "Google Search", "googleads": "Google Search",
        "adwords": "Google Search", "googleadwords": "Google Search", "sem": "Google Search",
        "freshaboost": "Fresha Boost", "fresha": "Fresha Boost", "freshamarketing": "Fresha Boost",
        "referral": "Referral", "referrals": "Referral", "wordofmouth": "Referral",
        "wom": "Referral", "recommendation": "Referral", "walkin": "Referral",
    },
    "branch": {
        "sandton": "Sandton", "sandtoncity": "Sandton", "sandtonbranch": "Sandton",
        "bryanston": "Bryanston", "bryanstonbranch": "Bryanston",
        "centurion": "Centurion", "centurionbranch": "Centurion",
    },
    "intake_method": {
        "whatsappdm": "WhatsApp_DM", "whatsapp": "WhatsApp_DM", "wa": "WhatsApp_DM",
        "whatsappmessage": "WhatsApp_DM",
        "instagramdm": "Instagram_DM", "instagram": "Instagram_DM", "ig": "Instagram_DM",
        "igdm": "Instagram_DM", "instadm": "Instagram_DM", "directmessage": "Instagram_DM",
        "websiteform": "Website_Form", "website": "Website_Form", "form": "Website_Form",
        "web": "Website_Form", "webform": "Website_Form", "enquiryform": "Website_Form",
        "phone": "Phone", "call": "Phone", "telephone": "Phone", "inboundcall": "Phone",
    },
    "service_category": {
        "promo": "Promo", "promotion": "Promo", "special": "Promo", "promos": "Promo",
        "package": "Package", "packages": "Package", "bundle": "Package",
        "doctorinjectable": "Doctor_Injectable", "injectable": "Doctor_Injectable",
        "doctor": "Doctor_Injectable", "injectables": "Doctor_Injectable",
        "aesthetics": "Doctor_Injectable", "medical": "Doctor_Injectable",
    },
    "booking_source": {
        "fresha": "Fresha", "booksy": "Booksy", "walkin": "WalkIn_Untracked",
        "walkinuntracked": "WalkIn_Untracked", "walkins": "WalkIn_Untracked",
        "untracked": "WalkIn_Untracked", "frontdesk": "WalkIn_Untracked",
        "phone": "WalkIn_Untracked", "none": "WalkIn_Untracked",
    },
}

TRUE_WORDS = {"true", "t", "yes", "y", "1", "rebooked", "booked", "converted", "paid", "promo"}
FALSE_WORDS = {"false", "f", "no", "n", "0", "not rebooked", "unbooked", "no booking", ""}

# Treatment name -> category, so a Fresha service name alone is enough.
CATEGORY_HINTS = (
    ("package", "Package"), ("laser", "Package"), ("contour", "Package"),
    ("inject", "Doctor_Injectable"), ("filler", "Doctor_Injectable"),
    ("wrinkle", "Doctor_Injectable"), ("hydrafacial", "Doctor_Injectable"),
    ("peel", "Promo"), ("glow", "Promo"), ("promo", "Promo"), ("special", "Promo"),
)


def parse_money(value: object) -> float:
    """
    Turn a money cell into a float.

    Handles ``R 1 250,00``, ``R1,250.00``, ``1250``, ``(R 500.00)``, ``-R250``,
    ``1 250,00 ZAR`` and empty cells (0.0). The separator nearest the end wins as
    the decimal separator, which is the only rule that survives both
    ``1,250.00`` and ``1.250,00``.
    """
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)

    text = str(value).strip()
    if not text:
        return 0.0

    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()")
    text = re.sub(r"(?i)\b(zar|rands?|r)\b", "", text)
    text = text.replace("R", "").replace("r", "")
    text = re.sub(r"[^0-9,.\-]", "", text)
    if text in ("", "-", ".", ","):
        return 0.0

    sign = -1.0 if (negative or text.startswith("-")) else 1.0
    text = text.lstrip("-")

    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        head, _, tail = text.rpartition(",")
        text = f"{head.replace(',', '')}.{tail}" if len(tail) in (1, 2) else text.replace(",", "")
    elif text.count(".") > 1:
        head, _, tail = text.rpartition(".")
        text = f"{head.replace('.', '')}.{tail}" if len(tail) in (1, 2) else text.replace(".", "")
    try:
        return sign * float(text)
    except ValueError:
        return 0.0


def parse_date(value: object) -> dt.date | None:
    """Turn a date cell into a ``datetime.date``; ``None`` when it cannot be read."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Excel serial date (1900 epoch).
        if 20000 <= float(value) <= 60000:
            return (dt.date(1899, 12, 30) + dt.timedelta(days=int(value)))
        return None

    text = str(value).strip()
    if not text:
        return None
    text = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", text, flags=re.IGNORECASE)
    text = text.split(" ")[0] if re.fullmatch(r"\d{4}-\d{2}-\d{2}T.*", text) else text
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        parsed = pd.to_datetime(text, dayfirst=True, errors="coerce")
    except (ValueError, TypeError):
        return None
    if parsed is pd.NaT or pd.isna(parsed):
        return None
    return parsed.date()


def parse_bool(value: object, default: bool = False) -> bool:
    """Turn a flag cell into a bool, tolerating Yes/No, 1/0 and empty cells."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in TRUE_WORDS:
        return True
    if text in FALSE_WORDS:
        return False
    return default


def normalise_value(column: str, value: object) -> object:
    """Map a raw cell onto the canonical vocabulary for that column."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    mapping = VALUE_MAPS.get(column)
    if not mapping:
        return value
    key = _key(value)
    if key in mapping:
        return mapping[key]
    for candidate, canonical in mapping.items():
        if key.startswith(candidate) or candidate in key:
            return canonical
    return value


def read_table(path: str | pathlib.Path) -> pd.DataFrame:
    """
    Read a CSV export without assuming a delimiter, encoding or clean header.

    Tries utf-8-sig, then cp1252 (what South African Excel writes), then latin-1.
    Sniffs ``,`` ``;`` tab and ``|``. If the file starts with title rows, the
    header row is found by looking for the first row with several non-empty
    cells that matches at least one known alias.
    """
    path = pathlib.Path(path)
    raw = path.read_bytes()
    text = None
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:  # pragma: no cover - latin-1 never fails
        raise ValueError(f"could not decode {path}")

    sample = text[:8000]
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        delimiter = ";" if sample.count(";") > sample.count(",") else ","

    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    header_row = 0
    known = {alias for cols in ALIASES.values() for aliases in cols.values() for alias in aliases}
    for index, row in enumerate(rows[:15]):
        hits = sum(1 for cell in row if _key(cell) in known or _key(cell) in {"id", "date", "total"})
        if hits >= 2:
            header_row = index
            break

    frame = pd.read_csv(
        io.StringIO(text), sep=delimiter, skiprows=header_row,
        dtype=str, keep_default_na=False, engine="python", on_bad_lines="skip",
    )
    frame.columns = [str(column).strip() for column in frame.columns]
    return frame.dropna(axis=0, how="all")


def map_columns(frame: pd.DataFrame, table: str | None = None) -> tuple[str, dict[str, str], list[str]]:
    """
    Work out which canonical table a frame is and which source column feeds each
    canonical column. Returns ``(table, mapping, unmapped_source_columns)``.
    """
    normalised = {column: _key(column) for column in frame.columns}

    best_table, best_score = None, 0.0
    scores: dict[str, float] = {}
    for candidate, columns in ALIASES.items():
        matched = 0
        for aliases in columns.values():
            if any(name in aliases or any(alias in name for alias in aliases) for name in normalised.values()):
                matched += 1
        required_hits = sum(
            1 for column in REQUIRED[candidate]
            if any(
                any(alias in name for alias in ALIASES[candidate][column])
                for name in normalised.values()
            )
        )
        # Required columns count double: they are what decides the table.
        scores[candidate] = matched + 2 * required_hits
        if scores[candidate] > best_score:
            best_table, best_score = candidate, scores[candidate]

    if table in (None, "auto"):
        table = best_table
    if table not in ALIASES:
        raise ValueError(f"could not recognise the export; closest match scored {scores}")
    if scores.get(table, 0) < 2:
        raise ValueError(
            f"the file does not look like a {table} export (score {scores.get(table, 0)}); "
            f"scores were {scores}"
        )

    mapping: dict[str, str] = {}
    used: set[str] = set()
    for canonical, aliases in ALIASES[table].items():
        exact = [column for column, key in normalised.items() if key in aliases]
        fuzzy = [column for column, key in normalised.items()
                 if column not in exact and any(alias in key for alias in aliases)]
        for column in exact + fuzzy:
            if column not in used:
                mapping[canonical] = column
                used.add(column)
                break

    unmapped = [column for column in frame.columns if column not in used]
    return table, mapping, unmapped


def _derive_category(row: dict) -> str:
    category = row.get("service_category")
    if category:
        return category
    name = _key(row.get("treatment_name", ""))
    for hint, resolved in CATEGORY_HINTS:
        if hint in name:
            return resolved
    if row.get("is_promo") is True:
        return "Promo"
    revenue = row.get("revenue_zar") or 0.0
    if revenue >= 3000:
        return "Package"
    if revenue >= 900:
        return "Doctor_Injectable"
    return "Promo"


def map_dataframe(frame: pd.DataFrame, table: str | None = None) -> tuple[pd.DataFrame, dict]:
    """
    Normalise a raw export into the canonical schema.

    Returns the normalised frame and a report describing what was mapped, what
    was ignored, which canonical columns had to be defaulted, and how many rows
    were dropped because they carried no usable date.
    """
    resolved, mapping, unmapped = map_columns(frame, table)
    out = pd.DataFrame()
    for canonical in CANONICAL_COLUMNS[resolved]:
        source = mapping.get(canonical)
        values = frame[source] if source is not None else pd.Series([None] * len(frame), dtype=object)
        out[canonical] = values.astype(object)

    filled: list[str] = []
    for canonical, default in DEFAULTS[resolved].items():
        if canonical not in out or out[canonical].isna().all():
            if canonical in out and out[canonical].isna().any():
                out[canonical] = out[canonical].where(out[canonical].notna(), default)
            else:
                out[canonical] = default
            filled.append(canonical)
        elif out[canonical].isna().any():
            out[canonical] = out[canonical].where(out[canonical].notna(), default)

    date_column = {"appointments_revenue": "visit_date", "inquiries": "inquiry_date", "marketing_spend": "date"}[resolved]
    out[date_column] = out[date_column].map(parse_date)
    rows_in = len(out)
    out = out[out[date_column].notna()].reset_index(drop=True)
    dropped = rows_in - len(out)

    if resolved in ("appointments_revenue", "marketing_spend"):
        out["revenue_zar" if resolved == "appointments_revenue" else "spend_zar"] = out[
            "revenue_zar" if resolved == "appointments_revenue" else "spend_zar"
        ].map(parse_money)
    if resolved == "appointments_revenue":
        out["consumables_cost_zar"] = out["consumables_cost_zar"].map(parse_money)
        out["retail_upsell_zar"] = out["retail_upsell_zar"].map(parse_money)
        out["rebooked_within_60d"] = out["rebooked_within_60d"].map(parse_bool)
        out["is_promo"] = out["is_promo"].map(lambda value: parse_bool(value, default=False)) if mapping.get("is_promo") else None
        out["service_category"] = out["service_category"].map(lambda v: normalise_value("service_category", v))
        out["branch"] = out["branch"].map(lambda v: normalise_value("branch", v) or "Unattributed")
        out["booking_source"] = out["booking_source"].map(lambda v: normalise_value("booking_source", v))
        out["inquiry_id"] = out["inquiry_id"].fillna("").astype(str).str.strip()
        out["booking_id"] = [
            str(value).strip() if str(value).strip() not in ("", "None", "nan") else f"UPL-{index + 1:05d}"
            for index, value in enumerate(out["booking_id"])
        ]
        for index, row in out.iterrows():
            out.at[index, "service_category"] = _derive_category(row.to_dict())
            if out.at[index, "is_promo"] is None or pd.isna(out.at[index, "is_promo"]):
                out.at[index, "is_promo"] = out.at[index, "service_category"] == "Promo"
            if not out.at[index, "booking_source"]:
                # A missing enquiry link is not proof of a walk-in: this export
                # simply carries no attribution, and saying "walk-in" would hide
                # the gap.
                out.at[index, "booking_source"] = (
                    "WalkIn_Untracked" if not out.at[index, "inquiry_id"] and mapping.get("inquiry_id")
                    else "Unattributed_NoEnquiryLink"
                )
        out["is_promo"] = out["is_promo"].astype(bool)
    if resolved == "inquiries":
        out["channel"] = out["channel"].map(lambda v: normalise_value("channel", v) or "Referral")
        out["branch"] = out["branch"].map(lambda v: normalise_value("branch", v) or "Unattributed")
        out["intake_method"] = out["intake_method"].map(lambda v: normalise_value("intake_method", v) or "Website_Form")
        out["converted_to_booking"] = out["converted_to_booking"].map(parse_bool)
        out["inquiry_id"] = [
            str(value).strip() if str(value).strip() not in ("", "None", "nan") else f"UPL-INQ-{index + 1:05d}"
            for index, value in enumerate(out["inquiry_id"])
        ]
    if resolved == "marketing_spend":
        out["channel"] = out["channel"].map(lambda v: normalise_value("channel", v) or "Referral")
        out["branch"] = out["branch"].map(lambda v: normalise_value("branch", v) or "Unattributed")

    report = {
        "target_table": resolved,
        "rows_in": rows_in,
        "rows_out": int(len(out)),
        "rows_dropped_no_date": dropped,
        "mapped": mapping,
        "unmapped_source_columns": unmapped,
        "defaulted_columns": filled,
        "missing_required": [
            column for column in REQUIRED[resolved] if column not in mapping
        ],
        "date_range": [
            str(out[date_column].min()) if len(out) else None,
            str(out[date_column].max()) if len(out) else None,
        ],
    }
    return out, report


def map_csv(path: str | pathlib.Path, table: str | None = None) -> tuple[pd.DataFrame, dict]:
    """Read a CSV export and normalise it."""
    return map_dataframe(read_table(path), table=table)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Normalise a clinic export into the MedSpa schema.")
    parser.add_argument("path", help="CSV file to normalise")
    parser.add_argument("--table", default="auto",
                        choices=["auto", *ALIASES], help="force the target table")
    parser.add_argument("--out", default=None, help="write the normalised CSV here")
    parser.add_argument("--report", default=None, help="write the mapping report JSON here")
    args = parser.parse_args(argv)

    frame, report = map_csv(args.path, table=args.table)
    if args.out:
        frame.to_csv(args.out, index=False)
    if args.report:
        pathlib.Path(args.report).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f"\n{report['rows_out']} rows normalised into {report['target_table']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
