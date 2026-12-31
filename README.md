# MedSpa Profit & Retention Analyst

A real **Lumen AI ExplorerUI** app for South African aesthetic clinics (Sandton,
Bryanston, Centurion). The owner types a plain-English question; Lumen writes
the SQL against read-only DuckDB views, draws a Vega-Lite chart and answers in
rands.

Not a static dashboard. Panel 1.11 + `panel-material-ui` 0.17 + `lumen[ai]` 1.4
(`lumen.ai.ExplorerUI`) + DuckDB. Python code execution is **disabled**
(`code_execution="disabled"`), so the model can only write SQL and declarative
Vega-Lite specs.

## Run it

```bash
pip install -r requirements.txt
export GROQ_API_KEY=...            # free Groq tier; GROQ_MODEL overrides the model
python scripts/generate_medspa_data.py     # 90 days of synthetic ZAR data
python db/init_duckdb.py                   # build data/medspa.duckdb + views
panel serve app.py --port 5006
```

Open http://localhost:5006/app

## What is in here

| Path | What it does |
| --- | --- |
| `scripts/generate_medspa_data.py` | 90 days of synthetic data, fixed seed, no personal data (POPIA) |
| `etl/column_mapper.py` | normalises Fresha / Booksy / Sage / Meta / WhatsApp exports into the canonical schema |
| `etl/column_aliases.json` | the column-alias map (edit this to teach it a new export) |
| `db/init_duckdb.py` | loads the CSVs into DuckDB and builds the read-only analytical views |
| `app.py` | branded Panel + `lumen.ai.ExplorerUI` app (port 5006) |
| `tests/test_medspa_views.py` | pytest: every view reconciled against the raw CSVs |
| `tests/test_column_mapper.py` | pytest: messy exports, money and date formats, upload path |
| `data/examples/` | a real-shaped Fresha export to try the mapper on |

## The analytical guardrails (DuckDB views)

* `v_channel_ltv` — mature enquiries (30+ days old) joined to the bookings they
  produced: `leads`, `converted_bookings`, `promo_rev_zar`,
  `package_and_retail_rev_zar`, `gross_margin_zar`, `rebook_rate_60d`. The
  `<14 day` cohort is kept in its own column (`recent_inquiries`) and is never
  added to the mature numbers.
* `v_untracked_bookings` — bookings with no enquiry (walk-ins). They carry no
  channel, so they can never be credited to an ad.
* `v_whatsapp_dropoff_by_branch` / `v_whatsapp_dropoff_detail` — unconverted
  WhatsApp and Instagram DMs, valued from that branch's own average package
  price.
* `v_channel_roas` — ad spend against the gross margin that channel produced,
  with spend cut to the same window as the mature cohort so the comparison is
  like for like.
* `v_kpi_branch` — the four sidebar cards.
* `v_data_gaps` — what the records cannot prove.

## What the records cannot prove

`revenue_zar` is the amount recorded on the booking, not proof of payment. Rent,
salaries and equipment are not in these files, so "net margin" is revenue plus
retail minus consumables, not profit. Ad spend exists only for paid channels: a
channel with no spend line is a tracking gap, not a free channel. The bundled
data is synthetic and labelled SAMPLE DATA on every screen.

## Model provider

Groq free tier. The app picks `openai/gpt-oss-120b` when the key can see it and
falls back to `openai/gpt-oss-20b`, then `llama-3.3-70b-versatile`, so a free-tier
model change does not take the questions down. `GROQ_MODEL` pins a model.

## Tests

```bash
pytest tests -v
```

## Known limits (read before demoing)

* **Groq's free tier caps requests per day per model** (100 for `openai/gpt-oss-120b`
  at the time of writing). One question costs several requests, so a heavy day of
  testing can exhaust the cap and the app will say "connecting to Groq failed"
  until it resets. The app probes each model in turn at start-up and uses the
  first that still has quota (`GROQ_MODEL` pins one).
* **The fourth starter question is answered in the app, not by the model.** "What
  data is missing or unattributed before I cut my TikTok budget?" is rendered
  from `v_data_gaps` and `v_channel_roas` in a panel under the chat, so the
  answer is exact and cannot be embellished. Asking it in the chat works too,
  but the panel is the answer of record.
* **Mobile layout.** The app shell (header, KPI cards, upload, gaps panel) is
  mobile-first and clean at 390x844. Lumen's navigation drawer is hidden below
  900px so it cannot cover an answer, and the explorer has a min-height so it
  cannot collapse when a card sits under it. The remaining gap is Lumen's own
  chat/chart split: it stays side by side on a phone, so the answer column is
  narrow. A rule that stacked every flex row inside the explorer was tried and
  removed - it collapsed Lumen's splash so the starter questions could not be
  tapped.
