"""Fetch Cyprus EU Structural Fund data from Kohesio (kohesio.ec.europa.eu).

Kohesio is the European Commission's platform for Cohesion Policy 2014-2020
and 2021-2027 (ERDF, Cohesion Fund, ESF, JTF). It covers grants to public
bodies and private organisations — a different category of public money from
the GL procurement contracts in all_awards.csv.

Outputs:
  data/kohesio_beneficiaries.json  — 8,600+ CY beneficiaries with totals
  data/kohesio_projects.json       — 13,000+ CY project records
  data/kohesio_manifest.json       — last-run metadata

The country filter uses the Linked Open Data entity for Cyprus:
  https://linkedopendata.eu/entity/Q31

Amounts in the API use European decimal format (comma), e.g. "95392052,00".
This script normalises them to plain floats.

Source: Kohesio API (no key required), data CC BY 4.0.
"""
import json
import time
import urllib.request
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent / "data"
OUT_BENEF = ROOT / "kohesio_beneficiaries.json"
OUT_PROJ  = ROOT / "kohesio_projects.json"
MANIFEST  = ROOT / "kohesio_manifest.json"

COUNTRY_URI = "https://linkedopendata.eu/entity/Q31"  # Cyprus
BASE = "https://kohesio.ec.europa.eu/api"
UA = {
    "User-Agent": (
        "cy-spending-watch/0.1 "
        "(+https://github.com/mtouloup/cy-spending-watch; "
        "public-interest transparency)"
    )
}
PAGE_SIZE = 200
# API enforces a session-based rate limit: ~1000 items per session window.
# On GitHub Actions each run gets a fresh IP so no problem.
# Locally: script saves progress to a tmp file and resumes across runs.


# ── helpers ───────────────────────────────────────────────────────────────────

