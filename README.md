# cy-spending-watch

**Πού πάει το δημόσιο χρήμα στην Κύπρο;** — a public transparency site that shows Cypriot citizens who receives public money, from which contracting authority, and which awards deserve a closer look.

Live site: **[cy-spending-watch.vercel.app](https://cy-spending-watch.vercel.app)**

---

## What it does

- Ingests all public procurement awards published by the Republic of Cyprus (2009 – present) from [data.gov.cy](https://data.gov.cy/el/dataset/780)
- Scores each tender for signals worth checking: award significantly above estimate, negotiated procedure, very short bidding window, supplier concentration
- Builds a static site with a municipality view, supplier index, and a ranked feed of notable awards
- Runs nightly via GitHub Actions; output is published to Vercel

The scoring shows **what to check first, not proof of wrongdoing**.

---

## Architecture

```
fetch_awards.py          # download & clean the 15 CSV files from data.gov.cy
score_cy_procurement.py  # score each tender; writes data/tenders_scored.csv
fetch_kohesio.py         # fetch EU structural funds data from kohesio.ec.europa.eu
fetch_ted.py             # (optional) enrich above-threshold tenders from TED
build_site.py            # generate docs/ — all HTML + JSON for the static site
.github/workflows/
  nightly.yml            # runs the pipeline every night; failures open a GitHub issue
docs/                    # built output served by Vercel / GitHub Pages
api/
  suggest.js             # Vercel serverless function: creates GitHub issues from the suggest form
```

Data flow: `fetch_awards.py` → `score_cy_procurement.py` → `build_site.py` → `docs/`

---

## Data

| Source | Description | Licence |
|--------|-------------|---------|
| [data.gov.cy dataset 780](https://data.gov.cy/el/dataset/780) | Κατάλογος Δημοσίων Συμβάσεων που Κατακυρώθηκαν, Γενικό Λογιστήριο | CC BY 4.0 |
| [Kohesio](https://kohesio.ec.europa.eu) | EU structural funds 2014–2020 & 2021–2027 | CC BY 4.0 |

15 CSV files cover 2009–2026, one per year (2013 onwards) plus a combined 2009–2012 file. The current-year filename changes monthly, so `fetch_awards.py` always reads the index URL rather than hard-coding file URLs.

---

## Scoring signals

| Signal | Weight |
|--------|--------|
| Award > 1.2× the estimate | High |
| Negotiated procedure without publication | Medium (lower for medicines / CPV 336) |
| Open tender with < 10 days to bid | Medium |
| Supplier holds ≥ 5 awards and ≥ 25 % of an authority's spend | High |
| 3+ summary awards to one supplier, same CPV group, within 60 days | Medium |

Scores are weighted by `log(amount)`, capped at 100. Every scored case carries the disclaimer: *"shows what to check first, not proof of wrongdoing"*.

---

## Running locally

```bash
# 1. Install dependencies
pip install pandas numpy requests

# 2. Fetch and clean the award data
python fetch_awards.py

# 3. Score the tenders
python score_cy_procurement.py

# 4. Build the site
python build_site.py
# Output is written to docs/

# 5. Preview (any static file server)
cd docs && python -m http.server 8000
```

For the Vercel deployment the `SITE_ROOT` environment variable should be empty (`""`). For GitHub Pages it should be `"/cy-spending-watch"`.

---

## Suggest a feature

Use the [Suggest a feature](https://cy-spending-watch.vercel.app/suggest.html) page on the site — no GitHub account needed.

---

## Developed by

[Menova Digital](https://menova.digital)

---

## Licence

Code: MIT. Data: CC BY 4.0 (see sources above).
