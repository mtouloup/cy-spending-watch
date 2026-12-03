"""Build the cy-spending-watch static site.

Reads data/tenders_scored.csv, data/all_awards.csv, data/data_issues.csv
and writes docs/ (HTML + JSON) ready for GitHub Pages.
"""
import csv, io, json, os, re, time, unicodedata, urllib.request, urllib.parse
from html import escape as esc
from pathlib import Path
from datetime import datetime, timezone

SITE_ROOT = os.environ.get("SITE_ROOT", "")
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "")
SITE_URL = "https://cyspend.cy"
DEFAULT_DESC = ("Δες πού πάει το δημόσιο χρήμα στην Κύπρο — αναθέσεις δημοσίων "
                "συμβάσεων 2009–σήμερα, ανά δήμο, ανάδοχο και αναθέτουσα αρχή.")

ROOT = Path(__file__).parent
DATA = ROOT / "data"
DOCS = ROOT / "docs"

AS_OF = datetime.now(timezone.utc).strftime("%d/%m/%Y")

COORDS_CACHE = DATA / "muni_coords.json"


def _is_dimos(name: str) -> bool:
    """True only for actual municipalities (Δήμος / ΔΗΜΟΣ followed by a space)."""
    return bool(re.match(r'^(Δήμος |ΔΗΜΟΣ )', name))


def geocode_municipalities(names):
    """Nominatim geocode municipality names; cache results to data/muni_coords.json."""
    cache = {}
    if COORDS_CACHE.exists():
        cache = json.loads(COORDS_CACHE.read_text(encoding="utf-8"))

    missing = [n for n in names if n not in cache]
    if missing:
        print(f"  geocoding {len(missing)} municipalities via Nominatim…")
    for name in missing:
        clean = re.sub(r'\s*\([^)]*\)', '', name).strip()
        url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({
            "q": clean + ", Κύπρος", "format": "json",
            "limit": 1, "countrycodes": "cy",
        })
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "cy-spending-watch/0.1"})
            with urllib.request.urlopen(req, timeout=10) as r:
                results = json.loads(r.read())
            cache[name] = {"lat": float(results[0]["lat"]), "lon": float(results[0]["lon"])} \
                if results else None
        except Exception as e:
            print(f"    geocode failed: {name}: {e}")
            cache[name] = None
        time.sleep(1.1)

    if missing:
        COORDS_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    return cache


# ── utilities ─────────────────────────────────────────────────────────────────

