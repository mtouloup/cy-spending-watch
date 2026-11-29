"""Cyprus procurement red-flag prototype.

Input: data.gov.cy StatisticsReportMonthlyCfTsAwarded.csv (one row per winner per lot).
Output: tenders.csv (one row per tender, scored) and top30.csv.
Scores rank what to check first. They are not evidence of wrongdoing.
"""
import sys
import numpy as np
import pandas as pd

SRC = sys.argv[1]
OUT = sys.argv[2] if len(sys.argv) > 2 else "."

d = pd.read_csv(SRC, encoding="utf-8-sig", low_memory=False)
d.columns = [c.strip() for c in d.columns]
for c in ["Estimated Value", "AWARDEDCONTRVALUE"]:
    d[c] = pd.to_numeric(d[c], errors="coerce").fillna(0)
# 2023 source uses dd/mm/YYYY H:MM (slashes, no leading zeros on time);
# all other years use dd-mm-YYYY HH:MM:SS.  format="mixed" handles both.
for c in ["Date Published", "Tenders Submission Deadline", "AWARDDATE"]:
    d[c] = pd.to_datetime(d[c], format="mixed", dayfirst=True, errors="coerce")
d["Procedure El"] = d["Procedure El"].str.strip()
d["Contract Type El"] = d["Contract Type El"].str.strip()
d["CPV3"] = d["CPVCODES"].astype(str).str[:3]
# Placeholder "suppliers" (online purchases, embassy purchases) are not real economic operators
d["placeholder"] = d["EONAME"].astype(str).str.contains(r"^Αγορές|^Ηλεκτρονικές \(online\)", regex=True)

# ---- one row per tender (CFTID) -------------------------------------------
t = d.groupby("CFTID").agg(
    authority=("ORGANIZATIONNAME", "first"),
    title=("CFTTITLE", "first"),
    procedure=("Procedure El", "first"),
    contract_type=("Contract Type El", "first"),
    threshold=("Above or Below threshold", "first"),
    published=("Date Published", "first"),
    deadline=("Tenders Submission Deadline", "first"),
    award_date=("AWARDDATE", "max"),
    estimate=("Estimated Value", "first"),
    awarded=("AWARDEDCONTRVALUE", "sum"),
    winners=("EONAMES", "first"),
    main_winner=("EONAME", lambda s: s.value_counts().index[0] if len(s.value_counts()) else ""),
    cpv=("CPVCODES", "first"),
).reset_index()

flags = {k: [] for k in t.index}
score = pd.Series(0.0, index=t.index)

# Signal 1: award vs estimate
ratio = np.where(t.estimate > 0, t.awarded / t.estimate.replace(0, np.nan), np.nan)
t["award_to_estimate"] = ratio
_r = np.nan_to_num(ratio)
pow10 = np.any([np.abs(_r / k - 1) < 0.005 for k in (10, 100, 1000)], axis=0)  # a zero dropped or added
data_err = (ratio > 20) | pow10 | ((t.estimate == 0) & (t.awarded > 100_000))
over = (~data_err) & (ratio > 1.2)
for i in t.index[data_err]:
    r = t.at[i, "award_to_estimate"]
    flags[i].append("DATA: award is %.0fx the estimate, likely entry error" % r if r == r
                    else "DATA: no estimate recorded for a large award")
# keep data errors out of the spend totals used for concentration
bad_ids = set(t.CFTID[data_err])
d_clean = d[~d.CFTID.isin(bad_ids) & ~d.placeholder]
for i in t.index[over]:
    flags[i].append("award %.0f%% above estimate" % ((t.at[i, "award_to_estimate"] - 1) * 100))
score += np.where(over, np.clip(np.log2(np.nan_to_num(ratio, nan=1)) * 15, 0, 35), 0)

