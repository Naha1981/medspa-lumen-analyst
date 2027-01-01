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

## Model providers (a chain, so the app never runs dry)

1. **Groq free tier** - `openai/gpt-oss-120b`, then `openai/gpt-oss-20b`, then
   `qwen/qwen3.8-27b`. `GROQ_MODEL` pins one.
2. **Google AI Studio** - `gemini-3.8-flash`, then `gemini-3.6-flash`, then
   `gemini-3.1-flash-lite`. `GOOGLE_MODEL` pins one.
3. **OpenRouter free models** - `~recursive/flint-latest:free`, then
   `z-ai/glm-latest:free`. `OPENROUTER_MODEL` pins one.

Every provider is probed with one tiny live request at start-up, and the ones
that answer are tried first. The chain is not just a start-up choice: if a
provider returns a 429, times out, drops the connection or rejects its key
**in the middle of a question**, that same question is retried on the next
provider instead of failing. The provider that actually answered is the name
Lumen stamps under the answer (`(used gemini-3.8-flash)`), so the stamp never
credits a provider that did not run. A provider that failed is moved to the
back and probed again ten minutes later, so a daily cap that resets puts the
fast provider back in front without a restart.

Answers are buffered before they are painted, for the same reason: a stream
that dies halfway cannot be resumed on another model without mixing two
answers into one screen, so the app waits for one provider to finish and shows
that answer whole.

Keys come from his vault as `GROQ_API_KEY`, `GOOGLE_API_KEY` and
`OPENROUTER_API_KEY`; nothing here signs up for anything or pays for anything.

**Which model produced the screenshots in this repo:** question 1 on the public
URL was `openai/gpt-oss-120b`, then `openai/gpt-oss-20b` after the big model's
daily cap was spent, and finally `gemini-3.8-flash` once Groq's tier was fully
exhausted. Questions 2, 3 and 4 are rendered by the app from the DuckDB views,
so they carry no model stamp at all.

## Deployment: one process per instance

The app keeps one DuckDB file per process (`/tmp/medspa-base/medspa.duckdb`) and
one provider chain per process, and an upload switches the session to its own
copy. Both are per-process state. Run it as **one process per instance** - the
Render service is a single free instance - and do not scale it to several
workers or replicas without moving the database and the chain to something
shared first. `panel serve app.py` is one process; adding `--num-procs 2`
would give two independent apps behind one port.

## Tests

```bash
pytest tests -v
```

`tests/test_failover.py` covers the provider chain with fake providers: a 429, a
timeout, a dead key and a stream that dies halfway each move the question to the
next provider, the stamp follows the provider that answered, and a bug in our
own code is still raised instead of being retried three times.

## Known limits (read before demoing)

* **Groq's free tier caps requests per day per model** (100 for `openai/gpt-oss-120b`
  at the time of writing). One question costs several requests, so a heavy day of
  testing can exhaust every Groq model. That no longer breaks a question: the
  call moves to Google AI Studio, then OpenRouter, and the answer names the
  provider that produced it. What it does cost is speed - the exhausted provider
  still takes one request to discover, so the first answer after a cap is a
  second or two slower.
* **All four starter questions are answered by the app, not by the model.**
  They are rendered from the DuckDB views (`v_channel_roas`,
  `v_whatsapp_dropoff_by_branch`, `v_kpi_branch`, `v_data_gaps`), so the numbers
  are exact and cannot be embellished. A planner that refuses cannot break the
  first thing a stranger clicks. The open chat box is still the model's job:
  typing the same question in the chat goes through Lumen as normal.
* **Mobile layout.** The app shell (header, KPI cards, upload, gaps panel) is
  mobile-first, and the explorer's chat/output split is rebuilt vertically below
  900px so the answer runs full width with the SQL and table underneath it.
  Lumen's navigation drawer is hidden below 900px so it cannot cover an answer.
  A rule that stacked every flex row inside the explorer was tried and removed -
  it collapsed Lumen's splash so the starter questions could not be tapped.
* **Sample data is synthetic** (fixed seed, no personal data, POPIA) and is
  generated at image build time. Its window is **pinned** to 31 Dec 2026 in the
  `Dockerfile` (`--end-date 2026-12-31`) so every build ships the same numbers:
  a demo whose totals move with each deploy cannot be quoted to a client, and a
  figure repeated from yesterday has to still be right today. Moving the window
  is a deliberate edit to that one line. The provenance table on screen states
  the window it is showing, and the moment a file is uploaded every row switches
  to the client's own file name and that file's own date range, so sample
  numbers can never be mistaken for the clinic's.

## The free ceiling, plainly

The chat runs on free tiers, and a free tier is a small daily allowance:

- Google AI Studio: about 20 requests a day per flash model on this key
  (gemini-3.8-flash and gemini-3.7-flash share one allowance), and
  gemini-3.1-flash-lite is the model that answers today.
- Groq: 100 requests a day per model, across the three chat models it lists.
- OpenRouter: no free call on this key (it returns 401 "User not found"), so it
  is the last entry in the chain and does nothing until a new key exists.

One typed question costs two to five model calls. So this demo supports a
handful of questions a day, not a queue of clients. Nothing here is paid and no
card is on file; the four starter questions that read the views cost no model
calls at all.
