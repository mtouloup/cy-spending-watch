"""Nightly fetch of Cyprus public procurement awards from data.gov.cy.

Reads the dataset's DCAT-AP index, downloads only files that are new or changed,
keeps a dated copy of every version (evidence if a record is later changed or removed),
and merges all years into data/all_awards.csv.

Source: data.gov.cy dataset 780, "Κατάλογος Δημοσίων Συμβάσεων που Κατακυρώθηκαν"
(Γενικό Λογιστήριο), licence CC BY 4.0, updated monthly.
"""
import csv, hashlib, io, json, sys, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

INDEX = "https://data.gov.cy/el/dataset/780/dcat-ap-2.0/json"
UA = {"User-Agent": "cy-spending-watch/0.1 (+https://github.com/; public-interest transparency project)"}
ROOT = Path(__file__).parent / "data"
RAW, SNAP = ROOT / "raw", ROOT / "snapshots"
MANIFEST = ROOT / "manifest.json"


def get(url, tries=3):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                return r.read()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1))


def distributions(index):
    out = []
    for d in index.get("dcat:Distribution", []):
        url = d.get("dcat:downloadURL", {}).get("@rdf:resource")
        if not url:
            continue
        out.append({"title": d.get("dct:title", ""), "url": url,
                    "bytes": int(float(d.get("dcat:byteSize", {}).get("#", 0) or 0))})
    return out


def year_key(title):
    # "Δημόσιες Συμβάσεις που Κατακυρώθηκαν 2009-2012" -> "2009-2012"
    return title.rsplit(" ", 1)[-1].strip()


def main():
    for p in (RAW, SNAP):
        p.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    index = json.loads(get(INDEX))
    dists = distributions(index)
    if not dists:
        sys.exit("No distributions in the index: the format may have changed. Failing so the job alerts.")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%MZ")
    changed = []
    for d in dists:
        key = year_key(d["title"])
        prev = manifest.get(key, {})
        if prev.get("url") == d["url"] and prev.get("bytes") == d["bytes"] and (RAW / f"{key}.csv").exists():
            continue  # unchanged per the index: skip download
        data = get(d["url"])
        sha = hashlib.sha256(data).hexdigest()
        if sha == prev.get("sha256"):
            manifest[key] = {**prev, "url": d["url"], "bytes": d["bytes"]}
            continue
        (RAW / f"{key}.csv").write_bytes(data)
        (SNAP / f"{key}__{now}.csv").write_bytes(data)  # keep every version
        manifest[key] = {"title": d["title"], "url": d["url"], "bytes": d["bytes"],
                         "sha256": sha, "fetched": now, "previous_sha256": prev.get("sha256")}
        changed.append(key)
        print(f"updated {key} ({len(data):,} bytes)")

    missing = set(manifest) - {year_key(d["title"]) for d in dists}
    for key in missing:
        print(f"WARNING: {key} is no longer listed in the index; keeping our copy")
        manifest[key]["delisted"] = now

    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # merge all years into one file with a source column
    # Columns that are known source-data artifacts and should be dropped:
    #   "Date Published_1" in 2022 is an exact duplicate of "Date Published".
    DROP_COLS = {"Date Published_1"}

    # First pass: build a union of all column names (preserving first-seen order)
    # so future new columns are not silently dropped.
    # file_orig_headers stores the FULL original header (including DROP_COLS) so
    # that idx in the second pass maps to correct original file positions.
    seen, header = set(), []
    file_orig_headers = {}
    for f in sorted(RAW.glob("*.csv")):
        text = f.read_bytes().decode("utf-8-sig", errors="replace")
        r = csv.reader(io.StringIO(text))
        orig_h = [c.strip() for c in next(r)]
        file_orig_headers[f] = orig_h
        for c in orig_h:
            if c not in DROP_COLS and c not in seen:
                seen.add(c); header.append(c)

    KNOWN_COLS = {"CFTID","CfT CA Unique ID","ORGANIZATIONNAME","CA_TYPE","CA_TYPE_EL",
                  "CFTTITLE","Date Published","Tenders Submission Deadline","Procedure El",
                  "Contract Type El","Most Economically Advantageous Tender",
                  "Above or Below threshold","EU funding","EONAMES","EOs number","EONAME",
                  "Estimated Value","AWARDEDCONTRVALUE","AWARDDATE","CPVCODES"}
    new_cols = set(header) - KNOWN_COLS
    if new_cols:
        print(f"WARNING: new columns not seen before: {sorted(new_cols)}")

    rows = []
    for f in sorted(RAW.glob("*.csv")):
        text = f.read_bytes().decode("utf-8-sig", errors="replace")
        r = csv.reader(io.StringIO(text))
        next(r)  # skip header (already captured)
        # idx uses original positions so DROP_COLS don't shift indices of later columns
        idx = {c: i for i, c in enumerate(file_orig_headers[f]) if c not in DROP_COLS}
        for row in r:
            if row:
                rows.append([row[idx[c]] if c in idx and idx[c] < len(row) else "" for c in header] + [f.stem])
    with open(ROOT / "all_awards.csv", "w", newline="", encoding="utf-8-sig") as out:
        w = csv.writer(out); w.writerow(header + ["source_file"]); w.writerows(rows)
    print(f"{len(dists)} files listed, {len(changed)} changed, {len(rows):,} award rows in all_awards.csv")
    Path(ROOT / "CHANGED").write_text("\n".join(changed), encoding="utf-8")


if __name__ == "__main__":
    main()