# Signal 2: non-competitive procedure
neg = t.procedure.str.contains("Διαπραγμάτευση χωρίς", na=False)
# Medicines bought this way are usually patented single-source products, so weight them low
pharma = t.cpv.astype(str).str.startswith("336")
for i in t.index[neg]:
    flags[i].append("negotiated without publication" + (" (medicine, often single-source)" if pharma[i] else ""))
score += np.where(neg & pharma, 5, np.where(neg, 15, 0))

# Signal 3: short tender window on open procedures (deadline present and plausible)
win = (t.deadline - t.published).dt.days
short = t.procedure.eq("Ανοικτή") & win.between(0, 9)
for i in t.index[short]:
    flags[i].append("open tender with only %d days to bid" % win[i])
score += np.where(short, 15, 0)

# Signal 4: supplier concentration at one authority (row level, deduped spend)
pair = d_clean.groupby(["ORGANIZATIONNAME", "EONAME"]).agg(
    pair_n=("CFTID", "nunique"), pair_eur=("AWARDEDCONTRVALUE", "sum")).reset_index()
auth = d_clean.groupby("ORGANIZATIONNAME").AWARDEDCONTRVALUE.sum().rename("auth_eur")
pair = pair.join(auth, on="ORGANIZATIONNAME")
pair["share"] = pair.pair_eur / pair.auth_eur.replace(0, np.nan)
t = t.merge(pair, left_on=["authority", "main_winner"], right_on=["ORGANIZATIONNAME", "EONAME"], how="left")
conc = (t.pair_n >= 5) & (t.share >= 0.25)
for i in t.index[conc]:
    flags[i].append("winner has %d awards and %.0f%% of this authority's spend"
                    % (t.at[i, "pair_n"], t.at[i, "share"] * 100))
score += np.where(conc, 20, 0)

# Signal 5: possible splitting - same authority, supplier, CPV group, 3+ summary awards in 60 days
s = d_clean[d_clean["Procedure El"].str.contains("Συνοπτική", na=False)
            & (d_clean.CPV3 != "336")].sort_values("AWARDDATE")  # distinct medicines are not splitting
split_ids = set()
for _, grp in s.groupby(["ORGANIZATIONNAME", "EONAME", "CPV3"]):
    if grp.CFTID.nunique() < 3:
        continue
    dates = grp.drop_duplicates("CFTID")[["CFTID", "AWARDDATE"]].values
    for j in range(len(dates) - 2):
        if (dates[j + 2][1] - dates[j][1]).days <= 60:
            split_ids.update(x[0] for x in dates[j:j + 3])
split = t.CFTID.isin(split_ids)
for i in t.index[split]:
    flags[i].append("3+ summary awards to same supplier, same CPV group, within 60 days")
score += np.where(split, 20, 0)

# Weight by money at stake (log scale), cap at 100
money = np.clip(np.log10(t.awarded.clip(lower=1)) / 7, 0, 1)  # EUR 10M -> 1.0
t["score"] = np.where(data_err, 0, np.clip(score * (0.5 + 0.5 * money), 0, 100)).round(0)
t["flags"] = ["; ".join(flags[i]) for i in t.index]
t["data_issue"] = data_err

cols = ["score", "CFTID", "authority", "title", "procedure", "contract_type", "estimate",
        "awarded", "award_to_estimate", "main_winner", "winners", "award_date", "flags"]
t = t.sort_values(["score", "awarded"], ascending=False)
t[cols + ["data_issue"]].to_csv(f"{OUT}/tenders_scored.csv", index=False, encoding="utf-8-sig")
t[~t.data_issue].head(30)[cols].to_csv(f"{OUT}/top30.csv", index=False, encoding="utf-8-sig")
t[t.data_issue][cols].to_csv(f"{OUT}/data_issues.csv", index=False, encoding="utf-8-sig")

print("tenders:", len(t), "| flagged:", (t.score > 0).sum(), "| data issues:", data_err.sum())
print("signal counts: over", over.sum(), "neg", neg.sum(), "short", short.sum(),
      "conc", conc.sum(), "split", split.sum())