def slugify(text):
    """Greek name → safe ASCII slug for filenames and URLs."""
    text = unicodedata.normalize("NFD", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    greek = {"α":"a","β":"v","γ":"g","δ":"d","ε":"e","ζ":"z","η":"i","θ":"th",
             "ι":"i","κ":"k","λ":"l","μ":"m","ν":"n","ξ":"x","ο":"o","π":"p",
             "ρ":"r","σ":"s","ς":"s","τ":"t","υ":"y","φ":"f","χ":"ch","ψ":"ps","ω":"o"}
    r = text.lower()
    r = "".join(greek.get(c, c) for c in r)
    r = re.sub(r"[^a-z0-9]+", "-", r)
    return r.strip("-")

def eur(n):
    """Format number as € with Greek thousands separator."""
    if not n or n != n: return "—"
    n = int(round(float(n)))
    return "€" + f"{n:,}".replace(",", ".")

def parse_flags(flag_str):
    """Convert scorer semicolon-delimited flag string to structured list."""
    if not flag_str or str(flag_str) in ("", "nan"):
        return []
    flags = []
    for f in str(flag_str).split("; "):
        f = f.strip()
        if not f:
            continue
        if m := re.match(r"award (\d+)% above estimate", f):
            flags.append(["o", m.group(1)])
        elif "negotiated without publication" in f:
            flags.append(["n", "1" if "medicine" in f else "0"])
        elif m := re.match(r"open tender with only (\d+) days to bid", f):
            flags.append(["w", m.group(1)])
        elif m := re.match(r"winner has (\d+) awards and (\d+)%", f):
            flags.append(["c", m.group(1), m.group(2)])
        elif "3+ summary awards" in f:
            flags.append(["s"])
        elif m := re.match(r"DATA: award is (\d+)x", f):
            flags.append(["d", m.group(1)])
        elif "DATA: no estimate" in f:
            flags.append(["d", ""])
    return flags

def norm_supplier(name):
    """Basic name normalisation: strip spaces, uppercase, remove punctuation."""
    if not name:
        return ""
    return re.sub(r"[\s\.,\-/]+", "", str(name).upper())

# ── data loading ──────────────────────────────────────────────────────────────

def load_tenders():
    path = DATA / "tenders_scored.csv"
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            rows.append(r)
    return rows

def load_awards():
    path = DATA / "all_awards.csv"
    import pandas as pd
    d = pd.read_csv(path, encoding="utf-8-sig", low_memory=False)
    d.columns = [c.strip() for c in d.columns]
    for c in ["Estimated Value", "AWARDEDCONTRVALUE"]:
        d[c] = pd.to_numeric(d[c], errors="coerce").fillna(0)
    d["AWARDDATE"] = pd.to_datetime(d["AWARDDATE"], format="mixed", dayfirst=True, errors="coerce")
    d["year"] = d["AWARDDATE"].dt.year
    d["quarter"] = d["AWARDDATE"].dt.to_period("Q").astype(str).replace("NaT", "")
    # drop placeholder suppliers (generic terms, not real supplier names)
    d = d[~d["EONAME"].astype(str).str.contains(
        r"^Αγορές|^Ηλεκτρονικές \(online\)|^Οικονομικ|^ΟΙΚΟΝΟΜΙΚ",
        regex=True, na=False)]
    return d

# ── JSON data generation ──────────────────────────────────────────────────────

def build_cases_json(tenders, awards):
    """Build cases.json from tenders_scored rows (flagged + data issues)."""
    # Build a CFTID lookup from raw awards for fields not in the scorer output
    def _safe_str(v):
        s = str(v).strip() if v == v else ""
        return "" if s in ("nan", "None", "") else s

    extra = {}
    for cftid, grp in awards.groupby("CFTID"):
        row0 = grp.iloc[0]
        extra[str(cftid)] = {
            "cpv": _safe_str(row0.get("CPVCODES", "")),
            "eu":  _safe_str(row0.get("EU funding", "")),
            "thr": _safe_str(row0.get("Above or Below threshold", "")),
            "pub": _safe_str(row0.get("Date Published", "")),
            "dl":  _safe_str(row0.get("Tenders Submission Deadline", "")),
            "nw":  _safe_str(row0.get("EOs number", "")),
            "ca":  _safe_str(row0.get("CA_TYPE_EL", "")),
        }

    cases = []
    total = 0
    for r in tenders:
        total += 1
        score = int(float(r.get("score") or 0))
        is_err = r.get("data_issue", "").strip().lower() in ("true", "1")
        flags = parse_flags(r.get("flags", ""))
        if score == 0 and not is_err:
            continue  # skip unflagged clean tenders
        v = float(r.get("awarded") or 0)
        e = float(r.get("estimate") or 0)
        d_raw = str(r.get("award_date", ""))
        # parse ISO or dd-mm-yyyy into YYYY-MM-DD
        d_iso = ""
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
            try:
                d_iso = datetime.strptime(d_raw[:19], fmt[:len(d_raw[:19])]).strftime("%Y-%m-%d")
                break
            except Exception:
                pass
        ex = extra.get(str(r.get("CFTID", "")), {})
        # winners: comma-separated list from scorer, strip to dedupe
        all_winners = [w.strip() for w in str(r.get("winners", "")).split(",") if w.strip()]
        cftid_val = r.get("CFTID", "")
        cases.append({
            "i":  cftid_val,
            "s":  score if not is_err else 0,
            "a":  r.get("authority", ""),
            "t":  r.get("title", ""),
            "f":  flags,
            "v":  v,
            "e":  e,
            "d":  d_iso,
            "w":  r.get("main_winner", ""),
            "ww": all_winners,
            "p":  r.get("procedure", ""),
            "ct": r.get("contract_type", ""),
            "x":  is_err,
            "cpv": ex.get("cpv", ""),
            "eu":  ex.get("eu", ""),
            "thr": ex.get("thr", ""),
            "pub": ex.get("pub", ""),
            "dl":  ex.get("dl", ""),
            "nw":  ex.get("nw", ""),
            "ca":  ex.get("ca", ""),
            "eproc": f"https://www.eprocurement.gov.cy/epps/cft/listContractDocuments.do?resourceId={cftid_val}" if cftid_val else "",
        })
    return {"meta": {"total": total, "as_of": AS_OF}, "cases": cases}

def build_overview_json(awards):
    """Build money overview data."""
    import numpy as np
    # exclude data-error records
    clean = awards[awards["AWARDEDCONTRVALUE"] < 50_000_000]  # crude cap

    by_year = (clean.groupby("year")["AWARDEDCONTRVALUE"]
               .sum().dropna().sort_index()
               .apply(lambda x: round(float(x), 2)))
    by_year = {str(int(k)): v for k, v in by_year.items() if 2000 <= k <= 2030}

    top_bodies = (clean.groupby("ORGANIZATIONNAME")["AWARDEDCONTRVALUE"]
                  .sum().sort_values(ascending=False).head(20))
    top_bodies = [{"name": k, "total": round(float(v), 2)}
                  for k, v in top_bodies.items()]

    top_awards = (clean.groupby("CFTID").agg(
                      auth=("ORGANIZATIONNAME", "first"),
                      title=("CFTTITLE", "first"),
                      total=("AWARDEDCONTRVALUE", "sum"),
                      date=("AWARDDATE", "max")).sort_values("total", ascending=False).head(20))
    top_awards = [{"auth": r.auth, "title": r.title,
                   "total": round(float(r.total), 2),
                   "date": r.date.strftime("%Y-%m-%d") if r.date == r.date else ""}
                  for _, r in top_awards.iterrows()]

    grand_total = round(float(clean["AWARDEDCONTRVALUE"].sum()), 2)
    return {"grand_total": grand_total, "by_year": by_year,
            "top_bodies": top_bodies, "top_awards": top_awards}

def build_municipality_data(awards, tenders_map):
    """Build per-municipality JSON data files. Returns list of summary dicts."""
    munis_raw = awards[awards["ORGANIZATIONNAME"].apply(_is_dimos)]
    # exclude suspected data errors (ratio > 20)
    munis_raw = munis_raw[munis_raw["AWARDEDCONTRVALUE"] < 50_000_000]

    summaries = []
    for auth, grp in munis_raw.groupby("ORGANIZATIONNAME"):
        if len(grp) < 1:
            continue
        total = float(grp["AWARDEDCONTRVALUE"].sum())
        n_tenders = grp["CFTID"].nunique()
        n_suppliers = grp["EONAME"].nunique()
        n_neg = grp[grp["Procedure El"].str.contains("Διαπραγμάτευση", na=False)]["CFTID"].nunique()
        neg_pct = round(n_neg / n_tenders, 4) if n_tenders > 0 else 0
        slug = slugify(auth)

        # top 10 suppliers by amount
        sup = (grp.groupby("EONAME")["AWARDEDCONTRVALUE"]
               .sum().sort_values(ascending=False).head(10))
        top10 = [{"name": k, "slug": slugify(k), "total": round(float(v), 2),
                  "n": int(grp[grp["EONAME"] == k]["CFTID"].nunique()),
                  "share": round(float(v) / total, 4) if total > 0 else 0}
                 for k, v in sup.items()]
        top3_share = round(sum(x["share"] for x in top10[:3]), 4)

        # concentration by quarter
        by_q = {}
        for q, qgrp in grp.groupby("quarter"):
            if not q or q == "":
                continue
            qtot = float(qgrp["AWARDEDCONTRVALUE"].sum())
            if qtot == 0:
                continue
            qtop3 = (qgrp.groupby("EONAME")["AWARDEDCONTRVALUE"]
                     .sum().sort_values(ascending=False).head(3).sum())
            by_q[str(q)] = round(float(qtop3) / qtot, 4)
        by_quarter = [{"q": k, "share": v} for k, v in sorted(by_q.items())]

        # repeat winners (3+ awards in any 12-month window; simplified: total count)
        win_counts = grp.groupby("EONAME").agg(
            n=("CFTID", "nunique"),
            total=("AWARDEDCONTRVALUE", "sum"),
            n_summary=("Procedure El", lambda s: s.str.contains("Συνοπτική", na=False).sum()),
            n_neg=("Procedure El", lambda s: s.str.contains("Διαπραγμάτευση", na=False).sum()),
        )
        repeat = win_counts[win_counts["n"] >= 3].sort_values("total", ascending=False).head(15)
        repeat_list = [{"name": k, "n": int(r["n"]),
                        "n_summary": int(r["n_summary"]), "n_neg": int(r["n_neg"]),
                        "total": round(float(r["total"]), 2)}
                       for k, r in repeat.iterrows()]

        # last-12-months stats
        import pandas as pd
        cutoff = pd.Timestamp.now(tz="UTC").tz_localize(None) - pd.Timedelta(days=365)
        grp12 = grp[grp["AWARDDATE"] >= cutoff] if "AWARDDATE" in grp.columns else grp.iloc[0:0]
        l12_total = float(grp12["AWARDEDCONTRVALUE"].sum())
        l12_n = int(grp12["CFTID"].nunique())
        l12_sup = int(grp12["EONAME"].nunique())
        if l12_total > 0 and l12_n > 0:
            top3_12 = (grp12.groupby("EONAME")["AWARDEDCONTRVALUE"]
                       .sum().sort_values(ascending=False).head(3).sum())
            l12_top3 = round(float(top3_12) / l12_total, 4)
        else:
            l12_top3 = 0.0
        last_12m = {"total": round(l12_total, 2), "n_awards": l12_n,
                    "n_suppliers": l12_sup, "top3_share": l12_top3}

        # flagged cases for this municipality (from tenders_map)
        cases = [c for c in tenders_map if c.get("a") == auth and
                 (c.get("s", 0) > 0 or c.get("x"))]
        cases = sorted(cases, key=lambda c: c.get("d", ""), reverse=True)[:50]

        muni_data = {
            "name": auth, "slug": slug, "total": round(total, 2),
            "n_tenders": n_tenders, "n_suppliers": n_suppliers,
            "top3_share": top3_share, "top10": top10,
            "by_quarter": by_quarter, "repeat": repeat_list,
            "cases": cases, "last_12m": last_12m,
            "neg_pct": neg_pct,
        }

        summaries.append({
            "name": auth, "slug": slug, "total": round(total, 2),
            "n_tenders": n_tenders, "n_suppliers": n_suppliers,
            "top3_share": top3_share,
            "top_supplier": top10[0]["name"] if top10 else "",
            "is_dimos": _is_dimos(auth),
            "last_12m": last_12m,
            "neg_pct": neg_pct,
        })

        # write per-municipality JSON
        (DOCS / "data" / "muni").mkdir(parents=True, exist_ok=True)
        (DOCS / "data" / "muni" / f"{slug}.json").write_text(
            json.dumps(muni_data, ensure_ascii=False), encoding="utf-8")

    summaries.sort(key=lambda x: x["total"], reverse=True)
    return summaries

# ── shared HTML fragments ─────────────────────────────────────────────────────

SHARED_CSS = r"""
:root{color-scheme:light dark;
  --bg:light-dark(#ffffff,#121416);--ink:light-dark(#13181c,#eceef0);
  --mute:light-dark(#5a6570,#9aa4ad);--line:light-dark(#e3e6e9,#2a2f34);
  --card:light-dark(#ffffff,#181b1e);--cu:light-dark(#b8561a,#e88a4a);
  --cu2:light-dark(#fbeee4,#3a2618);--warn:light-dark(#8a5a00,#f0c060);
  --warnbg:light-dark(#fff4d6,#33290f)}
:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);
  font:16px/1.5 Commissioner,"Segoe UI",system-ui,sans-serif;overflow-x:clip}
a{color:var(--cu);text-decoration:none}a:hover{text-decoration:underline}
/* nav */
.nav{background:var(--card);border-bottom:1px solid var(--line);
  display:flex;align-items:center;gap:0;padding:0 max(4vw,16px);min-height:52px;
  position:sticky;top:0;z-index:10}
.nav-brand{font-weight:800;font-size:15px;color:var(--ink);white-space:nowrap;
  padding:12px 20px 12px 0;border-right:1px solid var(--line);margin-right:8px;flex-shrink:0}
.nav-brand:hover{text-decoration:none;color:var(--cu)}
.nav-links{display:flex;flex-wrap:wrap;gap:0;overflow:hidden}
.nav-burger{display:none;background:none;border:none;cursor:pointer;
  padding:10px 0 10px 12px;font-size:24px;line-height:1;color:var(--ink);
  margin-left:auto;flex-shrink:0}
.nav-link{font-size:14px;font-weight:500;color:var(--mute);padding:16px 12px;
  white-space:nowrap;border-bottom:2px solid transparent}
.nav-link:hover{color:var(--ink);text-decoration:none}
.nav-link.active{color:var(--cu);border-bottom-color:var(--cu)}
/* layout */
.wrap{max-width:1240px;margin:0 auto;padding:clamp(20px,3vw,40px) max(4vw,16px) 48px}
/* headers */
.page-header{border-bottom:2px solid var(--ink);padding-bottom:18px;margin-bottom:28px}
.page-title{font-weight:800;font-size:clamp(28px,4vw,44px);line-height:1.05;
  letter-spacing:-.02em;margin:0;text-wrap:balance}
.page-sub{color:var(--mute);margin:8px 0 0;max-width:62ch}
/* kpis */
.kpis{display:flex;gap:28px;flex-wrap:wrap;margin-top:16px}
.kpi b{display:block;font-weight:800;font-size:28px;line-height:1;font-variant-numeric:tabular-nums}
.kpi span{color:var(--mute);font-size:14px}
.kpi.hot b{color:var(--cu)}
/* tabs */
.tabs{display:flex;gap:8px;margin:22px 0 14px;flex-wrap:wrap}
.tab{font:inherit;font-weight:600;border:1px solid var(--line);background:transparent;
  color:var(--ink);padding:10px 16px;border-radius:999px;min-height:44px;cursor:pointer}
.tab[aria-pressed=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}
/* signal bars */
.sig{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));
  gap:6px 28px;margin-bottom:18px}
.sbar{display:grid;grid-template-columns:minmax(0,1fr) 3.2em;gap:4px 10px;
  align-items:center;font:inherit;text-align:left;background:none;border:0;
  border-radius:8px;padding:8px;color:var(--ink);cursor:pointer;min-height:44px}
.sbar:hover{background:var(--cu2)}.sbar[aria-pressed=true]{background:var(--cu2);outline:2px solid var(--cu)}
.sbar .lab{font-size:15px;font-weight:500}.sbar .n{text-align:right;font-weight:800;font-variant-numeric:tabular-nums}
.sbar .tr{grid-column:1/-1;height:6px;background:var(--line);border-radius:3px;overflow:hidden}
.sbar .tr i{display:block;height:100%;background:var(--cu);border-radius:3px}
/* tools row */
.tools{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:16px}
input[type=search],select{font:inherit;font-size:16px;color:var(--ink);
  background:var(--card);border:1px solid var(--line);border-radius:10px;
  padding:10px 12px;min-height:44px}
input[type=search]{flex:1 1 260px}
input:focus-visible,select:focus-visible,button:focus-visible{outline:2px solid var(--cu);outline-offset:2px}
.count{color:var(--mute);font-size:14px;margin-left:auto}
/* case cards */
.list{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,520px),1fr));gap:14px}
.case{display:grid;grid-template-columns:64px minmax(0,1fr);gap:14px;
  background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;
  cursor:pointer;text-align:left;font:inherit;color:inherit;width:100%}
.case:hover{border-color:var(--mute)}
.score{border-radius:10px;display:grid;place-items:center;align-content:center;
  height:64px;background:var(--cu2);color:var(--cu)}
.score b{font-size:26px;font-weight:800;line-height:1}.score small{font-size:13px;color:var(--mute)}
.score.hi{background:var(--cu);color:var(--bg)}.score.hi small{color:var(--bg);opacity:.8}
.score.err{background:var(--warnbg);color:var(--warn);font-size:22px;font-weight:800}
.auth{font-size:14px;color:var(--mute);margin:0}
.ttl{font-weight:600;margin:2px 0 8px;line-height:1.35;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.open .ttl{-webkit-line-clamp:unset}
.why{display:flex;flex-direction:column;gap:4px;margin:0 0 10px;padding:0;list-style:none}
.why li{font-size:15px;padding-left:14px;position:relative}
.why li::before{content:"";position:absolute;left:0;top:.62em;width:6px;height:6px;
  border-radius:50%;background:var(--cu)}
.why li.d::before{background:var(--warn)}
.meta{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:14px;color:var(--mute)}
.meta b{color:var(--ink);font-weight:600;white-space:nowrap;font-variant-numeric:tabular-nums}
.more{display:none;margin-top:12px;padding-top:12px;border-top:1px solid var(--line);font-size:14px}
.open .more{display:block}
.more dl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:4px 14px;margin:0 0 10px}
.more dt{color:var(--mute)}.more dd{margin:0;overflow-wrap:anywhere}
.detail-dl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:6px 16px;margin:0 0 12px;font-size:13px}
.detail-dl dt{color:var(--mute);white-space:nowrap}.detail-dl dd{margin:0;overflow-wrap:anywhere;font-weight:500}
.btn{font:inherit;font-weight:600;font-size:14px;border:1px solid var(--line);
  background:var(--bg);color:var(--ink);border-radius:8px;padding:8px 12px;
  min-height:40px;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center}
.more-btn{font:inherit;font-weight:600;font-size:15px;border:1px solid var(--line);
  background:transparent;color:var(--ink);border-radius:10px;padding:12px 24px;
  min-height:44px;cursor:pointer;display:block;margin:20px auto 0;min-width:180px}
.more-btn:hover{background:var(--cu2)}
.acts{display:flex;gap:8px;flex-wrap:wrap}
.load{display:flex;justify-content:center;margin-top:20px}
.empty{color:var(--mute);padding:40px 0;text-align:center}
/* tables */
table.data{width:100%;border-collapse:collapse;margin:16px 0;font-size:15px}
table.data th{font-weight:600;text-align:left;padding:10px 12px;
  border-bottom:2px solid var(--ink);font-size:13px;color:var(--mute);text-transform:uppercase;letter-spacing:.04em}
table.data td{padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:top}
table.data tr:hover td{background:var(--cu2)}
table.data .num{text-align:right;font-variant-numeric:tabular-nums;font-weight:600}
table.data .pct{text-align:right;color:var(--mute);font-size:14px}
/* bar in table */
.bar-cell{display:flex;align-items:center;gap:8px;min-width:80px}
.bar-cell .bar{flex:1;height:6px;background:var(--line);border-radius:3px;overflow:hidden;min-width:40px}
.bar-cell .bar i{display:block;height:100%;background:var(--cu);border-radius:3px}
/* municipality card grid */
.muni-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,340px),1fr));gap:14px;margin-top:20px}
.muni-card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;
  display:block;color:var(--ink);transition:border-color .15s}
.muni-card:hover{border-color:var(--cu);text-decoration:none}
.muni-name{font-weight:700;font-size:17px;margin:0 0 12px}
.muni-stats{display:flex;flex-direction:column;gap:4px}
.muni-stat{display:flex;justify-content:space-between;font-size:14px}
.muni-stat .l{color:var(--mute)}.muni-stat .r{font-weight:600;font-variant-numeric:tabular-nums}
.conc-badge{display:inline-block;padding:3px 8px;border-radius:6px;font-size:13px;font-weight:600;margin-top:8px}
.conc-hi{background:var(--cu);color:var(--bg)}.conc-mid{background:var(--cu2);color:var(--cu)}.conc-lo{background:var(--line);color:var(--mute)}
.badge{display:inline-block;padding:2px 7px;border-radius:4px;font-size:11px;font-weight:600;background:var(--line);color:var(--mute)}
.neg-badge{background:#fff3cd;color:#7a4f00}
/* section heads */
h2.section{font-size:20px;font-weight:800;margin:36px 0 14px;padding-top:28px;
  border-top:1px solid var(--line)}
h2.section:first-of-type{border-top:none;padding-top:0;margin-top:0}
/* footer */
.footer{border-top:1px solid var(--line);margin-top:40px;padding:20px max(4vw,16px)}
.footer p{color:var(--mute);font-size:14px;margin:0 0 4px;max-width:80ch}
.disclaimer{font-style:italic}
/* note box */
.note{margin-top:28px;padding:14px 16px;border-radius:10px;background:var(--cu2);
  color:var(--mute);font-size:14px;max-width:72ch}
/* year bars in overview */
.year-row{display:grid;grid-template-columns:60px minmax(0,1fr) 140px;gap:0 14px;
  align-items:center;padding:6px 0;border-bottom:1px solid var(--line)}
.year-row .yr{font-weight:600;font-size:15px}
.year-row .bar{height:14px;background:var(--cu);border-radius:4px;min-width:2px}
.year-row .amt{text-align:right;font-variant-numeric:tabular-nums;font-size:15px;font-weight:600}
/* hero two-column layout (title left, kpis right) */
.hero-cols{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:16px 32px;align-items:end}
/* responsive */
@media(max-width:700px){
  .kpis{gap:20px}.kpi b{font-size:24px}.count{margin-left:0;width:100%}
  .nav-brand{font-size:13px;padding-right:12px;margin-right:4px}
}
@media(max-width:640px){
  .nav{flex-wrap:wrap;padding:0 12px;gap:0}
  .nav-brand{border-right:none;padding-right:0;margin-right:0}
  .nav-burger{display:flex;align-items:center}
  .nav-links{display:none;flex-direction:column;width:100%;
    border-top:1px solid var(--line);padding:4px 0 8px;overflow:visible;flex-wrap:nowrap}
  .nav.open .nav-links{display:flex}
  .nav-link{padding:11px 4px;font-size:15px;border-bottom:2px solid transparent}
}
@media(max-width:600px){
  /* hero stacks vertically so subtitle never word-wraps */
  .hero-cols{grid-template-columns:1fr;gap:12px;align-items:start}
  /* kpis become 2×2 grid */
  .kpis{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:4px}
  .kpi b{font-size:22px}.kpi span{font-size:12px}
  .tabs{margin:16px 0 8px;gap:6px}.tab{padding:8px 12px;font-size:15px}
  .sig{gap:0;margin-bottom:10px}.sbar{min-height:38px;padding:5px 8px;gap:3px 10px}
  .sbar .lab{font-size:14px}.sbar .tr{height:4px}
  /* year bars narrower amount column */
  .year-row{grid-template-columns:48px minmax(0,1fr) 100px;gap:0 10px}
  .year-row .amt{font-size:13px}
  /* table cells compact */
  table.data th,table.data td{padding:8px 8px}
}
@media(max-width:420px){
  .case{grid-template-columns:52px minmax(0,1fr);padding:14px;gap:12px}.score{height:52px}
  .score b{font-size:22px}
  /* tables scroll horizontally */
  table.data{display:block;overflow-x:auto;-webkit-overflow-scrolling:touch}
  /* more-btn full width */
  .more-btn{width:100%}
}
"""

GOOGLE_FONTS = '<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Commissioner:wght@400;500;600;800&display=swap">'


def nav_html(active="contracts"):
    items = [
        ("home", f"{SITE_ROOT}/", "Αρχική"),
        ("municipalities", f"{SITE_ROOT}/municipality/", "Δήμοι"),
        ("contracts", f"{SITE_ROOT}/contracts.html", "Αναθέσεις"),
        ("suppliers", f"{SITE_ROOT}/supplier/", "Ανάδοχοι"),
        ("method", f"{SITE_ROOT}/method.html", "Πληροφορίες"),
    ]
    links = "".join(
        f'<a href="{href}" class="nav-link{" active" if k == active else ""}">{label}</a>'
        for k, href, label in items
    )
    return (
        f'<nav class="nav" id="site-nav">'
        f'<a href="{SITE_ROOT}/" class="nav-brand">Πού πάει το δημόσιο χρήμα;</a>'
        f'<button class="nav-burger" aria-label="Μενού" aria-expanded="false"'
        f' onclick="var n=document.getElementById(\'site-nav\'),o=n.classList.toggle(\'open\');'
        f'this.setAttribute(\'aria-expanded\',o);this.textContent=o?\'✕\':\'☰\'">☰</button>'
        f'<div class="nav-links" id="nav-links">{links}</div>'
        f'<script>document.getElementById("nav-links").addEventListener("click",function(e){{'
        f'if(e.target.classList.contains("nav-link")){{'
        f'var n=document.getElementById("site-nav");'
        f'n.classList.remove("open");'
        f'var b=n.querySelector(".nav-burger");if(b){{b.textContent="☰";b.setAttribute("aria-expanded","false");}}'
        f'}}}});</script>'
        f'</nav>'
    )


def page_shell(title, body, active_nav="contracts", *,
               description="", canonical="", extra_head="", extra_foot="", root_rel=""):
    css_path = f"{root_rel}style.css"
    desc = esc(description or DEFAULT_DESC)
    full_title = esc(title) + " · CySpend"
    canon = canonical or SITE_URL
    og_image = f"{SITE_URL}/og-image.png"
    return f"""<!DOCTYPE html>
<html lang="el">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{full_title}</title>
<meta name="description" content="{desc}">
<link rel="canonical" href="{canon}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="CySpend">
<meta property="og:title" content="{full_title}">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="{canon}">
<meta property="og:locale" content="el_CY">
<meta property="og:image" content="{og_image}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{full_title}">
<meta name="twitter:description" content="{desc}">
<meta name="twitter:image" content="{og_image}">
{GOOGLE_FONTS}
<link rel="stylesheet" href="{css_path}">
<script>const SR={json.dumps(SITE_ROOT)};</script>
{extra_head}
</head>
<body>
{nav_html(active_nav)}
<main>
<div class="wrap">
{body}
</div>
</main>
<footer class="footer">
<p>Δεδομένα: <a href="https://data.gov.cy/el/dataset/780">data.gov.cy</a>, Γενικό Λογιστήριο, άδεια CC BY 4.0.
Τελευταία ενημέρωση: {AS_OF}. <a href="{SITE_ROOT}/method.html">Μεθοδολογία</a> ·
<a href="https://github.com/mtouloup/cy-spending-watch/issues">Αναφορά προβλήματος</a>.</p>
<p class="disclaimer">Η βαθμολογία δείχνει τι αξίζει να ελεγχθεί πρώτα· δεν αποτελεί απόδειξη παρατυπίας.</p>
<p style="margin-top:8px">Developed by <a href="https://menova.digital" target="_blank" rel="noopener">Menova Digital</a></p>
</footer>
{extra_foot}
</body>
</html>"""

# ── page builders ─────────────────────────────────────────────────────────────

CASE_JS = r"""
{
const SIG={
  o:{l:'Ανάθεση πάνω από την εκτίμηση'},
  n:{l:'Διαπραγμάτευση χωρίς δημοσίευση'},
  c:{l:'Συγκέντρωση σε έναν ανάδοχο'},
  s:{l:'Πιθανός κατακερματισμός'},
  w:{l:'Πολύ σύντομη προθεσμία'}
};
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur=n=>'€'+Math.round(n).toLocaleString('el-GR');
const dt=s=>{if(!s)return'—';const[y,m,d]=s.split('-');return d+'/'+m+'/'+y};
const why=f=>{switch(f[0]){
  case 'o':return 'Ανάθεση '+f[1]+'% πάνω από την εκτίμηση';
  case 'n':return 'Διαπραγμάτευση χωρίς δημοσίευση'+(f[1]==='1'?' (φάρμακο, συνήθως μοναδικός προμηθευτής)':'');
  case 'w':return 'Ανοικτός διαγωνισμός με μόνο '+f[1]+' ημέρες για προσφορές';
  case 'c':return 'Ο ανάδοχος έχει '+f[1]+' αναθέσεις και το '+f[2]+'% της δαπάνης του φορέα';
  case 's':return '3+ συνοπτικές αναθέσεις στον ίδιο ανάδοχο, ίδια κατηγορία CPV, μέσα σε 60 ημέρες';
  case 'd':return f[1]?'Πιθανό λάθος καταχώρισης: η ανάθεση είναι '+f[1]+'× την εκτίμηση':'Δεν δηλώθηκε εκτίμηση για μεγάλη ανάθεση';
}return f[0]};

let ALL=[],view='sig',sig=null,shown=30;
const $=id=>document.getElementById(id);
const META=window._META||{total:0,as_of:''};

function kpis(){
  const flagged=ALL.filter(r=>!r.x).length,errs=ALL.filter(r=>r.x).length,
        multi=ALL.filter(r=>!r.x&&r.f.length>=2).length;
  $('kpis').innerHTML=[
    [META.total.toLocaleString('el-GR'),'διαγωνισμοί (σύνολο)'],
    [flagged.toLocaleString('el-GR'),'με σήμα ελέγχου',1],
    [multi,'με 2+ σήματα'],
    [errs,'πιθανά λάθη δεδομένων']
  ].map(k=>'<div class="kpi'+(k[2]?' hot':'')+'"><b>'+esc(k[0])+'</b><span>'+esc(k[1])+'</span></div>').join('');
}
function bars(){
  if(view==='err'){$('sig').innerHTML='';return}
  const base=ALL.filter(r=>!r.x);
  const cnt=Object.fromEntries(Object.keys(SIG).map(k=>[k,base.filter(r=>r.f.some(f=>f[0]===k)).length]));
  const max=Math.max(...Object.values(cnt),1);
  $('sig').innerHTML=Object.keys(SIG).map(k=>`<button class="sbar" data-k="${k}" aria-pressed="${sig===k}"><span class="lab">${esc(SIG[k].l)}</span><span class="n">${cnt[k].toLocaleString('el-GR')}</span><span class="tr"><i style="width:${(cnt[k]/max*100).toFixed(1)}%"></i></span></button>`).join('');
}
function rows(){
  const q=$('q').value.trim().toLowerCase();
  const yr=$('fyear').value;
  const proc=$('fproc').value;
  let r=ALL.filter(x=>view==='err'?x.x:!x.x);
  if(sig&&view==='sig')r=r.filter(x=>x.f.some(f=>f[0]===sig));
  if(q)r=r.filter(x=>(x.a+' '+x.w+' '+x.t+' '+x.i).toLowerCase().includes(q));
  if(yr)r=r.filter(x=>x.d&&x.d.startsWith(yr));
  if(proc){
    if(proc==='neg')r=r.filter(x=>x.p&&x.p.includes('Διαπραγμάτευση'));
    else if(proc==='open')r=r.filter(x=>x.p&&x.p.includes('Ανοικτή'));
    else if(proc==='summary')r=r.filter(x=>x.p&&x.p.includes('Συνοπτική'));
  }
  const k=$('sort').value;
  r=[...r].sort(k==='v'?(a,b)=>b.v-a.v:k==='d'?(a,b)=>b.d.localeCompare(a.d):(a,b)=>b.s-a.s||b.v-a.v);
  return r;
}
function card(r){
  const sc=r.x?'<div class="score err" aria-label="Πιθανό λάθος">!</div>':
    `<div class="score${r.s>=25?' hi':''}"><b>${r.s}</b><small>/100</small></div>`;
  const est=r.e>0?eur(r.e):'—';
  // All winners list
  const winnersHtml=(r.ww&&r.ww.length>1)
    ?r.ww.map(w=>`<span style="display:block">${esc(w)}</span>`).join('')
    :esc(r.w||'—');
  // CPV label (first 8 chars)
  const cpvHtml=r.cpv?`${esc(r.cpv.slice(0,8))}`:' —';
  // Date published + submission deadline
  const pubHtml=r.pub?dt(r.pub.slice(0,10).replace(/\//g,'-').replace(/(\d{2})-(\d{2})-(\d{4})/,'$3-$2-$1')):'—';
  const dlHtml=r.dl?dt(r.dl.slice(0,10).replace(/\//g,'-').replace(/(\d{2})-(\d{2})-(\d{4})/,'$3-$2-$1')):'—';
  // EU funding
  const euHtml=r.eu&&r.eu.toLowerCase().includes('ναι')?'<span style="color:#2a9d5c;font-weight:700">Ναι</span>':'Όχι / άγνωστο';
  // threshold
  const thrHtml=r.thr?esc(r.thr):'—';
  // number of winners
  const nwHtml=r.nw||'—';
  return `<article class="case" tabindex="0" data-i="${esc(r.i)}">${sc}<div>
<p class="auth">${esc(r.a)}</p><p class="ttl">${esc(r.t)}</p>
<ul class="why">${r.f.map(f=>`<li class="${f[0]==='d'?'d':''}">${esc(why(f))}</li>`).join('')}</ul>
<div class="meta"><span>Ανάθεση <b>${eur(r.v)}</b></span><span>Εκτίμηση <b>${est}</b></span><span><b>${dt(r.d)}</b></span></div>
<div class="more">
<h3 style="font-size:14px;font-weight:700;margin:0 0 10px;color:var(--mute);text-transform:uppercase;letter-spacing:.04em">Πλήρη στοιχεία σύμβασης</h3>
<dl class="detail-dl">
  <dt>Ανάδοχος / Ανάδοχοι</dt><dd>${winnersHtml}</dd>
  <dt>Αριθμός αναδόχων</dt><dd>${nwHtml}</dd>
  <dt>Αναθέτουσα αρχή</dt><dd>${esc(r.a)}</dd>
  <dt>Είδος αρχής</dt><dd>${esc(r.ca||'—')}</dd>
  <dt>Αντικείμενο σύμβασης</dt><dd>${esc(r.t||'—')}</dd>
  <dt>Είδος σύμβασης</dt><dd>${esc(r.ct||'—')}</dd>
  <dt>Κωδικός CPV</dt><dd>${cpvHtml}</dd>
  <dt>Διαδικασία ανάθεσης</dt><dd>${esc(r.p||'—')}</dd>
  <dt>Ανώτατο / Κατώτατο όριο</dt><dd>${thrHtml}</dd>
  <dt>Εκτιμώμενη αξία</dt><dd>${est}</dd>
  <dt>Αξία ανάθεσης</dt><dd><b>${eur(r.v)}</b></dd>
  <dt>Ημ/νία ανάθεσης</dt><dd>${dt(r.d)}</dd>
  <dt>Ημ/νία δημοσίευσης</dt><dd>${pubHtml}</dd>
  <dt>Προθεσμία υποβολής</dt><dd>${dlHtml}</dd>
  <dt>Χρηματοδότηση ΕΕ</dt><dd>${euHtml}</dd>
  <dt>Αρ. CfT</dt><dd>${esc(r.i)}</dd>
</dl>
<div class="acts"><button class="btn cp" data-i="${esc(r.i)}">Αντιγραφή αρ. CfT</button>${r.eproc?`<a href="${esc(r.eproc)}" target="_blank" rel="noopener" class="btn" style="text-decoration:none;margin-left:8px">Έγγραφα eProcurement ↗</a>`:''}</div>
</div>
</div></article>`;
}
function render(){
  const r=rows();
  $('count').textContent=r.length.toLocaleString('el-GR')+(r.length===1?' υπόθεση':' υποθέσεις');
  $('list').innerHTML=r.length?r.slice(0,shown).map(card).join(''):'<p class="empty">Καμία υπόθεση με αυτά τα φίλτρα.</p>';
  $('moreBtn').hidden=r.length<=shown;
}
function setView(v){view=v;sig=null;shown=30;$('tab-sig').setAttribute('aria-pressed',v==='sig');$('tab-err').setAttribute('aria-pressed',v==='err');bars();render()}
$('tab-sig').addEventListener('click',()=>setView('sig'));
$('tab-err').addEventListener('click',()=>setView('err'));
$('sig').addEventListener('click',e=>{const b=e.target.closest('.sbar');if(!b)return;sig=sig===b.dataset.k?null:b.dataset.k;shown=30;bars();render()});
$('q').addEventListener('input',()=>{shown=30;render()});
$('sort').addEventListener('change',()=>{shown=30;render()});
$('fyear').addEventListener('change',()=>{shown=30;render()});
$('fproc').addEventListener('change',()=>{shown=30;render()});
$('moreBtn').addEventListener('click',()=>{shown+=30;render()});
$('list').addEventListener('click',e=>{
  const cp=e.target.closest('.cp');
  if(cp){e.stopPropagation();try{navigator.clipboard.writeText(cp.dataset.i).then(()=>{cp.textContent='Αντιγράφηκε'},()=>{cp.textContent=cp.dataset.i})}catch(_){cp.textContent=cp.dataset.i}return}
  if(e.target.closest('a'))return;
  const c=e.target.closest('.case');if(c)c.classList.toggle('open');
});
$('list').addEventListener('keydown',e=>{if((e.key==='Enter'||e.key===' ')&&e.target.classList.contains('case')){e.preventDefault();e.target.classList.toggle('open')}});
fetch('data/cases.json').then(r=>r.json()).then(d=>{
  window._META=d.meta;ALL=d.cases;
  const years=[...new Set(d.cases.filter(c=>c.d).map(c=>c.d.slice(0,4)))].sort().reverse();
  const yr=$('fyear');years.forEach(y=>{const o=document.createElement('option');o.value=y;o.textContent=y;yr.appendChild(o)});
  kpis();bars();render();
}).catch(()=>{$('list').innerHTML='<p class="empty">Τα δεδομένα δεν φορτώθηκαν.</p>'});
}
"""


def build_index_html():
    body = """
<div class="page-header hero-cols">
<div>
<h1 class="page-title">Σήματα ελέγχου δημοσίων συμβάσεων</h1>
<p class="page-sub">Αναθέσεις της Κυπριακής Δημοκρατίας 2009–σήμερα, βαθμολογημένες ως προς το τι αξίζει να ελεγχθεί πρώτα.</p>
</div>
<div class="kpis" id="kpis"><p style="color:var(--mute);font-size:14px">Φόρτωση…</p></div>
</div>

<div class="tabs" role="group" aria-label="Προβολή">
<button class="tab" id="tab-sig" aria-pressed="true">Σήματα ελέγχου</button>
<button class="tab" id="tab-err" aria-pressed="false">Πιθανά λάθη δεδομένων</button>
</div>

<div class="sig" id="sig"></div>

<div class="tools">
<input type="search" id="q" placeholder="Αναζήτηση φορέα, αναδόχου ή τίτλου" aria-label="Αναζήτηση">
<select id="sort" aria-label="Ταξινόμηση">
<option value="d" selected>Πιο πρόσφατες</option>
<option value="s">Κατά βαθμολογία</option>
<option value="v">Κατά ποσό ανάθεσης</option>
</select>
<select id="fyear" aria-label="Έτος">
<option value="">Όλα τα έτη</option>
</select>
<select id="fproc" aria-label="Διαδικασία">
<option value="">Όλες οι διαδικασίες</option>
<option value="neg">Διαπραγμάτευση χωρίς δημοσίευση</option>
<option value="open">Ανοικτή</option>
<option value="summary">Συνοπτική</option>
</select>
<span class="count" id="count"></span>
</div>

<div class="list" id="list"><p class="empty">Φόρτωση…</p></div>
<div class="load"><button class="btn" id="moreBtn" hidden>Περισσότερες υποθέσεις</button></div>

<p class="note">Η βαθμολογία δείχνει τι αξίζει να ελεγχθεί πρώτα· δεν αποτελεί απόδειξη παρατυπίας.
Πηγή: <a href="https://data.gov.cy/el/dataset/780">data.gov.cy</a>, Γενικό Λογιστήριο, CC BY 4.0.
Τα δεδομένα δεν περιέχουν αριθμό προσφορών.
<a href="method.html">Μεθοδολογία →</a></p>
"""
    return page_shell(
        "Αξιοσημείωτες αναθέσεις",
        body, "contracts",
        description=("Αναθέσεις δημοσίων συμβάσεων Κύπρου βαθμολογημένες κατά σημεία ελέγχου — "
                     "υψηλές αμοιβές, σύντομες προθεσμίες, διαπραγματεύσεις χωρίς δημοσίευση."),
        canonical=f"{SITE_URL}/contracts.html",
        extra_foot=f"<script>{CASE_JS}</script>",
    )


def build_municipality_index_html(summaries):
    cards = []
    for m in summaries:
        if m["n_tenders"] < 3:
            continue
        conc = m["top3_share"]
        n_tenders = m["n_tenders"]
        if n_tenders >= 5:
            if conc >= 0.7:
                badge = f'<span class="conc-badge conc-hi">Συγκέντρωση {conc*100:.0f}%</span>'
            elif conc >= 0.5:
                badge = f'<span class="conc-badge conc-mid">Συγκέντρωση {conc*100:.0f}%</span>'
            else:
                badge = f'<span class="conc-badge conc-lo">Συγκέντρωση {conc*100:.0f}%</span>'
        else:
            badge = ""
        neg_pct = m.get("neg_pct", 0)
        neg_badge = (f'<span class="conc-badge conc-hi" title="Ποσοστό διαπραγμάτευσης χωρίς δημοσίευση">'
                     f'Διαπραγμ. {neg_pct*100:.0f}%</span>') if neg_pct >= 0.15 else ""
        cards.append(f"""<a href="{SITE_ROOT}/municipality/{esc(m['slug'])}.html" class="muni-card">
<p class="muni-name">{esc(m['name'])}</p>
<div class="muni-stats">
<div class="muni-stat"><span class="l">Σύνολο αναθέσεων</span><span class="r">{eur(m['total'])}</span></div>
<div class="muni-stat"><span class="l">Αναθέσεις</span><span class="r">{m['n_tenders']:,}</span></div>
<div class="muni-stat"><span class="l">Κορυφαίος ανάδοχος</span><span class="r" style="font-size:13px;text-align:right;max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{esc(m['top_supplier'][:40])}</span></div>
</div>
{badge}{neg_badge}
</a>""")

    body = f"""
<div class="page-header">
<h1 class="page-title">Δήμοι</h1>
<p class="page-sub">Δημόσιες συμβάσεις που κατακυρώθηκαν ανά Δήμο, 2009–σήμερα.
Τα ποσοστά συγκέντρωσης αφορούν στο μερίδιο των 3 κορυφαίων αναδόχων.</p>
</div>
<input id="muni-filter" type="search" placeholder="Αναζήτηση δήμου…"
  style="display:block;width:100%;max-width:400px;margin:0 0 20px;
         padding:9px 14px;border:1px solid var(--line);border-radius:8px;
         font-size:15px;background:var(--bg);color:var(--fg);outline:none"
  oninput="filterMunis(this.value)">
<div id="muni-grid" class="muni-grid">{"".join(cards)}</div>
<script>
function filterMunis(q){{
  q=q.toLowerCase().trim();
  document.querySelectorAll('#muni-grid .muni-card').forEach(el=>{{
    el.style.display=(!q||el.querySelector('.muni-name').textContent.toLowerCase().includes(q))?'':'none';
  }});
}}
document.getElementById('muni-filter').addEventListener('focus',function(){{this.style.borderColor='var(--cu)'}});
document.getElementById('muni-filter').addEventListener('blur',function(){{this.style.borderColor='var(--line)'}});
</script>
<p class="note">Σημείωση: τα δεδομένα καλύπτουν μερικώς ορισμένους δήμους.
Ο Δήμος Πάφου εμφανίζει π.χ. μόνο ~€181k για το 2026, ενώ η πραγματική δαπάνη είναι πολύ μεγαλύτερη.
Δήμοι που συγχωνεύθηκαν το 2024 εμφανίζονται με το ιστορικό τους όνομα.</p>
"""
    return page_shell("Δήμοι", body, "municipalities",
                      description=("Δες τις δημόσιες συμβάσεις ανά Κυπριακό δήμο — "
                                   "ποιοι ανάδοχοι επαναλαμβάνονται, πόσα δαπανώνται "
                                   "και ποιες αναθέσεις αξίζουν έλεγχο."),
                      canonical=f"{SITE_URL}/municipality/",
                      root_rel="../")


def build_municipality_page_html(slug):
    """Generate municipality page that loads its JSON dynamically."""
    extra_head = f"""<script>
const SLUG={json.dumps(slug)};
</script>"""
    muni_js = r"""
{
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur=n=>{if(!n||n===0)return'—';return'€'+Math.round(n).toLocaleString('el-GR')};
const pct=n=>Math.round(n*100)+'%';
const dt=s=>{if(!s)return'—';const[y,m,d]=s.split('-');return d+'/'+m+'/'+y};
const why=f=>{switch(f[0]){
  case 'o':return 'Ανάθεση '+f[1]+'% πάνω από εκτίμηση';
  case 'n':return 'Διαπραγμάτευση χωρίς δημοσίευση'+(f[1]==='1'?' (φάρμακο)':'');
  case 'w':return 'Ανοικτός με '+f[1]+' ημέρες για προσφορές';
  case 'c':return f[1]+' αναθέσεις, '+f[2]+'% δαπάνης φορέα';
  case 's':return '3+ συνοπτικές, ίδιος ανάδοχος + CPV, 60 ημέρες';
  case 'd':return f[1]?'Λάθος καταχώρισης: '+f[1]+'×':'Χωρίς εκτίμηση';
}return f[0]};

fetch(`../data/muni/${SLUG}.json`).then(r=>r.json()).then(d=>{
  document.getElementById('muni-name').textContent=d.name;
  document.title=d.name+' · Δημόσιες Συμβάσεις Κύπρου';

  document.getElementById('kpis').innerHTML=[
    [eur(d.total),'Σύνολο αναθέσεων'],
    [d.n_tenders.toLocaleString('el-GR'),'Αναθέσεις'],
    [d.n_suppliers.toLocaleString('el-GR'),'Ανάδοχοι'],
    [pct(d.top3_share),'Μερίδιο κορυφαίων 3',d.top3_share>=0.6?1:0],
  ].map(k=>'<div class="kpi'+(k[2]?' hot':'')+'"><b>'+esc(k[0])+'</b><span>'+esc(k[1])+'</span></div>').join('');

  if(d.last_12m){
    const l=d.last_12m;
    let s;
    if(l.n_awards<10){
      s=`Τους τελευταίους 12 μήνες καταγράφονται μόνο <b>${l.n_awards}</b> αναθέσεις — δεν επαρκούν για συμπεράσματα.`;
    } else {
      const pct12=Math.round(l.top3_share*100);
      s=`Τους τελευταίους 12 μήνες, <b>${esc(d.name)}</b> ανέθεσε <b>${eur(l.total)}</b> `+
        `σε ${l.n_suppliers} εταιρεί${l.n_suppliers===1?'α':'ες'}, `+
        `με τους 3 κορυφαίους να λαμβάνουν <b>${pct12}%</b>.`;
    }
    document.getElementById('summary-12m').innerHTML=s;
  }

  const maxSup=Math.max(...d.top10.map(x=>x.total),1);
  document.getElementById('top10').innerHTML='<table class="data"><thead><tr><th>#</th><th>Ανάδοχος</th><th class="num">Ποσό</th><th class="pct">Μερίδιο</th><th></th></tr></thead><tbody>'+
    d.top10.map((s,i)=>`<tr><td>${i+1}</td><td><a href="${SR}/supplier/${esc(s.slug)}.html#auth=${encodeURIComponent(d.name)}" style="color:var(--cu);text-decoration:none;font-weight:600">${esc(s.name)}</a></td><td class="num">${eur(s.total)}</td><td class="pct">${pct(s.share)}</td><td><div class="bar-cell"><div class="bar"><i style="width:${(s.total/maxSup*100).toFixed(1)}%"></i></div></div></td></tr>`).join('')+'</tbody></table>';

  if(d.repeat && d.repeat.length){
    document.getElementById('repeat').innerHTML='<table class="data"><thead><tr><th>Ανάδοχος</th><th class="num">Αναθέσεις</th><th class="num">Συνοπτικές</th><th class="num">Διαπραγμ.</th><th class="num">Σύνολο</th></tr></thead><tbody>'+
      d.repeat.map(r=>`<tr><td>${esc(r.name)}</td><td class="num">${r.n}</td><td class="num">${r.n_summary}</td><td class="num">${r.n_neg}</td><td class="num">${eur(r.total)}</td></tr>`).join('')+'</tbody></table>';
  } else {
    document.getElementById('repeat').innerHTML='<p style="color:var(--mute)">Δεν βρέθηκαν επαναλαμβανόμενοι ανάδοχοι (3+ αναθέσεις).</p>';
  }

  if(d.cases && d.cases.length){
    document.getElementById('cases').innerHTML=d.cases.map(r=>{
      const sc=r.x?'<div class="score err">!</div>':`<div class="score${r.s>=25?' hi':''}"><b>${r.s}</b><small>/100</small></div>`;
      const est=r.e>0?eur(r.e):'—';
      const winnersHtml=(r.ww&&r.ww.length>1)?r.ww.map(w=>`<span style="display:block">${esc(w)}</span>`).join(''):esc(r.w||'—');
      return `<article class="case" tabindex="0"><div>${sc}</div><div><p class="auth">${esc(r.a)}</p><p class="ttl">${esc(r.t)}</p><ul class="why">${r.f.map(f=>`<li class="${f[0]==='d'?'d':''}">${esc(why(f))}</li>`).join('')}</ul><div class="meta"><span>Ανάθεση <b>${eur(r.v)}</b></span><span>Εκτίμηση <b>${est}</b></span><span><b>${dt(r.d)}</b></span></div>
<div class="more"><h3 style="font-size:13px;font-weight:700;margin:0 0 8px;color:var(--mute);text-transform:uppercase;letter-spacing:.04em">Πλήρη στοιχεία</h3><dl class="detail-dl"><dt>Ανάδοχος</dt><dd>${winnersHtml}</dd><dt>Διαδικασία</dt><dd>${esc(r.p||'—')}</dd><dt>Είδος σύμβασης</dt><dd>${esc(r.ct||'—')}</dd><dt>Κωδικός CPV</dt><dd>${esc(r.cpv||'—')}</dd><dt>Χρηματοδότηση ΕΕ</dt><dd>${r.eu&&r.eu.toLowerCase().includes('ναι')?'<span style="color:#2a9d5c;font-weight:700">Ναι</span>':'Όχι / άγνωστο'}</dd><dt>Αρ. CfT</dt><dd>${esc(r.i||'—')}</dd></dl>${r.eproc?`<div class="acts" style="margin-top:10px"><a href="${esc(r.eproc)}" target="_blank" rel="noopener" class="btn" style="text-decoration:none">Έγγραφα eProcurement ↗</a></div>`:''}</div>
</div></article>`;
    }).join('');
    document.getElementById('cases').addEventListener('click',e=>{const c=e.target.closest('.case');if(c)c.classList.toggle('open')});
  } else {
    document.getElementById('cases').innerHTML='<p style="color:var(--mute)">Δεν βρέθηκαν σήματα ελέγχου για αυτόν τον δήμο.</p>';
  }
}).catch(()=>{ document.getElementById('muni-name').textContent='Σφάλμα φόρτωσης'; });
}
"""
    body = f"""
<div class="page-header">
<h1 class="page-title" id="muni-name">Φόρτωση…</h1>
<p id="summary-12m" style="font-size:15px;color:var(--mute);margin:4px 0 12px"></p>
<div class="kpis" id="kpis"></div>
</div>

<h2 class="section">Κορυφαίοι ανάδοχοι</h2>
<div id="top10"><p style="color:var(--mute)">Φόρτωση…</p></div>

<h2 class="section">Επαναλαμβανόμενοι ανάδοχοι (3+ αναθέσεις)</h2>
<div id="repeat"><p style="color:var(--mute)">Φόρτωση…</p></div>

<h2 class="section">Σήματα ελέγχου</h2>
<div class="list" id="cases"><p style="color:var(--mute)">Φόρτωση…</p></div>
<p class="note">Η βαθμολογία δείχνει τι αξίζει να ελεγχθεί πρώτα· δεν αποτελεί απόδειξη παρατυπίας.</p>
"""
    return page_shell(
        "Δήμος", body, "municipalities",
        description=("Δημόσιες συμβάσεις δήμου Κύπρου — σύνολο αναθέσεων, "
                     "κορυφαίοι ανάδοχοι και σήματα ελέγχου από το 2009."),
        canonical=f"{SITE_URL}/municipality/{slug}.html",
        extra_head=extra_head,
        extra_foot=f"<script>{muni_js}</script>",
        root_rel="../",
    )


# ── supplier pages ────────────────────────────────────────────────────────────

def build_supplier_data(awards, cases_list):
    """Build per-supplier JSON files. Returns list of summary dicts."""
    # Build cases lookup: winner → flagged cases (not data issues)
    cases_by_winner = {}
    for c in cases_list:
        if c.get("x"):
            continue
        w = c.get("w", "").strip()
        if w:
            cases_by_winner.setdefault(w, []).append(c)

    # Sum value per (supplier, tender, authority) to handle multi-lot tenders
    agg = (awards
           .groupby(["EONAME", "CFTID", "ORGANIZATIONNAME"])
           .agg(total=("AWARDEDCONTRVALUE", "sum"), year=("year", "first"))
           .reset_index())

    (DOCS / "data" / "supplier").mkdir(parents=True, exist_ok=True)
    summaries = []
    slug_seen = set()

    for name, grp in agg.groupby("EONAME"):
        name = str(name).strip()
        if not name or name == "nan":
            continue
        n_tenders = grp["CFTID"].nunique()
        if n_tenders < 2:
            continue
        total = float(grp["total"].sum())
        if total < 5_000:
            continue

        n_authorities = grp["ORGANIZATIONNAME"].nunique()

        by_auth = (grp.groupby("ORGANIZATIONNAME")
                   .agg(total=("total", "sum"), n=("CFTID", "nunique"))
                   .sort_values("total", ascending=False)
                   .head(10))
        by_authority = [
            {"name": str(auth), "total": float(row["total"]), "n": int(row["n"])}
            for auth, row in by_auth.iterrows()
        ]
        top_authority = by_authority[0]["name"] if by_authority else ""

        by_year = {}
        for y, ygrp in grp.groupby("year"):
            try:
                by_year[int(y)] = float(ygrp["total"].sum())
            except Exception:
                pass

        slug = slugify(name)
        if slug in slug_seen:
            import hashlib
            slug = slug + "-" + hashlib.md5(name.encode()).hexdigest()[:4]
        slug_seen.add(slug)

        # Solo-client indicator
        top_share = round(by_authority[0]["total"] / total, 4) if by_authority and total > 0 else 0
        solo_client = top_share >= 0.80

        # Procedure breakdown
        raw_name_grp = awards[awards["EONAME"] == name]
        proc_counts = {}
        for proc, cnt in raw_name_grp["Procedure El"].value_counts().items():
            if proc and str(proc) not in ("", "nan"):
                key = "neg" if "Διαπραγμάτευση" in str(proc) else "open" if "Ανοικτή" in str(proc) else "other"
                proc_counts[key] = proc_counts.get(key, 0) + int(cnt)
        total_proc = sum(proc_counts.values()) or 1
        proc_breakdown = {k: round(v / total_proc, 4) for k, v in proc_counts.items()}

        # CPV breakdown: top 5 CPV categories by total value
        cpv_grp = (raw_name_grp[raw_name_grp["CPVCODES"].notna() & (raw_name_grp["CPVCODES"].astype(str) != "")]
                   .groupby("CPVCODES")["AWARDEDCONTRVALUE"].sum()
                   .sort_values(ascending=False).head(5))
        cpv_breakdown = [{"cpv": str(k)[:8], "total": round(float(v), 0)}
                         for k, v in cpv_grp.items() if v > 0]

        # Recent contracts: last 100 by award date
        recent_raw = (raw_name_grp
                      .dropna(subset=["AWARDDATE"])
                      .sort_values("AWARDDATE", ascending=False)
                      .head(100))
        recent = []
        for _, row in recent_raw.iterrows():
            dt = row["AWARDDATE"]
            dt_str = dt.strftime("%Y-%m-%d") if hasattr(dt, "strftime") and dt == dt else ""
            recent.append({
                "id": str(row.get("CFTID", "")),
                "t": str(row.get("CFTTITLE", ""))[:80],
                "a": str(row.get("ORGANIZATIONNAME", "")),
                "v": round(float(row.get("AWARDEDCONTRVALUE", 0) or 0), 0),
                "d": dt_str,
                "p": str(row.get("Procedure El", "")),
                "y": int(row["year"]) if row["year"] == row["year"] else 0,
            })

        sup_cases = cases_by_winner.get(name, [])
        (DOCS / "data" / "supplier" / f"{slug}.json").write_text(
            json.dumps({
                "name": name, "slug": slug, "total": total,
                "n_tenders": n_tenders, "n_authorities": n_authorities,
                "top_authority": top_authority, "top_share": top_share,
                "solo_client": solo_client,
                "by_authority": by_authority,
                "by_year": by_year,
                "proc_breakdown": proc_breakdown,
                "cpv_breakdown": cpv_breakdown,
                "recent": recent,
                "cases": sup_cases[:20],
            }, ensure_ascii=False), encoding="utf-8")

        summaries.append({
            "name": name, "slug": slug, "total": total,
            "n_tenders": n_tenders, "n_authorities": n_authorities,
            "top_authority": top_authority,
            "top_share": top_share, "solo_client": solo_client,
        })

    return sorted(summaries, key=lambda x: x["total"], reverse=True)


SUPPLIER_INDEX_JS = r"""
{
const eur=n=>'€'+Math.round(n).toLocaleString('el-GR');
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let ALL=[], shown=50;

function card(s){
  const soloBadge=s.solo_client?`<span class="conc-badge conc-hi" style="display:inline-block;margin-top:8px">Ένας πελάτης ${Math.round(s.top_share*100)}%</span>`:'';
  return `<a href="${SR}/supplier/${esc(s.slug)}.html" class="muni-card">
<p class="muni-name">${esc(s.name)}</p>
<div class="muni-stats">
<div class="muni-stat"><span class="l">Σύνολο αναθέσεων</span><span class="r">${eur(s.total)}</span></div>
<div class="muni-stat"><span class="l">Αναθέσεις</span><span class="r">${s.n_tenders.toLocaleString('el-GR')}</span></div>
<div class="muni-stat"><span class="l">Αναθέτουσες αρχές</span><span class="r">${s.n_authorities}</span></div>
<div class="muni-stat"><span class="l">Κύρια αρχή</span><span class="r" style="font-size:12px;text-align:right;max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc((s.top_authority||'').slice(0,45))}</span></div>
</div>${soloBadge}</a>`;
}

function rows(){
  const q=(document.getElementById('sq').value||'').toLowerCase();
  const auth=(document.getElementById('sauth').value||'').toLowerCase();
  const solo=document.getElementById('ssolo').checked;
  const sort=document.getElementById('ssort').value;
  let r=ALL;
  if(q) r=r.filter(s=>(s.name+' '+s.top_authority).toLowerCase().includes(q));
  if(auth) r=r.filter(s=>(s.top_authority||'').toLowerCase().includes(auth));
  if(solo) r=r.filter(s=>s.solo_client);
  r=[...r].sort((a,b)=>{
    if(sort==='tenders') return b.n_tenders-a.n_tenders;
    if(sort==='auths') return b.n_authorities-a.n_authorities;
    return b.total-a.total;
  });
  return r;
}

function render(){
  const r=rows();
  document.getElementById('scount').textContent=r.length.toLocaleString('el-GR')+' ανάδοχοι';
  document.getElementById('slist').innerHTML=r.length?r.slice(0,shown).map(card).join(''):'<p class="empty">Κανένας ανάδοχος με αυτά τα φίλτρα.</p>';
  document.getElementById('smoreBtn').hidden=r.length<=shown;
}

['sq','sauth','ssort'].forEach(id=>document.getElementById(id).addEventListener('input',()=>{shown=50;render()}));
document.getElementById('ssolo').addEventListener('change',()=>{shown=50;render()});
document.getElementById('smoreBtn').addEventListener('click',()=>{shown+=50;render()});
fetch(SR+'/data/suppliers.json').then(r=>r.json()).then(d=>{ALL=d;render()});
}
"""


def build_supplier_index_html():
    body = """
<div class="page-header">
<h1 class="page-title">Ανάδοχοι</h1>
<p class="page-sub">Εταιρείες και φυσικά πρόσωπα που ανέλαβαν δημόσιες συμβάσεις στην Κύπρο (2 ή περισσότερες αναθέσεις).</p>
</div>

<div class="tools" style="margin-bottom:12px;flex-wrap:wrap;gap:10px">
<input id="sq" type="search" placeholder="Αναζήτηση αναδόχου…" aria-label="Αναζήτηση αναδόχου" style="flex:2 1 220px">
<input id="sauth" type="search" placeholder="Φίλτρο αρχής…" aria-label="Φίλτρο αναθέτουσας αρχής" style="flex:2 1 180px">
<select id="ssort" aria-label="Ταξινόμηση" style="flex:0 0 auto">
  <option value="total">Κατά ποσό</option>
  <option value="tenders">Κατά αριθμό αναθέσεων</option>
  <option value="auths">Κατά αριθμό φορέων</option>
</select>
<label style="display:flex;align-items:center;gap:6px;font-size:14px;white-space:nowrap;cursor:pointer;min-height:44px">
  <input id="ssolo" type="checkbox" style="width:18px;height:18px;cursor:pointer"> Μόνο «Ένας πελάτης»
</label>
<span class="count" id="scount"></span>
</div>

<div id="slist" class="muni-grid"></div>
<button id="smoreBtn" class="more-btn" hidden>Περισσότερα</button>
"""
    return page_shell("Ανάδοχοι", body, "suppliers",
                      description=("Αναζήτησε ανάδοχο δημοσίων συμβάσεων Κύπρου — "
                                   "δες το ιστορικό αναθέσεων και σε ποιους φορείς εμφανίζεται."),
                      canonical=f"{SITE_URL}/supplier/",
                      extra_foot=f"<script>{SUPPLIER_INDEX_JS}</script>",
                      root_rel="../")


SUPPLIER_PAGE_JS = r"""
{
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur=n=>{if(!n||n===0)return'—';return'€'+Math.round(n).toLocaleString('el-GR')};
const pct=n=>Math.round(n*100)+'%';
const dt=s=>{if(!s)return'—';const[y,m,d]=s.split('-');return d+'/'+m+'/'+y};
const why=f=>{switch(f[0]){
  case 'o':return 'Ανάθεση '+f[1]+'% πάνω από εκτίμηση';
  case 'n':return 'Διαπραγμάτευση χωρίς δημοσίευση'+(f[1]==='1'?' (φάρμακο)':'');
  case 'w':return 'Ανοικτός με '+f[1]+' ημέρες για προσφορές';
  case 'c':return f[1]+' αναθέσεις, '+f[2]+'% δαπάνης φορέα';
  case 's':return '3+ συνοπτικές, ίδιος ανάδοχος + CPV, 60 ημέρες';
  case 'd':return f[1]?'Λάθος καταχώρισης: '+f[1]+'×':'Χωρίς εκτίμηση';
}return f[0]};

const CPV_LABELS={
  '03':' Γεωργία / Αλιεία','09':'Καύσιμα','14':'Ορυκτά','15':'Τρόφιμα','18':'Ένδυση',
  '22':'Έντυπα','24':'Χημικά','30':'Η/Υ & Γραφείο','31':'Ηλεκτρολογικά','32':'Ηλεκτρονικά',
  '33':'Ιατρικός εξοπλισμός','34':'Οχήματα','35':'Ασφάλεια','37':'Αθλητικά','38':'Όργανα',
  '39':'Έπιπλα','41':'Νερό','42':'Βιομηχανικά μηχανήματα','43':'Μηχανήματα ορυχείων',
  '44':'Κατασκευαστικά υλικά','45':'Κατασκευές','48':'Λογισμικό','50':'Συντήρηση',
  '51':'Εγκατάσταση','55':'Εστίαση','60':'Μεταφορές','63':'Υποστήριξη μεταφορών',
  '64':'Τηλεπικοινωνίες','65':'Δημόσια δίκτυα','66':'Χρηματοπιστωτικές υπηρεσίες',
  '70':'Ακίνητα','71':'Αρχιτεκτονική / Μηχανική','72':'ΤΠΕ υπηρεσίες','73':'Έρευνα & ανάπτυξη',
  '75':'Δημόσια διοίκηση','76':'Πετρέλαιο & αέριο','77':'Δασοκομία / Κηπουρική',
  '79':'Επαγγελματικές υπηρεσίες','80':'Εκπαίδευση','85':'Υγεία','90':'Αποκομιδή',
  '92':'Πολιτισμός','98':'Λοιπές υπηρεσίες'
};
const cpvLabel=c=>{const p=String(c).substring(0,2);return CPV_LABELS[p]||c};

let activeYear=null;
let activeAuth=null;
let recentData=[];

function renderRecent(){
  const el=document.getElementById('recent-list');
  if(!el) return;
  let rows=recentData;
  if(activeYear) rows=rows.filter(r=>r.y===activeYear);
  if(activeAuth) rows=rows.filter(r=>r.a===activeAuth);
  const authLbl=document.getElementById('recent-auth-label');
  if(authLbl) authLbl.textContent=activeAuth?' — '+activeAuth:'';
  const yearLbl=document.getElementById('recent-year-label');
  if(yearLbl) yearLbl.textContent=activeYear?' '+activeYear:'';
  if(!rows.length){el.innerHTML='<p style="color:var(--mute)">Δεν βρέθηκαν αναθέσεις'+(activeAuth?' από '+activeAuth:'')+(activeYear?' για '+activeYear:'')+' .</p>';return;}
  const procLabel=p=>{if(!p)return'';if(p.includes('Διαπραγμάτευση'))return'<span class="badge neg-badge">Διαπραγμ.</span>';if(p.includes('Ανοικτή'))return'<span class="badge">Ανοικτή</span>';return'';};
  el.innerHTML='<table class="data"><thead><tr><th>Ημερομηνία</th><th>Αντικείμενο</th><th>Αναθέτουσα αρχή</th><th class="num">Ποσό</th><th>Διαδικασία</th></tr></thead><tbody>'+
    rows.map(r=>`<tr><td>${dt(r.d)}</td><td>${esc(r.t||'—')}</td><td>${esc(r.a)}</td><td class="num">${eur(r.v)}</td><td>${procLabel(r.p)}</td></tr>`).join('')+
    '</tbody></table>';
}

function setActiveAuth(name){
  activeAuth=(activeAuth===name)?null:name;
  document.querySelectorAll('#by-auth tr[data-auth]').forEach(tr=>{
    tr.style.background=(activeAuth&&tr.dataset.auth===activeAuth)?'var(--cu2)':'';
  });
  const chip=document.getElementById('auth-filter-chip');
  if(chip){
    chip.textContent=activeAuth?'× '+activeAuth:'';
    chip.style.display=activeAuth?'inline-block':'none';
  }
  renderRecent();
  if(activeAuth){
    document.getElementById('recent-list').scrollIntoView({behavior:'smooth',block:'nearest'});
  }
}

fetch(`../data/supplier/${SLUG}.json`).then(r=>r.json()).then(d=>{
  document.getElementById('sup-name').textContent=d.name;
  document.title=d.name+' · Δημόσιες Συμβάσεις Κύπρου';

  const soloBadge=d.solo_client?`<span class="conc-badge conc-hi" title="Πάνω από ${Math.round(d.top_share*100)}% των εσόδων από έναν φορέα">Ένας πελάτης ${Math.round(d.top_share*100)}%</span>`:'';
  document.getElementById('kpis').innerHTML=[
    [eur(d.total),'Σύνολο αναθέσεων'],
    [d.n_tenders.toLocaleString('el-GR'),'Αναθέσεις'],
    [d.n_authorities,'Αναθέτουσες αρχές'],
  ].map(k=>'<div class="kpi"><b>'+esc(k[0])+'</b><span>'+esc(k[1])+'</span></div>').join('')+
  (soloBadge?`<div style="display:flex;align-items:center">${soloBadge}</div>`:'');

  // Procedure split
  const pb=d.proc_breakdown||{};
  const negPct=Math.round((pb.neg||0)*100);
  const openPct=Math.round((pb.open||0)*100);
  const otherPct=100-negPct-openPct;
  const procEl=document.getElementById('proc-split');
  if(procEl&&(negPct+openPct+otherPct>0)){
    procEl.innerHTML=`<div style="display:flex;height:18px;border-radius:4px;overflow:hidden;margin:8px 0;max-width:420px">
      ${openPct>0?`<div style="width:${openPct}%;background:#2a9d5c" title="Ανοικτή ${openPct}%"></div>`:''}
      ${negPct>0?`<div style="width:${negPct}%;background:var(--warn)" title="Διαπραγμάτευση ${negPct}%"></div>`:''}
      ${otherPct>0?`<div style="width:${otherPct}%;background:var(--mute)" title="Άλλη ${otherPct}%"></div>`:''}
    </div>
    <div style="display:flex;gap:16px;font-size:12px;color:var(--mute)">
      ${openPct>0?`<span><i style="display:inline-block;width:10px;height:10px;border-radius:2px;background:#2a9d5c;margin-right:4px"></i>Ανοικτή ${openPct}%</span>`:''}
      ${negPct>0?`<span><i style="display:inline-block;width:10px;height:10px;border-radius:2px;background:var(--warn);margin-right:4px"></i>Διαπραγμάτευση ${negPct}%</span>`:''}
      ${otherPct>0?`<span><i style="display:inline-block;width:10px;height:10px;border-radius:2px;background:var(--mute);margin-right:4px"></i>Άλλη ${otherPct}%</span>`:''}
    </div>`;
  }

  const maxAuth=Math.max(...d.by_authority.map(x=>x.total),1);
  document.getElementById('by-auth').innerHTML='<p style="font-size:12px;color:var(--mute);margin:4px 0 8px">Κάντε κλικ σε μια αρχή για να φιλτράρετε τις πρόσφατες αναθέσεις</p>'+
    '<table class="data"><thead><tr><th>#</th><th>Αναθέτουσα αρχή</th><th class="num">Ποσό</th><th class="num">Αναθέσεις</th><th></th></tr></thead><tbody>'+
    d.by_authority.map((s,i)=>`<tr data-auth="${esc(s.name)}" style="cursor:pointer" title="Φίλτρο: ${esc(s.name)}"><td>${i+1}</td><td>${esc(s.name)}</td><td class="num">${eur(s.total)}</td><td class="num">${s.n}</td><td><div class="bar-cell"><div class="bar"><i style="width:${(s.total/maxAuth*100).toFixed(1)}%"></i></div></div></td></tr>`).join('')+
    '</tbody></table>';
  document.getElementById('by-auth').addEventListener('click',e=>{
    const tr=e.target.closest('tr[data-auth]');
    if(tr) setActiveAuth(tr.dataset.auth);
  });

  if(d.by_year && Object.keys(d.by_year).length){
    const years=Object.keys(d.by_year).map(Number).sort();
    const maxY=Math.max(...years.map(y=>d.by_year[y]),1);
    document.getElementById('by-year').innerHTML=
      '<p style="font-size:12px;color:var(--mute);margin:4px 0 8px">Κάντε κλικ σε ένα έτος για να φιλτράρετε τις πρόσφατες αναθέσεις</p>'+
      '<div id="year-bars" style="display:flex;align-items:flex-end;gap:4px;height:80px;margin-top:4px">'+
      years.map(y=>{
        const h=Math.round(d.by_year[y]/maxY*72);
        return`<div class="yr-bar" data-y="${y}" title="${y}: ${eur(d.by_year[y])}" style="flex:1;display:flex;flex-direction:column;align-items:center;gap:3px;cursor:pointer"><div class="yr-bar-fill" style="width:100%;background:var(--cu);border-radius:3px 3px 0 0;height:${h}px;transition:opacity 0.15s"></div><span style="font-size:10px;color:var(--mute)">${String(y).slice(2)}</span></div>`;
      }).join('')+
      '</div>';
    document.getElementById('year-bars').addEventListener('click',e=>{
      const bar=e.target.closest('.yr-bar');
      if(!bar)return;
      const y=Number(bar.dataset.y);
      activeYear=(activeYear===y)?null:y;
      document.querySelectorAll('.yr-bar-fill').forEach(el=>{
        const py=Number(el.closest('.yr-bar').dataset.y);
        el.style.opacity=(activeYear===null||py===activeYear)?'1':'0.3';
      });
      const lbl=document.getElementById('recent-year-label');
      if(lbl) lbl.textContent=activeYear?` — ${activeYear}`:'';
      renderRecent();
    });
  } else {
    document.getElementById('by-year').innerHTML='';
  }

  // CPV breakdown
  const cpvEl=document.getElementById('cpv-breakdown');
  if(cpvEl && d.cpv_breakdown && d.cpv_breakdown.length){
    const maxCpv=Math.max(...d.cpv_breakdown.map(x=>x.total),1);
    cpvEl.innerHTML='<div style="display:flex;flex-direction:column;gap:6px">'+
      d.cpv_breakdown.map(c=>`<div style="display:grid;grid-template-columns:180px 1fr 90px;align-items:center;gap:8px;font-size:13px">
        <span style="color:var(--mute);overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(c.cpv)}">${esc(cpvLabel(c.cpv))}</span>
        <div style="background:var(--border);border-radius:3px;height:10px"><div style="width:${(c.total/maxCpv*100).toFixed(1)}%;background:var(--cu);border-radius:3px;height:100%"></div></div>
        <span class="num" style="font-size:12px">${eur(c.total)}</span>
      </div>`).join('')+
    '</div>';
  } else if(cpvEl){
    cpvEl.style.display='none';
    const hd=document.getElementById('cpv-heading');
    if(hd) hd.style.display='none';
  }

  // Recent contracts — read #auth= hash pre-filter from URL (set by municipality links)
  recentData=d.recent||[];
  const hashAuth=decodeURIComponent((location.hash.match(/[#&]auth=([^&]*)/)||[])[1]||'');
  if(hashAuth){
    activeAuth=hashAuth;
    const chip=document.getElementById('auth-filter-chip');
    if(chip){chip.textContent='× '+activeAuth;chip.style.display='inline-block';}
  }
  renderRecent();
  if(activeAuth){
    setTimeout(()=>document.getElementById('recent-list').scrollIntoView({behavior:'smooth',block:'nearest'}),200);
  }

  if(d.cases && d.cases.length){
    document.getElementById('sup-cases').innerHTML=d.cases.map(r=>{
      const sc=`<div class="score${r.s>=25?' hi':''}"><b>${r.s}</b><small>/100</small></div>`;
      const est=r.e>0?eur(r.e):'—';
      return `<article class="case" tabindex="0"><div>${sc}</div><div><p class="auth">${esc(r.a)}</p><p class="ttl">${esc(r.t)}</p><ul class="why">${r.f.map(f=>`<li>${esc(why(f))}</li>`).join('')}</ul><div class="meta"><span>Ανάθεση <b>${eur(r.v)}</b></span><span>Εκτίμηση <b>${est}</b></span><span><b>${dt(r.d)}</b></span></div>
<div class="more"><h3 style="font-size:13px;font-weight:700;margin:0 0 8px;color:var(--mute);text-transform:uppercase;letter-spacing:.04em">Πλήρη στοιχεία</h3><dl class="detail-dl"><dt>Αναθέτουσα αρχή</dt><dd>${esc(r.a||'—')}</dd><dt>Διαδικασία</dt><dd>${esc(r.p||'—')}</dd><dt>Είδος σύμβασης</dt><dd>${esc(r.ct||'—')}</dd><dt>Κωδικός CPV</dt><dd>${esc(r.cpv||'—')}</dd><dt>Χρηματοδότηση ΕΕ</dt><dd>${r.eu&&r.eu.toLowerCase().includes('ναι')?'<span style="color:#2a9d5c;font-weight:700">Ναι</span>':'Όχι / άγνωστο'}</dd><dt>Αρ. CfT</dt><dd>${esc(r.i||'—')}</dd></dl>${r.eproc?`<div class="acts" style="margin-top:10px"><a href="${esc(r.eproc)}" target="_blank" rel="noopener" class="btn" style="text-decoration:none">Έγγραφα eProcurement ↗</a></div>`:''}</div>
</div></article>`;
    }).join('');
    document.getElementById('sup-cases').addEventListener('click',e=>{const c=e.target.closest('.case');if(c)c.classList.toggle('open')});
  } else {
    document.getElementById('sup-cases').innerHTML='<p style="color:var(--mute)">Δεν βρέθηκαν σήματα ελέγχου γι\' αυτόν τον ανάδοχο.</p>';
  }
}).catch(()=>{ document.getElementById('sup-name').textContent='Σφάλμα φόρτωσης'; });
}
"""


def build_supplier_page_html(slug):
    extra_head = f"<script>const SLUG={json.dumps(slug)};</script>"
    body = """
<div class="page-header">
<h1 class="page-title" id="sup-name">Φόρτωση…</h1>
<div class="kpis" id="kpis"></div>
</div>

<h2 class="section">Τρόπος ανάθεσης</h2>
<div id="proc-split"></div>

<h2 class="section">Αναθέτουσες αρχές</h2>
<div id="by-auth"><p style="color:var(--mute)">Φόρτωση…</p></div>

<h2 class="section">Αναθέσεις ανά έτος</h2>
<div id="by-year"></div>

<h2 class="section" id="cpv-heading">Κατηγορίες CPV</h2>
<div id="cpv-breakdown"><p style="color:var(--mute)">Φόρτωση…</p></div>

<h2 class="section">Πρόσφατες αναθέσεις <span id="recent-year-label" style="color:var(--cu)"></span></h2>
<div style="margin-bottom:8px"><span id="auth-filter-chip" onclick="setActiveAuth(activeAuth)" style="display:none;cursor:pointer;background:var(--cu);color:var(--bg);padding:3px 10px;border-radius:12px;font-size:13px;font-weight:600"></span></div>
<div id="recent-list"><p style="color:var(--mute)">Φόρτωση…</p></div>

<h2 class="section">Σήματα ελέγχου</h2>
<div class="list" id="sup-cases"><p style="color:var(--mute)">Φόρτωση…</p></div>
<p class="note">Η βαθμολογία δείχνει τι αξίζει να ελεγχθεί πρώτα· δεν αποτελεί απόδειξη παρατυπίας.</p>
"""
    return page_shell("Ανάδοχος", body, "suppliers",
                      description=("Ιστορικό δημοσίων συμβάσεων αναδόχου — "
                                   "αναθέσεις ανά φορέα, έτος και κατηγορία CPV."),
                      canonical=f"{SITE_URL}/supplier/{slug}.html",
                      extra_head=extra_head,
                      extra_foot=f"<script>{SUPPLIER_PAGE_JS}</script>",
                      root_rel="../")


def build_overview_html(overview):
    by_year = overview["by_year"]
    max_yr = max(by_year.values()) if by_year else 1
    year_rows = "".join(
        f'<div class="year-row"><span class="yr">{yr}</span>'
        f'<div class="bar" style="width:{v/max_yr*100:.1f}%"></div>'
        f'<span class="amt">{eur(v)}</span></div>'
        for yr, v in sorted(by_year.items()) if 2000 <= int(yr) <= 2030
    )
    total = eur(overview["grand_total"])
    top_body_rows = "".join(
        f'<tr><td>{esc(b["name"])}</td><td class="num">{eur(b["total"])}</td></tr>'
        for b in overview["top_bodies"]
    )
    top_award_rows = "".join(
        f'<tr><td>{esc(a["auth"])}</td><td>{esc(a["title"][:60])}</td>'
        f'<td class="num">{eur(a["total"])}</td></tr>'
        for a in overview["top_awards"]
    )
    body = f"""
<div class="page-header">
<h1 class="page-title">Τα χρήματά μας</h1>
<p class="page-sub">Συνολικές αναθέσεις δημοσίων συμβάσεων Κύπρου, 2009–σήμερα.
Σύνολο (εκτός πιθανών λαθών καταχώρισης): <strong>{total}</strong>.</p>
</div>

<h2 class="section">Αναθέσεις ανά έτος</h2>
<div style="max-width:720px">{year_rows}</div>

<h2 class="section">Κορυφαίοι φορείς ανάθεσης (σύνολο)</h2>
<table class="data" style="max-width:720px"><thead><tr><th>Φορέας</th><th class="num">Σύνολο αναθέσεων</th></tr></thead>
<tbody>{top_body_rows}</tbody></table>

<h2 class="section">Μεγαλύτερες μεμονωμένες αναθέσεις</h2>
<table class="data"><thead><tr><th>Φορέας</th><th>Αντικείμενο</th><th class="num">Ποσό</th></tr></thead>
<tbody>{top_award_rows}</tbody></table>

<p class="note">Αφαιρούνται οι καταχωρίσεις με προφανή λάθη (π.χ. ανάθεση 112× την εκτίμηση).
Τα δεδομένα αφορούν αναθέσεις, όχι πληρωμές· η Κύπρος δεν δημοσιεύει δεδομένα πληρωμών ανά σύμβαση.</p>
"""
    return page_shell("Τα χρήματά μας", body, "overview",
                      description=("Συνολική εικόνα δημοσίων δαπανών Κύπρου — "
                                   "αναθέσεις ανά έτος, κορυφαίοι φορείς και μεγαλύτερες συμβάσεις."),
                      canonical=f"{SITE_URL}/overview.html")


def build_patterns_data(awards):
    """Compute key investigation patterns for the Findings page.

    Writes docs/data/patterns.json with:
      - negotiated_by_year: [{year, value, pct}]
      - threshold_clusters: [{threshold, label, below, above}]
      - top_concentrated: [{auth, supplier, total, share, years}]
      - group_totals: [{name, total, contracts}]
    """
    clean = awards[awards["AWARDEDCONTRVALUE"] < 50_000_000].copy()

    # 1. Negotiated without publication by year (2017+)
    # Deduplicate by CFTID to get one value per contract
    dedup = clean.sort_values("AWARDEDCONTRVALUE", ascending=False).drop_duplicates("CFTID")
    neg_mask = dedup["Procedure El"].str.contains("Διαπραγμάτευση χωρίς", na=False)
    year_total = (dedup.dropna(subset=["year"])
                  .groupby("year")["AWARDEDCONTRVALUE"].sum())
    year_neg = (dedup[neg_mask].dropna(subset=["year"])
                .groupby("year")["AWARDEDCONTRVALUE"].sum())
    neg_by_year = []
    for y in sorted(year_total.index):
        if y < 2017 or y > 2026:
            continue
        tot = float(year_total.get(y, 0))
        neg = float(year_neg.get(y, 0))
        pct = round(neg / tot * 100, 1) if tot > 0 else 0
        neg_by_year.append({"year": int(y), "value": round(neg, 0), "pct": pct})

    # 2. Threshold clustering — deduplicate by CFTID so each contract counts once
    # Sum all winners for the same CFTID to get total contract value
    contract_vals = (clean.groupby("CFTID")["AWARDEDCONTRVALUE"].sum())
    thresholds = [
        (5_000, "€5.000"),
        (25_000, "€25.000"),
        (60_000, "€60.000"),
    ]
    clusters = []
    for lo, label in thresholds:
        window = lo * 0.15
        below = int(((contract_vals >= lo - window) & (contract_vals < lo)).sum())
        above = int(((contract_vals >= lo) & (contract_vals < lo + window)).sum())
        clusters.append({
            "threshold": lo,
            "label": label,
            "below": below,
            "above": above,
        })

    # 3. Top concentrated authority×supplier pairs (share ≥50%, ≥3 years)
    auth_total = clean.groupby("ORGANIZATIONNAME")["AWARDEDCONTRVALUE"].sum()
    pairs_agg = (clean.groupby(["ORGANIZATIONNAME", "EONAME"])
                 .agg(total=("AWARDEDCONTRVALUE", "sum"),
                      years=("year", "nunique"))
                 .reset_index())
    pairs_agg["auth_total"] = pairs_agg["ORGANIZATIONNAME"].map(auth_total)
    pairs_agg["share"] = pairs_agg["total"] / pairs_agg["auth_total"]
    top_conc = (pairs_agg[(pairs_agg["share"] >= 0.4) & (pairs_agg["years"] >= 3)]
                .sort_values("total", ascending=False).head(20))
    concentrated = [
        {"auth": r["ORGANIZATIONNAME"], "supplier": r["EONAME"],
         "total": round(float(r["total"]), 0),
         "share": round(float(r["share"]), 4),
         "years": int(r["years"])}
        for _, r in top_conc.iterrows()
    ]

    # 4. Construction group entities (Cyfield / Iacovou)
    group_mask = clean["EONAME"].str.contains(r"CYFIELD|IACOVOU|Cyfield|Iacovou", regex=True, na=False)
    group_agg = (clean[group_mask].groupby("EONAME")
                 .agg(total=("AWARDEDCONTRVALUE", "sum"),
                      contracts=("CFTID", "nunique"))
                 .sort_values("total", ascending=False).head(10))
    group_totals = [
        {"name": k, "total": round(float(r["total"]), 0), "contracts": int(r["contracts"])}
        for k, r in group_agg.iterrows()
    ]

    result = {
        "negotiated_by_year": neg_by_year,
        "threshold_clusters": clusters,
        "top_concentrated": concentrated,
        "group_totals": group_totals,
    }
    (DOCS / "data").mkdir(parents=True, exist_ok=True)
    (DOCS / "data" / "patterns.json").write_text(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return result


PATTERNS_JS = r"""
{
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur=n=>'€'+Math.round(n).toLocaleString('el-GR');
const pct=n=>Math.round(n*100)+'%';

function drawNegChart(data){
  const canvas=document.getElementById('negChart');
  if(!canvas||!window.Chart)return;
  const labels=data.map(d=>d.year+'');
  const pcts=data.map(d=>d.pct);
  const bgColors=pcts.map(p=>p>=20?'#e34948':p>=12?'#eb6834':'#2a78d6');
  new Chart(canvas,{
    type:'bar',
    data:{labels,datasets:[{data:pcts,backgroundColor:bgColors,borderRadius:4,borderSkipped:false}]},
    options:{
      responsive:true,maintainAspectRatio:false,
      plugins:{legend:{display:false},tooltip:{callbacks:{label:ctx=>ctx.parsed.y.toFixed(1)+'% του ετήσιου spend'}}},
      scales:{
        x:{grid:{color:'rgba(128,128,128,0.15)'},ticks:{color:'#888',font:{size:12}}},
        y:{grid:{color:'rgba(128,128,128,0.15)'},ticks:{color:'#888',font:{size:11},callback:v=>v+'%'},max:40,title:{display:true,text:'% spend',color:'#888',font:{size:11}}}
      }
    }
  });
}

function drawThreshChart(data){
  const canvas=document.getElementById('threshChart');
  if(!canvas||!window.Chart)return;
  new Chart(canvas,{
    type:'bar',
    data:{
      labels:data.map(d=>d.label),
      datasets:[
        {label:'Κάτω από το όριο (±15%)',data:data.map(d=>d.below),backgroundColor:'#eb6834',borderRadius:4,borderSkipped:false},
        {label:'Πάνω από το όριο (±15%)',data:data.map(d=>d.above),backgroundColor:'#2a78d6',borderRadius:4,borderSkipped:false}
      ]
    },
    options:{
      indexAxis:'y',responsive:true,maintainAspectRatio:false,
      plugins:{legend:{display:false},tooltip:{callbacks:{label:ctx=>ctx.dataset.label+': '+ctx.parsed.x.toLocaleString('el-GR')}}},
      scales:{
        x:{grid:{color:'rgba(128,128,128,0.15)'},ticks:{color:'#888',font:{size:11}}},
        y:{grid:{display:false},ticks:{color:'#888',font:{size:13}}}
      }
    }
  });
}

function buildConcentratedTable(rows){
  const tb=document.getElementById('concBody');
  if(!tb)return;
  tb.innerHTML=rows.map(r=>{
    const cls=r.share>=0.6?'hi':r.share>=0.4?'mid':'';
    return `<tr><td>${esc(r.auth)}</td><td>${esc(r.supplier)}</td><td class="num">${r.years}</td><td class="num">${eur(r.total)}</td><td class="num pct-cell ${cls}">${pct(r.share)}</td></tr>`;
  }).join('');
}

function buildGroupTable(rows){
  const tb=document.getElementById('groupBody');
  if(!tb)return;
  const grandTotal=rows.reduce((s,r)=>s+r.total,0);
  tb.innerHTML=rows.map(r=>`<tr><td>${esc(r.name)}</td><td class="num">${r.contracts}</td><td class="num">${eur(r.total)}</td><td class="num">${(r.total/grandTotal*100).toFixed(1)}%</td></tr>`).join('');
  document.getElementById('groupTotal').textContent=eur(grandTotal);
}

fetch('data/patterns.json').then(r=>r.json()).then(d=>{
  drawNegChart(d.negotiated_by_year);
  drawThreshChart(d.threshold_clusters);
  buildConcentratedTable(d.top_concentrated);
  buildGroupTable(d.group_totals);
  /* KPIs */
  const negPeak=Math.max(...d.negotiated_by_year.map(x=>x.pct));
  const negLast=d.negotiated_by_year[d.negotiated_by_year.length-1];
  document.getElementById('negPeak').textContent=negPeak.toFixed(1)+'%';
  document.getElementById('negLast').textContent=(negLast?negLast.pct.toFixed(1)+'%':'—')+' ('+negLast?.year+')';
  const ratio25=d.threshold_clusters.find(c=>c.threshold===25000);
  if(ratio25) document.getElementById('threshRatio').textContent=(ratio25.below/ratio25.above).toFixed(2)+' : 1';
  const groupSum=d.group_totals.reduce((s,r)=>s+r.total,0);
  document.getElementById('groupSum').textContent=eur(groupSum);
}).catch(e=>{console.error(e)});
}
"""


def build_patterns_html():
    body = """
<div class="page-header">
<h1 class="page-title">Τι δείχνουν τα δεδομένα</h1>
<p class="page-sub">Μοτίβα που αξίζουν δημόσιο έλεγχο — βασισμένα στο σύνολο των δεδομένων 2009–σήμερα.</p>
</div>

<p class="note" style="margin-bottom:28px">Τα ευρήματα περιγράφουν στατιστικά μοτίβα στα δημόσια δεδομένα.
Δεν αποτελούν απόδειξη παρατυπίας. Κάθε ανώμαλη εγγραφή μπορεί να έχει νόμιμη εξήγηση και απαιτεί περαιτέρω έρευνα.</p>

<h2 class="section">1. Διαπραγμάτευση χωρίς δημοσίευση: άνοδος από το 2017</h2>
<p>Η διαπραγμάτευση χωρίς προηγούμενη δημοσίευση επιτρέπεται μόνο σε στενά καθορισμένες περιπτώσεις (επείγον, μοναδικός προμηθευτής).
Από το 2017 και μετά, το ποσοστό ανέβηκε σημαντικά σε σχέση με το μηδέν της προηγούμενης περιόδου.</p>

<div class="kpis" style="margin:16px 0 20px">
<div class="kpi hot"><b id="negPeak">…</b><span>Ανώτατο ποσοστό (2022)</span></div>
<div class="kpi"><b id="negLast">…</b><span>Τελευταίο έτος στα δεδομένα</span></div>
</div>

<div style="position:relative;width:100%;height:200px;margin-bottom:8px">
<canvas id="negChart" role="img" aria-label="Γράφημα: ποσοστό διαπραγμάτευσης χωρίς δημοσίευση ανά έτος">Φόρτωση…</canvas>
</div>
<p style="font-size:13px;color:var(--mute);margin-bottom:0">Μπλε = κάτω από 12% · Πορτοκαλί = 12–20% · Κόκκινο = άνω 20%</p>

<p style="margin-top:16px"><strong>Τι να ελέγξετε:</strong> Για κάθε τέτοια σύμβαση: ποιοι λόγοι χρησιμοποιήθηκαν για παράλειψη δημοσίευσης;
Υπήρχαν άλλοι εξειδικευμένοι προμηθευτές; Το Υπουργείο Υγείας χρησιμοποιεί τη διαδικασία για φάρμακα (πατεντωμένα, συνήθως μοναδικός προμηθευτής)
— αλλά και το Ανώτατο Δικαστήριο το χρησιμοποίησε για το 83% της δαπάνης του.</p>

<h2 class="section">2. Συγκέντρωση συμβάσεων κοντά σε κατώφλια ελέγχου</h2>
<p>Τα κατώφλια €5.000, €25.000 και €60.000 ενεργοποιούν αυστηρότερες διαδικασίες ανάθεσης.
Αριθμός συμβάσεων κάτω από κάθε κατώφλι σε σχέση με τον αριθμό ακριβώς πάνω του (±15%):</p>

<div class="kpis" style="margin:16px 0 20px">
<div class="kpi hot"><b id="threshRatio">…</b><span>Αναλογία κάτω/πάνω €25.000</span></div>
</div>

<div style="position:relative;width:100%;height:140px;margin-bottom:8px">
<canvas id="threshChart" role="img" aria-label="Γράφημα: αριθμός συμβάσεων κάτω και πάνω από κατώφλια">Φόρτωση…</canvas>
</div>
<div style="display:flex;gap:16px;font-size:12px;color:var(--mute);margin-bottom:0">
<span><span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:#eb6834;margin-right:4px;vertical-align:middle"></span>Κάτω από το όριο</span>
<span><span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:#2a78d6;margin-right:4px;vertical-align:middle"></span>Πάνω από το όριο</span>
</div>

<p style="margin-top:16px"><strong>Τι να ελέγξετε:</strong> Αν ο ίδιος ανάδοχος λαμβάνει πολλαπλές συμβάσεις ακριβώς κάτω από το €25.000 από τον ίδιο φορέα
σε σύντομο χρονικό διάστημα, αυτό μπορεί να αποτελεί κατακερματισμό (που απαγορεύεται από τον κυπριακό νόμο περί δημοσίων συμβάσεων).</p>

<h2 class="section">3. Φορείς με κυρίαρχο ανάδοχο</h2>
<p>Φορείς που ανέθεσαν ≥40% της συνολικής τους δαπάνης σε έναν μόνο ανάδοχο, για τουλάχιστον 3 χρόνια:</p>

<div style="overflow-x:auto;-webkit-overflow-scrolling:touch">
<table class="data">
<thead><tr>
  <th>Φορέας</th><th>Ανάδοχος</th><th class="num">Έτη</th>
  <th class="num">Σύνολο</th><th class="num">% Φορέα</th>
</tr></thead>
<tbody id="concBody"><tr><td colspan="5" style="text-align:center;color:var(--mute);padding:20px 0">Φόρτωση…</td></tr></tbody>
</table>
</div>
<p style="font-size:13px;color:var(--mute);margin-top:8px">Υψηλό ποσοστό μπορεί να αντανακλά εξειδικευμένη αγορά ή πλαίσιο σύμβασης — ή και απουσία ανταγωνισμού. Αξίζει επαλήθευση.</p>

<h2 class="section">4. Ο Όμιλος Cyfield / Iacovou στις δημόσιες κατασκευές</h2>
<p>Εταιρείες με τα ονόματα «Cyfield» ή «Iacovou» — νομικά ανεξάρτητες οντότητες της ίδιας οικογένειας εταιρειών — συνολικά:</p>

<div class="kpis" style="margin:16px 0 20px">
<div class="kpi hot"><b id="groupSum">…</b><span>Συνολικές αναθέσεις ομίλου</span></div>
</div>

<div style="overflow-x:auto;-webkit-overflow-scrolling:touch">
<table class="data">
<thead><tr><th>Εταιρεία</th><th class="num">Αναθέσεις</th><th class="num">Συνολικό ποσό</th><th class="num">% ομίλου</th></tr></thead>
<tbody id="groupBody"><tr><td colspan="4" style="text-align:center;color:var(--mute);padding:20px 0">Φόρτωση…</td></tr></tbody>
</table>
</div>
<p style="font-size:13px;color:var(--mute);margin-top:8px">Συνολικό ποσό ομίλου: <strong id="groupTotal">…</strong> από 2009 έως σήμερα.</p>
<p><strong>Τι να ελέγξετε:</strong> Αν εταιρείες του ίδιου ομίλου συμμετείχαν στον ίδιο διαγωνισμό. Ο κανονισμός δημοσίων συμβάσεων
απαιτεί δήλωση οικονομικών σχέσεων μεταξύ προσφερόντων.</p>
"""
    extra_css = """<style>
.pct-cell.hi{color:var(--cu);font-weight:700}
.pct-cell.mid{color:var(--warn)}
</style>"""
    return page_shell("Τι δείχνουν τα δεδομένα", body, "patterns",
                      description=("Ευρήματα από ανάλυση δημοσίων συμβάσεων Κύπρου — "
                                   "μοτίβα κατακερματισμού, συγκέντρωσης και διαπραγματεύσεων."),
                      canonical=f"{SITE_URL}/patterns.html",
                      extra_head=extra_css,
                      extra_foot='<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>'
                                 f'<script>{PATTERNS_JS}</script>')


def build_loyalty_pairs_data(awards):
    """Find authority×supplier pairs that have worked together across many years.

    Returns list of dicts sorted by n_years desc, then total desc.
    Only pairs with ≥5 distinct years, ≥3 contracts, ≥€50k total.
    """
    import numpy as np

    # clean: drop data errors, normalise supplier name
    clean = awards[awards["AWARDEDCONTRVALUE"] < 50_000_000].copy()
    clean = clean.dropna(subset=["year", "ORGANIZATIONNAME", "EONAME"])
    clean = clean[clean["EONAME"].str.strip() != ""]

    pairs = (
        clean.groupby(["ORGANIZATIONNAME", "EONAME"])
        .agg(
            n_contracts=("CFTID", "nunique"),
            total=("AWARDEDCONTRVALUE", "sum"),
            year_first=("year", "min"),
            year_last=("year", "max"),
            n_years=("year", "nunique"),
            years_list=("year", lambda s: sorted(int(x) for x in s.unique() if not np.isnan(x))),
        )
        .reset_index()
    )

    pairs = pairs[
        (pairs["n_years"] >= 5) &
        (pairs["n_contracts"] >= 3) &
        (pairs["total"] >= 50_000)
    ].copy()

    # compute consecutive streak
    def max_streak(yl):
        if len(yl) < 2:
            return len(yl)
        best = cur = 1
        for i in range(1, len(yl)):
            if yl[i] == yl[i - 1] + 1:
                cur += 1
                best = max(best, cur)
            else:
                cur = 1
        return best

    pairs["streak"] = pairs["years_list"].apply(max_streak)

    # share of authority's clean total spend
    auth_totals = clean.groupby("ORGANIZATIONNAME")["AWARDEDCONTRVALUE"].sum()
    pairs["auth_total"] = pairs["ORGANIZATIONNAME"].map(auth_totals)
    pairs["share"] = (pairs["total"] / pairs["auth_total"]).clip(0, 1)

    pairs = pairs.sort_values(["n_years", "total"], ascending=[False, False])

    result = []
    for _, r in pairs.iterrows():
        result.append({
            "auth": r["ORGANIZATIONNAME"],
            "sup": r["EONAME"],
            "n_years": int(r["n_years"]),
            "n_contracts": int(r["n_contracts"]),
            "total": round(float(r["total"]), 2),
            "year_first": int(r["year_first"]),
            "year_last": int(r["year_last"]),
            "streak": int(r["streak"]),
            "share": round(float(r["share"]), 4),
            "years": r["years_list"],
        })

    (DOCS / "data").mkdir(parents=True, exist_ok=True)
    (DOCS / "data" / "loyalty_pairs.json").write_text(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return result


LOYALTY_JS = r"""
{
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur=n=>'€'+Math.round(n).toLocaleString('el-GR');
const pct=n=>Math.round(n*100)+'%';

let ALL=[], shown=50;
const $=id=>document.getElementById(id);

function yearDots(years, first, last){
  /* render a mini timeline of active years */
  const range=[];
  for(let y=Math.max(2010,first);y<=last;y++) range.push(y);
  if(!range.length) return '';
  return '<span class="ydots">'+range.map(y=>{
    const active=years.includes(y);
    return `<span class="yd${active?' on':''}" title="${y}"></span>`;
  }).join('')+'</span>';
}

function card(r){
  const shareClass=r.share>=0.5?'hi':r.share>=0.25?'mid':'';
  return `<tr>
    <td>${esc(r.auth)}</td>
    <td>${esc(r.sup)}</td>
    <td class="num">${r.n_years}</td>
    <td class="num">${r.streak}</td>
    <td class="num">${r.n_contracts}</td>
    <td class="num">${eur(r.total)}</td>
    <td class="num pct-cell ${shareClass}">${pct(r.share)}</td>
    <td>${yearDots(r.years,r.year_first,r.year_last)}</td>
  </tr>`;
}

function rows(){
  const q=$('lq').value.trim().toLowerCase();
  const minYears=parseInt($('lminy').value)||0;
  const sort=$('lsort').value;
  let r=ALL;
  if(q) r=r.filter(x=>(x.auth+' '+x.sup).toLowerCase().includes(q));
  if(minYears>0) r=r.filter(x=>x.n_years>=minYears);
  r=[...r].sort((a,b)=>{
    if(sort==='total') return b.total-a.total;
    if(sort==='share') return b.share-a.share;
    if(sort==='streak') return b.streak-a.streak;
    return b.n_years-a.n_years||b.total-a.total; /* default: years */
  });
  return r;
}
function render(){
  const r=rows();
  $('lcount').textContent=r.length.toLocaleString('el-GR')+' ζεύγη';
  $('ltbody').innerHTML=r.length?r.slice(0,shown).map(card).join(''):'<tr><td colspan="8" style="text-align:center;color:var(--mute);padding:40px 0">Κανένα αποτέλεσμα.</td></tr>';
  $('lmoreBtn').hidden=r.length<=shown;
}

$('lq').addEventListener('input',()=>{shown=50;render()});
$('lminy').addEventListener('change',()=>{shown=50;render()});
$('lsort').addEventListener('change',()=>{shown=50;render()});
$('lmoreBtn').addEventListener('click',()=>{shown+=50;render()});

fetch('data/loyalty_pairs.json').then(r=>r.json()).then(d=>{
  ALL=d;render();
  $('lkpi1').textContent=d.length.toLocaleString('el-GR');
  const max10=d.filter(x=>x.n_years>=10).length;
  $('lkpi2').textContent=max10.toLocaleString('el-GR');
  const longStreak=d.filter(x=>x.streak>=8).length;
  $('lkpi3').textContent=longStreak.toLocaleString('el-GR');
}).catch(()=>{$('ltbody').innerHTML='<tr><td colspan="8">Τα δεδομένα δεν φορτώθηκαν.</td></tr>'});
}
"""


def build_loyalty_html():
    body = """
<div class="page-header">
<h1 class="page-title">Μακροχρόνιες Σχέσεις Φορέων–Αναδόχων</h1>
<p class="page-sub">Ζεύγη φορέα–αναδόχου που συνεργάστηκαν για 5 ή περισσότερα χρόνια, 2009–σήμερα.</p>
</div>

<div class="kpis" style="margin-bottom:24px">
<div class="kpi"><b id="lkpi1">…</b><span>ζεύγη φορέα–αναδόχου ≥5 έτη</span></div>
<div class="kpi hot"><b id="lkpi2">…</b><span>συνεργάζονται ≥10 χρόνια</span></div>
<div class="kpi"><b id="lkpi3">…</b><span>με ≥8 συνεχόμενα έτη</span></div>
</div>

<div class="tools" style="margin-bottom:12px">
<input type="search" id="lq" placeholder="Αναζήτηση φορέα ή αναδόχου" aria-label="Αναζήτηση">
<select id="lminy" aria-label="Ελάχιστα έτη">
  <option value="0">Όλα (≥5 έτη)</option>
  <option value="8">≥8 έτη</option>
  <option value="10">≥10 έτη</option>
  <option value="12">≥12 έτη</option>
</select>
<select id="lsort" aria-label="Ταξινόμηση">
  <option value="years">Κατά αριθμό ετών</option>
  <option value="streak">Κατά συνεχόμενα έτη</option>
  <option value="total">Κατά συνολικό ποσό</option>
  <option value="share">Κατά % δαπάνης φορέα</option>
</select>
<span class="count" id="lcount"></span>
</div>

<div style="overflow-x:auto;-webkit-overflow-scrolling:touch">
<table class="data">
<thead><tr>
  <th>Φορέας</th>
  <th>Ανάδοχος</th>
  <th class="num">Έτη</th>
  <th class="num">Συνεχόμενα</th>
  <th class="num">Αναθέσεις</th>
  <th class="num">Σύνολο</th>
  <th class="num">% Φορέα</th>
  <th>Χρονολόγιο</th>
</tr></thead>
<tbody id="ltbody"><tr><td colspan="8" style="text-align:center;color:var(--mute);padding:40px 0">Φόρτωση…</td></tr></tbody>
</table>
</div>

<div class="load"><button class="btn" id="lmoreBtn" hidden>Περισσότερες εγγραφές</button></div>

<p class="note">
Εμφανίζονται μόνο ζεύγη με ≥5 διαφορετικά έτη συνεργασίας, ≥3 αναθέσεις και ≥€50.000 συνολικά.
Ο χρόνος ανάθεσης (όχι εκτέλεσης) χρησιμοποιείται για τον υπολογισμό. Η «% Φορέα» δείχνει το μερίδιο του συγκεκριμένου αναδόχου στη συνολική δαπάνη του φορέα.
Η βαθμολογία δείχνει τι αξίζει να ελεγχθεί πρώτα· δεν αποτελεί απόδειξη παρατυπίας.
</p>
"""
    extra_css = """<style>
.ydots{display:inline-flex;gap:3px;align-items:center;vertical-align:middle}
.yd{width:8px;height:8px;border-radius:50%;background:var(--line);flex-shrink:0}
.yd.on{background:var(--cu)}
.pct-cell.hi{color:var(--cu);font-weight:700}
.pct-cell.mid{color:var(--warn)}
</style>"""
    return page_shell("Μακροχρόνιες Σχέσεις", body, "loyalty",
                      description=("Μακροχρόνιες σχέσεις αναδόχων με δημόσιους φορείς Κύπρου — "
                                   "ζεύγη με 5+ χρόνια συνεχούς συνεργασίας."),
                      canonical=f"{SITE_URL}/loyalty.html",
                      extra_head=extra_css,
                      extra_foot=f"<script>{LOYALTY_JS}</script>")


def build_data_issues_html(tenders):
    rows_html = ""
    n = 0
    for r in tenders:
        is_err = r.get("data_issue", "").strip().lower() in ("true", "1")
        if not is_err:
            continue
        n += 1
        flags = parse_flags(r.get("flags", ""))
        flag_text = "; ".join(
            (f"Ανάθεση {f[1]}× εκτίμηση" if f[0] == "d" and f[1] else "Χωρίς εκτίμηση")
            for f in flags if f[0] == "d"
        ) or r.get("flags", "")
        v = float(r.get("awarded") or 0)
        e = float(r.get("estimate") or 0)
        rows_html += (
            f"<tr><td>{esc(r.get('authority',''))}</td>"
            f"<td>{esc(str(r.get('title',''))[:80])}</td>"
            f"<td class='num'>{eur(v)}</td>"
            f"<td class='num'>{eur(e) if e else '—'}</td>"
            f"<td>{esc(flag_text)}</td></tr>"
        )

    body = f"""
<div class="page-header">
<h1 class="page-title">Πιθανά λάθη δεδομένων</h1>
<p class="page-sub">{n:,} καταχωρίσεις αποκλείονται από τα σύνολα επειδή δείχνουν πιθανά λάθη εισαγωγής.
Αυτές παρουσιάζονται εδώ για διαφάνεια, όχι ως σήματα παρατυπίας.</p>
</div>

<h2 class="section">Λίστα ύποπτων καταχωρίσεων</h2>
<table class="data">
<thead><tr><th>Φορέας</th><th>Αντικείμενο</th><th class="num">Ανάθεση</th><th class="num">Εκτίμηση</th><th>Λόγος αποκλεισμού</th></tr></thead>
<tbody>{rows_html}</tbody></table>

<p class="note">Κριτήρια αποκλεισμού: (α) ανάθεση &gt;20× την εκτίμηση, (β) ανάθεση ακριβώς 10× ή 100× την εκτίμηση (συχνά υποδηλώνει δεκαδικό λάθος),
(γ) μεγάλη ανάθεση (&gt;€100k) χωρίς εκτίμηση. Πηγή: data.gov.cy.</p>
"""
    return page_shell("Πιθανά λάθη δεδομένων", body, "data-issues",
                      description=("Πιθανά λάθη στα δεδομένα δημοσίων συμβάσεων Κύπρου — "
                                   "καταχωρίσεις που εντοπίστηκαν ως αριθμητικά ύποπτες."),
                      canonical=f"{SITE_URL}/data-issues.html")


METHOD_BODY = """
<div class="page-header">
<h1 class="page-title">Μεθοδολογία</h1>
<p class="page-sub">Πώς υπολογίζονται τα σήματα ελέγχου — τι εντοπίζουν, τι δεν εντοπίζουν.</p>
</div>

<h2 class="section">Τι είναι η βαθμολογία</h2>
<p>Κάθε σύμβαση βαθμολογείται από 0 έως 100. Η βαθμολογία δείχνει τι αξίζει να ελεγχθεί πρώτα — δεν αποτελεί απόδειξη παρατυπίας.
Υψηλή βαθμολογία σημαίνει ότι η σύμβαση πληροί έναν ή περισσότερους αντικειμενικούς δείκτες που μπορεί να δικαιολογούν περαιτέρω εξέταση.
Σε πολλές περιπτώσεις υπάρχει νόμιμη εξήγηση.</p>

<h2 class="section">Τα πέντε σήματα</h2>

<table class="data">
<thead><tr><th>Σήμα</th><th>Πότε ενεργοποιείται</th><th>Βάρος</th><th>Εξαιρέσεις</th></tr></thead>
<tbody>
<tr><td><strong>Ανάθεση πάνω από εκτίμηση</strong></td><td>Τελική ανάθεση &gt;120% της εκτιμώμενης αξίας</td><td>log₂(ratio)×15, έως 35</td><td>Αφαιρούνται οι καταχωρίσεις με ratio&gt;20× (πιθανό λάθος)</td></tr>
<tr><td><strong>Διαπραγμάτευση χωρίς δημοσίευση</strong></td><td>Διαδικασία «Διαπραγμάτευση χωρίς προηγούμενη δημοσίευση»</td><td>15 (5 για φάρμακα CPV 336)</td><td>Φάρμακα: συνήθως πατεντωμένα, μοναδικός προμηθευτής, χαμηλότερο βάρος</td></tr>
<tr><td><strong>Πολύ σύντομη προθεσμία</strong></td><td>Ανοικτή διαδικασία με λιγότερες από 10 ημέρες για υποβολή προσφορών</td><td>15</td><td>Μόνο για ανοικτές διαδικασίες με ημερομηνία δημοσίευσης</td></tr>
<tr><td><strong>Συγκέντρωση σε έναν ανάδοχο</strong></td><td>Ανάδοχος με 5+ αναθέσεις ΚΑΙ 25%+ της συνολικής δαπάνης ενός φορέα</td><td>20</td><td>Αφαιρούνται placeholders (ηλεκτρονικές αγορές κ.λπ.)</td></tr>
<tr><td><strong>Πιθανός κατακερματισμός</strong></td><td>3+ συνοπτικές αναθέσεις στον ίδιο ανάδοχο, ίδια κατηγορία CPV (3ψήφια), μέσα σε 60 ημέρες</td><td>20</td><td>Εξαιρούνται φάρμακα (CPV 336)</td></tr>
</tbody>
</table>

<p>Η τελική βαθμολογία σταθμίζεται με τον λογάριθμο του ποσού ανάθεσης (€10M → 1.0×) ώστε μεγαλύτερα ποσά να βαρύνουν περισσότερο, και περιορίζεται στο 100.</p>

<h2 class="section">Γνωστές αδυναμίες</h2>
<ul>
<li><strong>Αριθμός προσφορών:</strong> δεν περιλαμβάνεται στα δεδομένα — συμβάσεις με μία μόνο προσφορά (ισχυρότατο σήμα) δεν εντοπίζονται ακόμη.</li>
<li><strong>Ορθογραφική παραλλαγή ονομάτων:</strong> «ΜΑΡΙΝΑ ΣΑΒΒΑ» και «ΜΑΡΙΝΑΣΑΒΒΑ» μετρούν ξεχωριστά — το πραγματικό μερίδιο μπορεί να είναι υψηλότερο.</li>
<li><strong>Κάλυψη:</strong> μόνο αναθέσεις από data.gov.cy — συμβάσεις που δεν αναρτήθηκαν απουσιάζουν. Ορισμένοι δήμοι εμφανίζουν μόνο τμήμα των αναθέσεών τους.</li>
<li><strong>Λάθη καταχώρισης:</strong> 1.891 καταχωρίσεις αποκλείονται από τα σύνολα (βλ. <a href="data-issues.html">Λάθη δεδομένων</a>).</li>
<li><strong>Διαδικαστική κάλυψη:</strong> μερικές διαδικασίες (π.χ. πλαίσιο συμφωνιών) δεν απεικονίζονται σωστά ανά παρτίδα.</li>
</ul>

<h2 class="section">Πηγή δεδομένων και άδεια</h2>
<p>Δεδομένα: <a href="https://data.gov.cy/el/dataset/780">data.gov.cy</a>, «Κατάλογος Δημοσίων Συμβάσεων που Κατακυρώθηκαν», Γενικό Λογιστήριο Κυπριακής Δημοκρατίας, άδεια CC BY 4.0.
Ο κώδικας και τα επεξεργασμένα δεδομένα: <a href="https://github.com/mtouloup/cy-spending-watch">github.com/mtouloup/cy-spending-watch</a>.</p>

<h2 class="section">Αποποίηση ευθύνης</h2>
<p>Ο ιστότοπος παρουσιάζει δημόσια δεδομένα χωρίς επεξεργασία περιεχομένου. Τα σήματα ελέγχου περιγράφουν αντικειμενικά χαρακτηριστικά των συμβάσεων, όχι προθέσεις ή παρανομία. Για διόρθωση λαθών: <a href="https://github.com/mtouloup/cy-spending-watch/issues">αναφορά στο GitHub</a>.</p>
"""


def build_method_html():
    return page_shell("Μεθοδολογία", METHOD_BODY, "method",
                      description=("Πώς λειτουργεί το CySpend — μεθοδολογία βαθμολόγησης, "
                                   "πηγές δεδομένων και ορισμοί σημάτων ελέγχου."),
                      canonical=f"{SITE_URL}/method.html")


# ── Concentration map ──────────────────────────────────────────────────────────

MAP_JS = r"""
{
const THRESHOLD = 15; // grey out municipalities with fewer awards

const conc_color = s => s < 0.50 ? '#2a9d5c'
                      : s < 0.65 ? '#e9c46a'
                      : s < 0.80 ? '#e97d2b'
                      :            '#c0392b';

const map = L.map('map-canvas').setView([34.92, 33.08], 9);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
  attribution: '© <a href="https://openstreetmap.org">OpenStreetMap</a>',
  maxZoom: 15,
}).addTo(map);

fetch(SR+'/data/municipalities.json')
  .then(r => r.json())
  .then(munis => {
    munis.filter(m => m.is_dimos && m.lat && m.lon).forEach(m => {
      const thin = m.n_tenders < THRESHOLD;
      const color = thin ? '#aaa' : conc_color(m.top3_share);
      const pct = Math.round(m.top3_share * 100);
      const eur = n => '€' + Math.round(n).toLocaleString('el-GR');
      const l = m.last_12m || {};
      const pct12 = l.top3_share ? Math.round(l.top3_share * 100) : null;

      const marker = L.circleMarker([m.lat, m.lon], {
        radius: 11,
        fillColor: color,
        color: '#fff',
        weight: 2,
        fillOpacity: thin ? 0.35 : 0.88,
        dashArray: thin ? '5 4' : null,
      }).addTo(map);

      let tip = `<b>${m.name}</b><br>`
              + `Κορυφαίοι 3: <b>${pct}%</b> (${m.n_tenders} αναθέσεις)<br>`
              + `Σύνολο: ${eur(m.total)}`;
      if (pct12 !== null && l.n_awards >= 10) {
        tip += `<br><span style="color:#888">Τελ. 12μ: ${pct12}% · ${eur(l.total)}</span>`;
      }
      if (thin) tip += `<br><i style="color:#c00">Λίγα δεδομένα</i>`;
      marker.bindTooltip(tip, {sticky: true, opacity: 0.95});
      marker.on('click', () => {
        window.location.href = SR+'/municipality/' + m.slug + '.html';
      });
      marker.on('mouseover', function() { this.openTooltip(); });
    });

    // Legend
    const legend = L.control({position: 'bottomright'});
    legend.onAdd = () => {
      const d = L.DomUtil.create('div');
      d.style.cssText = 'background:#fff;padding:10px 14px;border-radius:8px;font-size:13px;line-height:1.8;box-shadow:0 1px 6px rgba(0,0,0,.2)';
      d.innerHTML = '<b>Μερίδιο κορυφαίων 3</b><br>'
        + '<span style="color:#2a9d5c">●</span> &lt;50% (διαφοροποιημένο)<br>'
        + '<span style="color:#e9c46a">●</span> 50–65%<br>'
        + '<span style="color:#e97d2b">●</span> 65–80%<br>'
        + '<span style="color:#c0392b">●</span> &gt;80% (συγκεντρωμένο)<br>'
        + '<span style="color:#aaa">◌</span> &lt;15 αναθέσεις (αναξιόπιστο)';
      return d;
    };
    legend.addTo(map);
  });
}
"""


def build_map_html():
    extra_head = (
        '<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">'
        '<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>'
        '<style>#map-canvas{height:calc(100vh - 100px);border-radius:8px}'
        '.leaflet-container{font-family:Commissioner,"Segoe UI",system-ui,sans-serif}</style>'
    )
    body = """
<h1 class="page-title" style="margin-bottom:6px">Χάρτης Συγκέντρωσης Αναθέσεων</h1>
<p style="color:var(--mute);font-size:14px;margin:0 0 14px">
Κάθε κύκλος = ένας Δήμος. Χρώμα: μερίδιο των 3 κορυφαίων αναδόχων επί του συνόλου των αναθέσεων
(ολόκληρη η περίοδος). Πατήστε για να ανοίξετε τη σελίδα του δήμου.
</p>
<div id="map-canvas"></div>
"""
    return page_shell(
        "Χάρτης Συγκέντρωσης",
        body,
        active_nav="map",
        description=("Χάρτης συγκέντρωσης δημοσίων συμβάσεων Κύπρου — "
                     "δες ανά δήμο το μερίδιο των κορυφαίων αναδόχων."),
        canonical=f"{SITE_URL}/map.html",
        extra_head=extra_head,
        extra_foot=f"<script>{MAP_JS}</script>",
    )


# ── Kohesio (EU Structural Funds) ─────────────────────────────────────────────

KOHESIO_BENEF = Path(__file__).parent / "data" / "kohesio_beneficiaries.json"
KOHESIO_PROJ  = Path(__file__).parent / "data" / "kohesio_projects.json"


def build_kohesio_data():
    """Read Kohesio JSON files and return compact dicts for the page."""
    if not KOHESIO_BENEF.exists() or not KOHESIO_PROJ.exists():
        return None, None
    benef_raw = json.loads(KOHESIO_BENEF.read_text(encoding="utf-8"))
    proj_raw  = json.loads(KOHESIO_PROJ.read_text(encoding="utf-8"))
    benef = [{"name": b["name"], "eu": b["eu_budget"], "total": b["total"],
               "n": b["n_projects"]}
             for b in benef_raw["items"] if b["name"]]
    proj  = [{"title": p["title"], "eu": p["eu_budget"], "total": p["total"],
               "start": p["start"], "end": p["end"],
               "obj": ", ".join(p.get("objectives") or [])}
             for p in proj_raw["items"] if p["title"]]
    meta  = {
        "n_benef_shown": len(benef),
        "n_benef_total": benef_raw.get("total", len(benef)),
        "n_proj": len(proj),
        "eu_total_benef": sum(b["eu"] for b in benef),
        "eu_total_proj":  sum(p["eu"] for p in proj),
        "fetched": benef_raw.get("fetched", "")[:10],
    }
    return {"meta": meta, "beneficiaries": benef[:200], "projects": proj[:200]}, \
           {"meta": meta, "beneficiaries": benef, "projects": proj}


EU_FUNDS_JS = r"""
{
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur=n=>'€'+Math.round(n).toLocaleString('el-GR');

fetch(SR+'/data/kohesio.json')
  .then(r=>r.json())
  .then(d=>{
    const m=d.meta;

    // KPI bar
    document.getElementById('kpis').innerHTML=[
      {l:'Συνολικά έργα ΕΕ',v:m.n_proj.toLocaleString('el-GR')},
      {l:'ΕΕ προς δικαιούχους (top '+m.n_benef_shown+')',v:eur(m.eu_total_benef)},
      {l:'ΕΕ προς έργα (σύνολο)',v:eur(m.eu_total_proj)},
    ].map(k=>`<div class="kpi"><div class="kpi-val">${k.v}</div><div class="kpi-lbl">${k.l}</div></div>`).join('');

    // Beneficiaries table (top 50 by EU budget)
    const bRows=d.beneficiaries.slice(0,50).map((b,i)=>`
<tr><td>${i+1}</td><td>${esc(b.name)}</td>
<td class="num">${eur(b.eu)}</td>
<td class="num">${eur(b.total)}</td>
<td class="num">${b.n}</td></tr>`).join('');
    document.getElementById('benef-table').innerHTML=`
<table class="data-table"><thead><tr>
<th>#</th><th>Δικαιούχος</th><th class="num">ΕΕ Χρηματοδότηση</th>
<th class="num">Συνολικό κόστος</th><th class="num">Έργα</th>
</tr></thead><tbody>${bRows}</tbody></table>`;

    // Projects table (top 50 by EU budget)
    const pRows=d.projects.slice(0,50).map((p,i)=>`
<tr><td>${i+1}</td><td style="max-width:360px">${esc(p.title)}</td>
<td class="num">${eur(p.eu)}</td>
<td>${p.start||'—'}</td><td>${p.end||'—'}</td>
<td>${esc(p.obj)}</td></tr>`).join('');
    document.getElementById('proj-table').innerHTML=`
<table class="data-table"><thead><tr>
<th>#</th><th>Τίτλος έργου</th><th class="num">ΕΕ Χρηματοδότηση</th>
<th>Έναρξη</th><th>Λήξη</th><th>Στόχος</th>
</tr></thead><tbody>${pRows}</tbody></table>`;
  });
}
"""


def build_kohesio_html():
    body = """
<h1 class="page-title">ΕΕ Χρηματοδοτήσεις · Διαρθρωτικά Ταμεία</h1>
<p style="color:var(--mute);margin-bottom:16px">
Πηγή: <a href="https://kohesio.ec.europa.eu" target="_blank" rel="noopener">Kohesio</a>
(Ευρωπαϊκή Επιτροπή) — χρηματοδοτήσεις 2014–2020 &amp; 2021–2027 από ΕΤΠΑ, Ταμείο
Συνοχής, ΕΚΤ και ΤΔΜ. Άδεια δεδομένων: CC BY 4.0.
</p>

<div id="kpis" class="kpi-row" style="margin-bottom:24px">Φόρτωση…</div>

<h2 class="section">Κορυφαίοι δικαιούχοι (top 50 κατά χρηματοδότηση ΕΕ)</h2>
<div id="benef-table">Φόρτωση…</div>

<h2 class="section" style="margin-top:32px">Κορυφαία έργα (top 50 κατά χρηματοδότηση ΕΕ)</h2>
<div id="proj-table">Φόρτωση…</div>

<p style="color:var(--mute);font-size:12px;margin-top:24px">
Τα δεδομένα δικαιούχων καλύπτουν τους μεγαλύτερους αποδέκτες· η πλήρης λίστα
ενημερώνεται νυχτερινά μέσω GitHub Actions.
</p>
"""
    return page_shell(
        "ΕΕ Χρηματοδοτήσεις",
        body,
        active_nav="eu-funds",
        description=("ΕΕ χρηματοδοτήσεις στην Κύπρο — διαρθρωτικά ταμεία 2014–2027, "
                     "κορυφαίοι δικαιούχοι και έργα."),
        canonical=f"{SITE_URL}/eu-funds.html",
        extra_foot=f"<script>{EU_FUNDS_JS}</script>",
    )


def build_suggest_html():
    repo = "https://github.com/mtouloup/cy-spending-watch"
    body = f"""
<h1 class="page-title">Πρότεινε λειτουργία</h1>
<p style="max-width:620px;color:var(--mute);margin-bottom:28px">
Έχεις ιδέα για κάτι που θα ήθελες να βλέπεις εδώ; Γράψε μια σύντομη περιγραφή
και θα μελετηθεί για μελλοντική ανάπτυξη.
</p>

<div class="card" style="max-width:620px;margin-bottom:16px">
  <label style="display:block;font-weight:600;margin-bottom:6px" for="sg-title">Τίτλος αιτήματος</label>
  <input id="sg-title" type="text" placeholder="π.χ. Φίλτρο ανά CPV κωδικό"
         style="width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid var(--bd);border-radius:6px;font-size:14px;background:var(--bg);color:var(--tx)">

  <label style="display:block;font-weight:600;margin:16px 0 6px" for="sg-body">Περιγραφή</label>
  <textarea id="sg-body" rows="5" placeholder="Τι θα ήθελες να κάνεις ή να βλέπεις;"
            style="width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid var(--bd);border-radius:6px;font-size:14px;resize:vertical;background:var(--bg);color:var(--tx)"></textarea>

  <p style="margin:20px 0 12px;font-weight:600;font-size:14px">Πώς θέλεις να το στείλεις;</p>
  <button id="sg-submit" style="margin-top:16px;padding:11px 28px;font-size:14px;font-weight:600;
          cursor:pointer;background:var(--cu);color:#fff;border:none;border-radius:6px">
    Αποστολή →
  </button>
  <span id="sg-msg" style="display:none;margin-left:14px;font-size:14px"></span>
</div>

<script>
document.getElementById('sg-submit').addEventListener('click',function(){{
  const btn=this, msg=document.getElementById('sg-msg');
  const title=document.getElementById('sg-title').value.trim()||'Αίτημα λειτουργίας';
  const body=document.getElementById('sg-body').value.trim()||'(χωρίς περιγραφή)';
  btn.disabled=true; btn.textContent='Αποστολή…';
  fetch('/api/suggest',{{method:'POST',headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify({{title,body}})
  }}).then(r=>r.json()).then(d=>{{
    if(d.url){{
      msg.style.display='inline';
      msg.style.color='var(--ok,#2a7a2a)';
      msg.innerHTML='Καταχωρήθηκε! <a href="'+d.url+'" target="_blank" rel="noopener">Δες το Issue →</a>';
      btn.style.display='none';
    }} else {{
      throw new Error(d.error||'error');
    }}
  }}).catch(()=>{{
    btn.disabled=false; btn.textContent='Αποστολή →';
    msg.style.display='inline'; msg.style.color='var(--err,#c0392b)';
    msg.textContent='Κάτι πήγε στραβά. Δοκίμασε ξανά ή άνοιξε Issue στο GitHub.';
  }});
}});
</script>
"""
    return page_shell("Πρότεινε λειτουργία", body, active_nav="suggest",
                      description=("Πρότεινε νέα λειτουργία για το CySpend — "
                                   "η ιδέα σου βοηθάει να βελτιωθεί η διαφάνεια στις δημόσιες συμβάσεις."),
                      canonical=f"{SITE_URL}/suggest.html")


def build_landing_html(overview):
    grand_total = overview.get("grand_total", 0)
    total_eur = eur(grand_total)

    body = f"""
<div class="landing-hero">
  <h1 class="landing-title">Πού πάει το δημόσιο<br>χρήμα στην Κύπρο;</h1>
  <p class="landing-sub">Δες ποιος παίρνει δημόσιες συμβάσεις, από ποιον φορέα, και ποιες αναθέσεις αξίζουν ένα δεύτερο βλέμμα — με δεδομένα ανοιχτής πρόσβασης από το 2009.</p>
  <div class="landing-stat">
    <strong>{total_eur}</strong>
    <span>σε αναθέσεις από το 2009</span>
  </div>
</div>

<div class="landing-cards">
  <a href="{SITE_ROOT}/municipality/" class="landing-card">
    <div class="lc-label">Ο δήμος μου</div>
    <div class="lc-desc">Τι συμβάσεις έκανε ο δήμος σου; Ποιοι ανάδοχοι επαναλαμβάνονται κάθε χρόνο;</div>
    <div class="lc-cta">Αναζήτηση δήμου →</div>
  </a>
  <a href="{SITE_ROOT}/contracts.html" class="landing-card">
    <div class="lc-label">Αξιοσημείωτες αναθέσεις</div>
    <div class="lc-desc">Αναθέσεις που αξίζουν ένα δεύτερο βλέμμα — ψηλές αμοιβές, σύντομες προθεσμίες, διαπραγματεύσεις.</div>
    <div class="lc-cta">Δες τη λίστα →</div>
  </a>
  <a href="{SITE_ROOT}/supplier/" class="landing-card">
    <div class="lc-label">Ποιος παίρνει τα περισσότερα;</div>
    <div class="lc-desc">Αναζήτησε ανάδοχο ανά όνομα — δες το ιστορικό του και σε ποιους φορείς εμφανίζεται.</div>
    <div class="lc-cta">Αναζήτηση αναδόχου →</div>
  </a>
</div>

<div class="landing-how">
  <p>Δεδομένα: <a href="https://data.gov.cy/el/dataset/780" target="_blank" rel="noopener">data.gov.cy</a>,
  Γενικό Λογιστήριο, άδεια CC BY 4.0. Ενημερώνεται νυχτερινά.
  <a href="{SITE_ROOT}/method.html">Πώς λειτουργεί η βαθμολόγηση →</a></p>
</div>
"""
    extra_head = """
<style>
.landing-hero{text-align:center;padding:64px 20px 52px;max-width:720px;margin:0 auto}
.landing-title{font-size:clamp(28px,5vw,46px);font-weight:800;line-height:1.15;margin:0 0 20px;color:var(--ink)}
.landing-sub{font-size:clamp(15px,2.3vw,19px);color:var(--mute);max-width:560px;margin:0 auto 36px;line-height:1.65}
.landing-stat{margin-top:4px}
.landing-stat strong{display:block;font-size:clamp(32px,5vw,46px);font-weight:800;color:var(--cu);line-height:1;font-variant-numeric:tabular-nums}
.landing-stat span{display:block;font-size:15px;color:var(--mute);margin-top:6px}
.landing-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:16px;max-width:960px;margin:0 auto 52px}
.landing-card{display:block;background:var(--card);border:1.5px solid var(--line);border-radius:16px;padding:28px 24px;text-decoration:none;color:var(--ink);transition:border-color .15s,box-shadow .15s}
.landing-card:hover{border-color:var(--cu);box-shadow:0 4px 20px rgba(0,0,0,.08);text-decoration:none}
.lc-label{font-size:19px;font-weight:800;margin-bottom:10px}
.lc-desc{font-size:14px;color:var(--mute);line-height:1.65;margin-bottom:18px}
.lc-cta{font-size:14px;font-weight:600;color:var(--cu)}
.landing-how{max-width:640px;margin:0 auto 40px;text-align:center;color:var(--mute);font-size:14px;line-height:1.7}
.landing-how a{color:var(--ink);font-weight:600}
@media(max-width:600px){
  .landing-hero{padding:40px 16px 36px}
  .landing-cards{gap:12px}
  .landing-card{padding:22px 18px}
}
</style>
"""
    jsonld = json.dumps({
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": "CySpend",
        "url": SITE_URL,
        "description": "Δες πού πάει το δημόσιο χρήμα στην Κύπρο.",
        "inLanguage": "el",
        "publisher": {
            "@type": "Organization",
            "name": "Menova Digital",
            "url": "https://menova.digital",
        },
    }, ensure_ascii=False)
    extra_head += f'\n<script type="application/ld+json">{jsonld}</script>'
    return page_shell("Αρχική", body, active_nav="home",
                      description=("Δες πού πάει το δημόσιο χρήμα στην Κύπρο. "
                                   "Αναθέσεις δημοσίων συμβάσεων 2009–σήμερα — "
                                   "ανά δήμο, ανάδοχο και αναθέτουσα αρχή."),
                      canonical=SITE_URL,
                      extra_head=extra_head)


def build_sitemap(munis, suppliers):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    pages = [
        (f"{SITE_URL}/",               "1.0", "daily"),
        (f"{SITE_URL}/contracts.html", "0.9", "daily"),
        (f"{SITE_URL}/municipality/",  "0.8", "weekly"),
        (f"{SITE_URL}/supplier/",      "0.8", "weekly"),
        (f"{SITE_URL}/overview.html",  "0.7", "weekly"),
        (f"{SITE_URL}/loyalty.html",   "0.6", "weekly"),
        (f"{SITE_URL}/patterns.html",  "0.6", "weekly"),
        (f"{SITE_URL}/eu-funds.html",  "0.6", "weekly"),
        (f"{SITE_URL}/map.html",       "0.5", "weekly"),
        (f"{SITE_URL}/method.html",    "0.6", "monthly"),
        (f"{SITE_URL}/data-issues.html", "0.5", "weekly"),
        (f"{SITE_URL}/suggest.html",   "0.4", "monthly"),
    ]
    for m in munis:
        pages.append((f"{SITE_URL}/municipality/{m['slug']}.html", "0.6", "weekly"))
    for s in suppliers:
        pages.append((f"{SITE_URL}/supplier/{s['slug']}.html", "0.5", "weekly"))
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for url, priority, freq in pages:
        lines.append(
            f"  <url><loc>{url}</loc><lastmod>{today}</lastmod>"
            f"<changefreq>{freq}</changefreq><priority>{priority}</priority></url>"
        )
    lines.append("</urlset>")
    return "\n".join(lines)


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    print("Loading data…")
    tenders = load_tenders()
    awards = load_awards()

    # directories
    for d in [DOCS, DOCS / "data", DOCS / "data" / "muni", DOCS / "data" / "supplier",
              DOCS / "municipality", DOCS / "supplier"]:
        d.mkdir(parents=True, exist_ok=True)

    # shared assets
    (DOCS / "style.css").write_text(SHARED_CSS, encoding="utf-8")
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")

    print("Building cases.json…")
    cases_data = build_cases_json(tenders, awards)
    (DOCS / "data" / "cases.json").write_text(
        json.dumps(cases_data, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    n_flagged = sum(1 for c in cases_data["cases"] if not c["x"])
    n_issues = sum(1 for c in cases_data["cases"] if c["x"])
    print(f"  total={cases_data['meta']['total']} flagged={n_flagged} issues={n_issues}")

    print("Building patterns data…")
    build_patterns_data(awards)

    print("Building loyalty pairs…")
    loyalty_pairs = build_loyalty_pairs_data(awards)
    print(f"  {len(loyalty_pairs)} pairs with ≥5 years")

    print("Building overview.json…")
    overview = build_overview_json(awards)
    (DOCS / "data" / "overview.json").write_text(
        json.dumps(overview, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")

    print("Building municipality data…")
    munis = build_municipality_data(awards, cases_data["cases"])
    coords = geocode_municipalities([m["name"] for m in munis])
    for m in munis:
        c = coords.get(m["name"])
        m["lat"] = c["lat"] if c else None
        m["lon"] = c["lon"] if c else None
    (DOCS / "data" / "municipalities.json").write_text(
        json.dumps(munis, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    print(f"  {len(munis)} municipalities")

    print("Building supplier data…")
    suppliers = build_supplier_data(awards, cases_data["cases"])
    (DOCS / "data" / "suppliers.json").write_text(
        json.dumps(suppliers, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    print(f"  {len(suppliers)} suppliers")

    print("Generating HTML pages…")
    (DOCS / "index.html").write_text(build_landing_html(overview), encoding="utf-8")
    (DOCS / "contracts.html").write_text(build_index_html(), encoding="utf-8")
    (DOCS / "municipality" / "index.html").write_text(
        build_municipality_index_html(munis), encoding="utf-8")
    for m in munis:
        path = DOCS / "municipality" / f"{m['slug']}.html"
        path.write_text(build_municipality_page_html(m["slug"]), encoding="utf-8")
    (DOCS / "supplier" / "index.html").write_text(build_supplier_index_html(), encoding="utf-8")
    for s in suppliers:
        path = DOCS / "supplier" / f"{s['slug']}.html"
        path.write_text(build_supplier_page_html(s["slug"]), encoding="utf-8")
    (DOCS / "overview.html").write_text(build_overview_html(overview), encoding="utf-8")
    (DOCS / "loyalty.html").write_text(build_loyalty_html(), encoding="utf-8")
    (DOCS / "patterns.html").write_text(build_patterns_html(), encoding="utf-8")
    (DOCS / "data-issues.html").write_text(build_data_issues_html(tenders), encoding="utf-8")
    (DOCS / "method.html").write_text(build_method_html(), encoding="utf-8")

    print("Building Kohesio (EU funds) data…")
    kohesio_page, kohesio_full = build_kohesio_data()
    if kohesio_page:
        (DOCS / "data" / "kohesio.json").write_text(
            json.dumps(kohesio_page, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
        (DOCS / "eu-funds.html").write_text(build_kohesio_html(), encoding="utf-8")
        print(f"  {kohesio_page['meta']['n_benef_shown']} beneficiaries, "
              f"{kohesio_page['meta']['n_proj']} projects")
    else:
        (DOCS / "eu-funds.html").write_text(build_kohesio_html(), encoding="utf-8")
        print("  EU funds page written (run fetch_kohesio.py for data)")

    print("Building concentration map…")
    (DOCS / "map.html").write_text(build_map_html(), encoding="utf-8")

    (DOCS / "suggest.html").write_text(build_suggest_html(), encoding="utf-8")

    print("Building sitemap and robots.txt…")
    (DOCS / "sitemap.xml").write_text(build_sitemap(munis, suppliers), encoding="utf-8")
    (DOCS / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\n\nSitemap: {SITE_URL}/sitemap.xml\n",
        encoding="utf-8")

    n_html = sum(1 for _ in DOCS.rglob("*.html"))
    n_json = sum(1 for _ in DOCS.rglob("*.json"))
    print(f"Done: {n_html} HTML files, {n_json} JSON files in docs/")


if __name__ == "__main__":
    main()
