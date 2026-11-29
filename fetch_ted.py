"""Fetch Cyprus contract award notices from TED (EU Tenders Electronic Daily).

TED covers above-threshold contracts published in the Official Journal of the EU.
This supplements the GL dataset (data.gov.cy) which only includes awards reported
to the Γενικό Λογιστήριο — many authorities (including newer municipalities) report
to eProcurement/TED but not to GL.

Outputs data/ted_awards.csv with the same 21 columns as all_awards.csv.
Only new notices (not already in ted_awards.csv) are downloaded each run.
XMLs are cached locally in data/ted_raw/ to avoid re-downloading on local runs;
GitHub Actions re-downloads only new notices (ted_awards.csv is committed to git).

Award notice subtypes covered:
  25 = CAN — standard above-threshold
  29 = CAN — utilities
  30 = CAN — social and other specific services
  32 = CAN — defence
  33 = CAN — concessions
  38 = CAN — light regime

Source: api.ted.europa.eu (no API key required), data is CC BY 4.0.
"""
import csv, io, json, re, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent / "data"
TED_RAW = ROOT / "ted_raw"
TED_MANIFEST = ROOT / "ted_manifest.json"
OUTPUT = ROOT / "ted_awards.csv"

TED_SEARCH = "https://api.ted.europa.eu/v3/notices/search"
UA = {"User-Agent": "cy-spending-watch/0.1 (+https://github.com/mtouloup/cy-spending-watch; public-interest transparency)"}

AWARD_SUBTYPES = [25, 29, 30, 32, 33, 38]

HEADER = [
    "CFTID", "CfT CA Unique ID", "ORGANIZATIONNAME", "CA_TYPE", "CA_TYPE_EL",
    "CFTTITLE", "Date Published", "Tenders Submission Deadline", "Procedure El",
    "Contract Type El", "Most Economically Advantageous Tender",
    "Above or Below threshold", "EU funding", "EONAMES", "EOs number",
    "EONAME", "Estimated Value", "AWARDEDCONTRVALUE", "AWARDDATE", "CPVCODES",
    "source_file",
]

PROCEDURE_MAP = {
    "open": "Ανοικτή",
    "restricted": "Κλειστή",
    "competitive-dialogue": "Ανταγωνιστικός Διάλογος",
    "neg-wo-call": "Διαπραγμάτευση χωρίς δημοσίευση",
    "negotiated": "Διαπραγμάτευση χωρίς δημοσίευση",
    "competitive-with-neg": "Ανταγωνιστική διαδικασία με διαπραγμάτευση",
    "innovation-partnership": "Σύμπραξη Καινοτομίας",
}

CONTRACT_MAP = {
    "supplies": "Αγαθά",
    "services": "Υπηρεσίες",
    "works": "Έργα",
    "social-other": "Υπηρεσίες",
}


# ── HTTP helpers ──────────────────────────────────────────────────────────────

def post_json(url, payload, tries=4):
    for i in range(tries):
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = {**UA, "Content-Type": "application/json", "Accept": "application/json"}
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1))


def get_xml(pub_number, tries=4):
    url = f"https://ted.europa.eu/en/notice/{pub_number}/xml"
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception:
            if i == tries - 1:
                return None
            time.sleep(5 * (i + 1))


# ── XML parsing ───────────────────────────────────────────────────────────────

