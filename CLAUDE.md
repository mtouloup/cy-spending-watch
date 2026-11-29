# cy-spending-watch

Public website in Greek that shows Cypriot citizens who receives public money, from which body, and which awards deserve a second look. Modelled on mizai.gr (Greece). Owner: Marios Touloupou. Windows + Git Bash: give shell commands in Bash syntax.

## Requirements
Full user requirements doc: https://claude.ai/artifact/VQtqeNgbHGV98jvBwGoGVo
Mock-up of the case-card UI: https://claude.ai/artifact/SFhMyinAicfn6QzXE8Mcvq
Core question for citizens: "Who gets my municipality's money, and is it always the same people?"

## Architecture (decided)
- Nightly ingestion, not live API calls per page view: analysis needs the whole dataset, data.gov.cy publishes files not a query API, and we must keep dated copies as evidence.
- Live calls only for single-case details (eProcurement documents, on-demand AI analysis).
- Runtime: GitHub Actions on a schedule (`.github/workflows/nightly.yml`), static site on GitHub Pages. No manual runs.
- Failures open a GitHub issue.

## Data
- Index: https://data.gov.cy/el/dataset/780/dcat-ap-2.0/json (DCAT-AP, dataset "Κατάλογος Δημοσίων Συμβάσεων που Κατακυρώθηκαν", Γενικό Λογιστήριο, CC BY 4.0, monthly).
- 15 CSVs: 2009-2012, then one per year to 2026. The current-year file name contains its date range, so its URL changes monthly: always read links from the index, never hard-code them.
- All 15 files (2009–2026) share the same 20 columns (inspected 2026-11-29): CFTID, CfT CA Unique ID, ORGANIZATIONNAME, CA_TYPE, CA_TYPE_EL, CFTTITLE, Date Published, Tenders Submission Deadline, Procedure El, Contract Type El, Most Economically Advantageous Tender, Above or Below threshold, EU funding, EONAMES, EOs number, EONAME, Estimated Value, AWARDEDCONTRVALUE, AWARDDATE, CPVCODES. Dates are dd-mm-YYYY HH:MM:SS.
- 2022 anomaly: source file has an extra "Date Published_1" column (exact duplicate of "Date Published") and AWARDDATE/CPVCODES are reordered to the end; fetch_awards.py drops the duplicate via DROP_COLS and maps by original column position so indices stay correct.
- 2023 anomaly: dates use dd/mm/YYYY H:MM format (slashes, no leading zero on time) instead of dd-mm-YYYY HH:MM:SS; scorer uses format="mixed" dayfirst=True to handle both.

## Known data problems
- One row per winner per lot: aggregate by CFTID before comparing to the estimate.
- "EOs number" counts winners, not bidders. Number of bids is not in the data (strongest red flag missing; TED may have it for above-threshold tenders).
- Entry errors: e.g. A6 Paphos maintenance awarded 478.7M vs 4.29M estimate; estimates off by exactly 10x/100x. These go to a data-issues list and out of totals.
- Placeholder suppliers ("Ηλεκτρονικές (online) αγορές...", "Αγορές μέσω Πρεσβείας") are not real suppliers.
- Supplier names vary in spelling ("ΜΑΡΙΝΑ ΣΑΒΒΑ" / "ΜΑΡΙΝΑΣΑΒΒΑ"): name matching needed.
- Municipalities merged in the 2024 reform: map older bodies to current municipalities.
- Coverage is partial: Δήμος Πάφου shows only ~181k of awards Jan-Oct 2026, so most municipal spending is not here.

## Scoring (score_cy_procurement.py)
Signals: award >1.2x estimate, negotiated without publication (low weight for medicines, CPV 336), open tender with <10 days, supplier with 5+ awards and 25%+ of an authority's spend, 3+ summary awards to one supplier in the same CPV group within 60 days. Weighted by log of amount, cap 100. Wording rule: describe facts, never intent. Every score carries "shows what to check first, not proof of wrongdoing".

## Next steps
1. Run `python fetch_awards.py` locally; inspect columns of every year; add a column mapping if they differ.
2. Run the scorer on all years; check results for the municipality view (top suppliers, top-3 share, trend by year).
3. Create the GitHub repo, push, run the workflow once by hand (workflow_dispatch).
4. Build the static site (case feed, municipality pages, money overview, data issues, method page) and publish to GitHub Pages.
5. Open questions: direct eProcurement URL per tender; terms for automated reading; legal review of wording.