def get_json(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 400 and i < tries - 1:
                wait = 15 * (i + 1)
                print(f"  rate-limited (400), waiting {wait}s…")
                time.sleep(wait)
                continue
            if i == tries - 1:
                raise
            print(f"  retry {i+1}: {e}")
            time.sleep(5 * (i + 1))
        except Exception as e:
            if i == tries - 1:
                raise
            print(f"  retry {i+1}: {e}")
            time.sleep(5 * (i + 1))


def eu_float(s):
    """Parse European decimal string '1234567,89' → float 1234567.89."""
    if not s:
        return 0.0
    try:
        return float(str(s).replace(",", ".").replace(" ", ""))
    except ValueError:
        return 0.0


def paginate(endpoint, progress_file, extra_params=None, label="records"):
    """Paginate through all pages; save progress so reruns can resume."""
    params = {
        "language": "el",
        "country": COUNTRY_URI,
        "limit": str(PAGE_SIZE),
    }
    if extra_params:
        params.update(extra_params)

    # Load previously saved progress
    if progress_file.exists():
        saved = json.loads(progress_file.read_text(encoding="utf-8"))
        all_items = saved["items"]
        start_offset = saved["offset"]
        total = saved["total"]
        print(f"  resuming from offset {start_offset} ({len(all_items):,}/{total:,} already fetched)")
    else:
        all_items = []
        start_offset = 0
        total = None

    offset = start_offset
    while True:
        if total is not None and offset >= total:
            break
        params["offset"] = str(offset)
        url = f"{BASE}/{endpoint}?" + urllib.parse.urlencode(params)
        try:
            data = get_json(url)
        except urllib.error.HTTPError as e:
            if e.code == 400 and total is not None:
                # Rate-limited after all retries; progress already saved in get_json loop.
                # Return partial results — caller saves them; next run resumes from offset.
                print(f"\n  rate-limit exhausted at offset {offset}; "
                      f"saved {len(all_items):,}/{total:,}. Re-run to continue.")
                return all_items
            raise
        except Exception as e:
            if total is not None:
                progress_file.write_text(
                    json.dumps({"items": all_items, "offset": offset, "total": total},
                               ensure_ascii=False),
                    encoding="utf-8",
                )
                print(f"\n  error at offset {offset}; saved progress. Re-run to continue.")
            raise

        items = data.get("list", [])
        if total is None:
            total = int(data.get("numberResults", 0))
            print(f"  total {label}: {total:,}")

        all_items.extend(items)
        offset += len(items)
        print(f"  fetched {len(all_items):,}/{total:,}", end="\r")

        # Save progress every page so reruns resume from here
        progress_file.write_text(
            json.dumps({"items": all_items, "offset": offset, "total": total},
                       ensure_ascii=False),
            encoding="utf-8",
        )

        if not items or offset >= total:
            break
        time.sleep(2.0)  # polite rate limit

    print()
    # Clean up progress file on completion
    if progress_file.exists():
        progress_file.unlink()
    return all_items


# ── beneficiaries ─────────────────────────────────────────────────────────────

def fetch_beneficiaries():
    print("Fetching beneficiaries…")
    progress = ROOT / "_progress_beneficiaries.json"
    raw = paginate("beneficiaries", progress, label="beneficiaries")
    out = []
    for b in raw:
        # Extract Q-id from URI, e.g. "https://…/entity/Q7514358" → "Q7514358"
        qid = b.get("id", "").rsplit("/", 1)[-1]
        out.append({
            "id":          qid,
            "name":        b.get("label") or b.get("transliteration") or "",
            "total":       eu_float(b.get("budget", "")),
            "eu_budget":   eu_float(b.get("euBudget", "")),
            "cofin_rate":  round(eu_float(b.get("cofinancingRate", "")), 2),
            "n_projects":  int(b.get("numberProjects", 0)),
            "wikidata":    b.get("link") or "",
        })
    # Sort by EU budget descending
    out.sort(key=lambda x: x["eu_budget"], reverse=True)
    OUT_BENEF.write_text(
        json.dumps({"fetched": datetime.now(timezone.utc).isoformat(),
                    "total": len(out), "items": out},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"  saved {len(out):,} beneficiaries → {OUT_BENEF.name}")
    return out


# ── projects ──────────────────────────────────────────────────────────────────

def fetch_projects():
    print("Fetching projects…")
    progress = ROOT / "_progress_projects.json"
    raw = paginate("projects", progress, label="projects")
    out = []
    for p in raw:
        # labels and descriptions are arrays; take first element
        label = (p.get("labels") or [""])[0]
        desc  = (p.get("descriptions") or [""])[0]
        # strip HTML tags from description
        import re
        desc_clean = re.sub(r"<[^>]+>", " ", desc).strip()[:500]

        # Budgets are arrays (one per funding source / lot)
        total_budgets = p.get("totalBudgets") or []
        eu_budgets    = p.get("euBudgets") or []
        total = sum(eu_float(v) for v in total_budgets)
        eu    = sum(eu_float(v) for v in eu_budgets)

        start = (p.get("startTimes") or [""])[0]
        end   = (p.get("endTimes") or [""])[0]
        coords = (p.get("coordinates") or [""])[0]
        lat = lon = ""
        if coords and "," in coords:
            parts = coords.split(",")
            if len(parts) == 2:
                lon, lat = parts[0].strip(), parts[1].strip()

        qid = p.get("item", "")
        out.append({
            "id":          qid,
            "title":       label,
            "description": desc_clean,
            "total":       round(total, 2),
            "eu_budget":   round(eu, 2),
            "start":       start[:10] if start else "",
            "end":         end[:10] if end else "",
            "objectives":  p.get("objectiveIds") or [],
            "lat":         lat,
            "lon":         lon,
        })
    out.sort(key=lambda x: x["eu_budget"], reverse=True)
    OUT_PROJ.write_text(
        json.dumps({"fetched": datetime.now(timezone.utc).isoformat(),
                    "total": len(out), "items": out},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"  saved {len(out):,} projects → {OUT_PROJ.name}")
    return out


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    import sys
    force = "--force" in sys.argv

    ROOT.mkdir(parents=True, exist_ok=True)

    if not force and MANIFEST.exists() and OUT_BENEF.exists() and OUT_PROJ.exists():
        m = json.loads(MANIFEST.read_text(encoding="utf-8"))
        last = datetime.fromisoformat(m.get("last_run", "2000-01-01T00:00:00+00:00"))
        age_days = (datetime.now(timezone.utc) - last).days
        if age_days < 7:
            print(f"Kohesio data is {age_days}d old — skipping (use --force to refresh).")
            return

    benef = fetch_beneficiaries()
    proj  = fetch_projects()

    manifest = {
        "last_run":    datetime.now(timezone.utc).isoformat(),
        "n_benef":     len(benef),
        "n_projects":  len(proj),
        "country":     "CY",
        "source":      "kohesio.ec.europa.eu",
    }
    MANIFEST.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\nDone: {len(benef):,} beneficiaries, {len(proj):,} projects.")


if __name__ == "__main__":
    main()