def parse_xml(xml, pub_number, pub_date):
    # Build org id → name map (prefer Greek)
    orgs = {}
    for org_block in re.findall(r"<efac:Organization>(.*?)</efac:Organization>", xml, re.DOTALL):
        oid = re.search(r'<cbc:ID schemeName="organization">(.*?)</cbc:ID>', org_block)
        name = (re.search(r'<cbc:Name languageID="ELL">(.*?)</cbc:Name>', org_block) or
                re.search(r"<cbc:Name[^>]*>(.*?)</cbc:Name>", org_block))
        if oid and name:
            orgs[oid.group(1).strip()] = name.group(1).strip()

    # Buyer: ContractingParty → org reference
    buyer_name = ""
    cp = re.search(r"<cac:ContractingParty>(.*?)</cac:ContractingParty>", xml, re.DOTALL)
    if cp:
        ref = re.search(r"<cbc:ID>(.*?)</cbc:ID>", cp.group(1))
        if ref:
            buyer_name = orgs.get(ref.group(1).strip(), "")

    # Winner: TenderingParty → Tenderer org reference
    winner_name = ""
    tp = re.search(r"<efac:TenderingParty>(.*?)</efac:TenderingParty>", xml, re.DOTALL)
    if tp:
        tenderer = re.search(r"<efac:Tenderer>(.*?)</efac:Tenderer>", tp.group(1), re.DOTALL)
        if tenderer:
            ref = re.search(r"<cbc:ID>(.*?)</cbc:ID>", tenderer.group(1))
            if ref:
                winner_name = orgs.get(ref.group(1).strip(), "")
    if not winner_name:
        winner_name = orgs.get("ORG-0002", "")

    # Total awarded value (from NoticeResult — sum across lots)
    val = re.search(r"<cbc:TotalAmount currencyID=\"EUR\">(.*?)</cbc:TotalAmount>", xml)
    awarded = val.group(1).strip() if val else ""

    # Award date: "2023-11-29+02:00" or "2023-11-29Z" → dd-mm-yyyy 00:00:00
    award_date = ""
    dm = re.search(r"<cbc:AwardDate>([\d\-]+)", xml)
    if dm:
        parts = dm.group(1).split("-")
        if len(parts) == 3:
            award_date = f"{parts[2]}-{parts[1]}-{parts[0]} 00:00:00"

    # CPV (first occurrence)
    cpv = re.search(r"<cbc:ItemClassificationCode[^>]*>(.*?)</cbc:ItemClassificationCode>", xml)
    cpv_code = cpv.group(1).strip() if cpv else ""

    # Title: longest Greek name that is not a buyer/winner name or very short
    org_name_set = set(orgs.values())
    best_title = ""
    for name in re.findall(r'<cbc:Name languageID="ELL">(.*?)</cbc:Name>', xml):
        name = name.strip()
        if name not in org_name_set and len(name) > len(best_title):
            best_title = name
    if not best_title:
        for name in re.findall(r"<cbc:Name[^>]*>(.*?)</cbc:Name>", xml):
            name = name.strip()
            if name not in org_name_set and len(name) > len(best_title):
                best_title = name

    # Procedure type (BT-105)
    proc = re.search(r'<cbc:ProcurementTypeCode[^>]*>(.*?)</cbc:ProcurementTypeCode>', xml)
    procedure = PROCEDURE_MAP.get(proc.group(1).strip() if proc else "", "")

    # Contract type (BT-23)
    ct = (re.search(r'<cbc:ProcurementSubTypeCode[^>]*>(.*?)</cbc:ProcurementSubTypeCode>', xml) or
          re.search(r'<cbc:ContractTypeCode[^>]*>(.*?)</cbc:ContractTypeCode>', xml))
    contract_type = CONTRACT_MAP.get(ct.group(1).strip() if ct else "", "")

    # Publication date: strip trailing Z/timezone
    pub_date_clean = re.sub(r"[Z+].*$", "", str(pub_date))

    return {
        "CFTID": f"TED-{pub_number}",
        "CfT CA Unique ID": pub_number,
        "ORGANIZATIONNAME": buyer_name,
        "CA_TYPE": "", "CA_TYPE_EL": "",
        "CFTTITLE": best_title[:250],
        "Date Published": pub_date_clean,
        "Tenders Submission Deadline": "",
        "Procedure El": procedure,
        "Contract Type El": contract_type,
        "Most Economically Advantageous Tender": "",
        "Above or Below threshold": "Άνω του ορίου",
        "EU funding": "",
        "EONAMES": winner_name,
        "EOs number": "1" if winner_name else "",
        "EONAME": winner_name,
        "Estimated Value": "",
        "AWARDEDCONTRVALUE": awarded,
        "AWARDDATE": award_date,
        "CPVCODES": cpv_code,
        "source_file": "ted",
    }


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    TED_RAW.mkdir(parents=True, exist_ok=True)

    # Load previously processed publication numbers from ted_awards.csv
    existing_pubs = set()
    if OUTPUT.exists():
        with open(OUTPUT, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                existing_pubs.add(row.get("CfT CA Unique ID", ""))
    print(f"Already have {len(existing_pubs)} TED notices in ted_awards.csv")

    # Paginate through all CY award subtypes to collect publication numbers
    all_pubs = []  # (pub_number, pub_date, subtype)
    for subtype in AWARD_SUBTYPES:
        page = 1
        while True:
            resp = post_json(TED_SEARCH, {
                "query": f"notice-subtype={subtype} AND organisation-country-buyer=CYP",
                "page": page, "limit": 250,
                "fields": ["notice-subtype", "publication-date"],
            })
            notices = resp.get("notices", [])
            all_pubs.extend(
                (n["publication-number"], n.get("publication-date", ""), subtype)
                for n in notices
            )
            if len(notices) < 250:
                break
            page += 1
            time.sleep(0.5)
        subtype_count = sum(1 for p in all_pubs if p[2] == subtype)
        print(f"  subtype {subtype}: {subtype_count} notices in TED")

    new_pubs = [(p, d, s) for p, d, s in all_pubs if p not in existing_pubs]
    print(f"Total in TED: {len(all_pubs)} | New to fetch: {len(new_pubs)}")

    if not new_pubs:
        print("Nothing new. Exiting.")
        return

    # Download and parse new notices
    new_rows = []
    failed = []
    for i, (pub, pub_date, subtype) in enumerate(new_pubs, 1):
        # Local XML cache (useful for local dev; GitHub Actions workspace is ephemeral)
        xml_path = TED_RAW / f"{pub}.xml"
        if xml_path.exists():
            xml = xml_path.read_text(encoding="utf-8", errors="replace")
        else:
            xml = get_xml(pub)
            if not xml:
                print(f"  failed to download: {pub}")
                failed.append(pub)
                continue
            xml_path.write_text(xml, encoding="utf-8")
            time.sleep(0.3)  # polite rate limit

        try:
            row = parse_xml(xml, pub, pub_date)
            # Skip EU-wide framework contracts where Cyprus is a beneficiary but
            # not the actual contracting authority (buyer name not in XML)
            if not row["ORGANIZATIONNAME"]:
                continue
            new_rows.append(row)
        except Exception as e:
            print(f"  parse error {pub}: {e}")
            failed.append(pub)

        if i % 100 == 0:
            print(f"  processed {i}/{len(new_pubs)}...")

    # Append new rows to ted_awards.csv
    write_header = not OUTPUT.exists()
    with open(OUTPUT, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=HEADER)
        if write_header:
            w.writeheader()
        w.writerows(new_rows)

    # Update manifest
    manifest = json.loads(TED_MANIFEST.read_text(encoding="utf-8")) if TED_MANIFEST.exists() else {}
    manifest["last_run"] = datetime.now(timezone.utc).isoformat()
    manifest["total_known"] = len(all_pubs)
    manifest["total_in_csv"] = len(existing_pubs) + len(new_rows)
    if failed:
        manifest["last_failed"] = failed
    TED_MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Done: {len(new_rows)} new notices appended, {len(failed)} failed")
    if failed:
        print(f"Failed pub numbers: {failed[:10]}")


if __name__ == "__main__":
    main()
