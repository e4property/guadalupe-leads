"""
fetch.py -- Guadalupe County Notice of (Substitute) Trustee's Sale scraper.

Guadalupe does not run a Tyler/publicsearch.us portal like Bexar/Dallas/Nueces.
Instead the county posts one compiled PDF per upcoming sale date at:

    https://www.guadalupetx.gov/page/open/5894/0/<YYYY-MM-DD>

(sale dates are always the first Tuesday of the month; the county appends new
notices to that PDF as they're filed in the weeks before the sale). This
script tries the next N first-Tuesdays, downloads whichever PDFs exist,
splits each into individual notices, and extracts what it can.

Address extraction (confirmed against real cached PDFs, 2026-09-18):
Every notice carries its property address in ONE of three places, tried in
this order:
  1. "Commonly known as: <addr>" line
  2. "Property Address:" / "Property Address/Mailing Address:" line
  3. A mail-merge header line (street + city + TX + zip, no labels) that
     appears a few lines above the "NOTICE OF ... SALE" title on notices
     that otherwise only give a legal description (Exhibit A) in the body.
Some notices genuinely have none of the three (address truly not resolvable
from the PDF) -- those are still included with a NO ADDRESS flag rather than
silently dropped, matching the Dallas/Bexar convention.

Usage:
  python scraper/fetch.py
"""
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pdfplumber

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

RECORDS_PATH = Path("docs/records.json")
TODAY_CT = datetime.now(ZoneInfo("America/Chicago")).replace(tzinfo=None)
RUN_TS = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")

# On-market checking (ported from nueces-leads 2026-09-25) -- flags leads
# already listed for sale/rent elsewhere via homeharvest (pip, MIT license)
# against Realtor.com's public page data, no API key/cost.
ON_MARKET_STATUSES      = {"FOR_SALE", "PENDING"}
ON_MARKET_FETCH_LIMIT   = 20   # max never-checked leads to look up per run
ON_MARKET_REFRESH_DAYS  = 7    # re-check a lead's market status at most this often
ON_MARKET_REFRESH_LIMIT = 10   # max already-checked leads to re-check per run

PAGE_IDS = ["5894", "7450"]  # county has switched the page id at least once (see 7450_0_2027-01-05 in scratch cache)
BASE = "https://www.guadalupetx.gov/page/open"

# 2026-10-01: Guadalupe CAD's live parcel database, found by reading the
# config behind their public GIS viewer (gis.bisclient.com/guadalupecad,
# an Esri Web AppBuilder app) -- its webmap (item 3230b16cebd24e5ea5436b1
# ee0c728e4 on guadalupecad.maps.arcgis.com) points at this ArcGIS Online
# hosted feature service. Confirmed live: capabilities include Query, no
# auth needed, 100,235 real parcels. Same vendor family as bexar-leads'
# TrueAutomation source. See enrich_from_gcad() below.
GCAD_PARCELS_URL = (
    "https://utility.arcgis.com/usrsvcs/servers/"
    "4a5a0e55fa144e5e966a7a937c925aca/rest/services/"
    "GuadalupeCADWebService/FeatureServer/0/query"
)

CITY_RE = r"(NEW\s+BRAUNFELS|SAN\s+ANTONIO|SEGUIN|CIBOLO|SCHERTZ|SELMA|MARION|MCQUEENEY|KINGSBURY|ZUEHL)"

ADDR_LABEL_RE = re.compile(
    r"(?:Commonly\s+known\s+as:?|Property\s+Address(?:/Mailing\s+Address)?:?)\s*"
    r"([0-9][^\n]{3,60}?)[.,]?\s*" + CITY_RE + r"\.?,?\s*(?:TX|TEXAS)\.?\s*(\d{5})",
    re.IGNORECASE,
)
# same label but address-only on its own line, city/zip missing (rare -- look only at the
# very next non-blank line for a bare "CITY, TX ZIP", never search the whole block (that
# grabbed unrelated addresses from elsewhere in the notice))
ADDR_LABEL_NOCITY_RE = re.compile(
    r"(?:Commonly\s+known\s+as:?|Property\s+Address(?:/Mailing\s+Address)?:?)\s*([0-9][^\n,.]{3,60})\n+\s*"
    + CITY_RE + r",?\s*TX\.?\s*(\d{5})",
    re.IGNORECASE,
)
HEADER_ADDR_RE = re.compile(
    r"^\s*(\d[0-9A-Za-z .'#-]{3,40}?)(?:\s+\d{8,}\b)?\.?\s+" + CITY_RE + r",?\s*TX\.?\s*(\d{5})\s*$",
    re.MULTILINE | re.IGNORECASE,
)
SALE_DATE_RE = re.compile(r"Date\s+of\s+Sale:\s*(\d{1,2})/(\d{1,2})/(\d{4})|Date:\s*([A-Za-z]+ \d{1,2},\s*\d{4})")
LOAN_AMT_RE = re.compile(r"original\s+principal\s+amount\s+of\s+\$([0-9,]+\.\d{2})", re.IGNORECASE)
INSTRUMENT_RE = re.compile(r"(?:INSTRUMENT\s+NO\.?|Instrument\s+No:?)\s*([A-Z0-9-]{6,20})", re.IGNORECASE)
FILE_NO_RE = re.compile(r"File\s+No\.?:?\s*([A-Z0-9-]{5,20})", re.IGNORECASE)

GRANTOR_A_RE = re.compile(r"with\s+([A-Z][A-Z0-9 ,.&'\-]{3,90}?),?\s+grantor\(s\)", re.IGNORECASE)
GRANTOR_B_RE = re.compile(r"Grantor\(s\)/Mortgagor\(s\):\s*\n?([A-Z][A-Za-z0-9 ,.&'\-\n]{3,90}?)\n\s*(?:Original\s+Beneficiary|Recorded\s+in)", re.IGNORECASE)
# 2026-09-22: a third template -- confirmed live on doc 202199004170 (Carlton
# Ray Creasy) -- uses a "Trustor(s): NAME, Original Beneficiary: ..." table
# label instead of "with X, grantor(s)" or "Grantor(s)/Mortgagor(s): X".
GRANTOR_C_RE = re.compile(r"Trustor\(s\):\s*([A-Z][A-Za-z0-9 ,.&'\-]{3,90}?),?\s*Original", re.IGNORECASE)

MORTGAGEE_A_RE = re.compile(r"([A-Z][A-Za-z0-9 ,.&'\-]{3,80}?)\s+is\s+the\s+current\s+mortgagee", re.IGNORECASE)
MORTGAGEE_B_RE = re.compile(r"Current\s+Beneficiary/Mortgagee:\s*\n?([A-Za-z][A-Za-z0-9 ,.&'\-\n]{3,90}?)\n\s*(?:Recorded\s+in|Mortgage\s+Servicer)", re.IGNORECASE)

# 2026-10-01: GCAD enrichment -- most notices give a platted "LOT X, BLOCK Y,
# [SUBDIVISION NAME]" legal description even when no street address appears
# anywhere else in the notice (confirmed live against real cached PDFs:
# "LOT 89, BLOCK 8, LAUBACH SUBDIVISION UNIT 4A...", "LOT 2, BLOCK 10, OF
# HANNAH HEIGHTS SUBDIVISION, UNIT 6..."). Guadalupe CAD's own parcel
# database stores tract_or_lot/block as separate plain fields (e.g. "907"/
# "3"), so lot+block is enough to look the parcel up directly -- see
# enrich_from_gcad() below. Doesn't catch metes-and-bounds-only
# descriptions (acreage parcels with no lot/block at all) -- those stay
# NO ADDRESS for now, same as before.
LOT_BLOCK_RE = re.compile(
    r"LOT\s+([0-9A-Z]{1,6}),?\s+BLOCK\s+([0-9A-Za-z]{1,6}),?\s+(?:OF\s+)?"
    r"([A-Z][A-Za-z0-9 .'&-]{2,60}?)(?:,?\s+UNIT\s+[0-9A-Za-z]+)?\s*,?\s*"
    r"(?:A(?:N)?\s+)?(?:SUBDIVISION|ADDITION)",
    re.IGNORECASE,
)

NOTICE_START_RE = re.compile(r"NOTICE\s+OF\s+(?:\[?SUBSTITUTE\]?\s*)?TRUSTEE'?S?\s+SALE|NOTICE\s+OF\s+FORECLOSURE\s+SALE", re.IGNORECASE)
# The county clerk stamps every notice, on filing, with its own standalone
# 6-digit control number (e.g. "000525") at the very top of the notice's
# first page. Unlike NOTICE_START_RE's title text -- which some multi-page
# notices repeat as a running header on EVERY page, over-splitting a single
# 3-page notice into 3 spurious blocks (confirmed live 2026-09-18: a 19-way
# split on title text was actually only 12 real notices) -- this control
# number appears exactly once per real notice, making it the reliable
# boundary.
CONTROL_NUM_RE = re.compile(r"(?m)^\s*(\d{6})\s*$")


def upcoming_sale_dates(n=6):
    """First Tuesday of each of the next n months. Starts from the current
    month but skips it if that month's first Tuesday has already passed
    (e.g. run on the 18th, this month's sale already happened)."""
    dates = []
    y, m = TODAY_CT.year, TODAY_CT.month
    while len(dates) < n:
        d = datetime(y, m, 1)
        while d.weekday() != 1:  # Tuesday
            d += timedelta(days=1)
        if d.date() >= TODAY_CT.date():
            dates.append(d)
        m += 1
        if m > 12:
            m = 1
            y += 1
    return dates


def download_pdf(sale_date):
    date_str = sale_date.strftime("%Y-%m-%d")
    for page_id in PAGE_IDS:
        url = f"{BASE}/{page_id}/0/{date_str}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            if data[:4] == b"%PDF":
                log.info(f"  downloaded {date_str} via page {page_id} ({len(data)} bytes)")
                return data, url
        except Exception as e:
            log.debug(f"  {date_str} page {page_id}: {e}")
    return None, None


def extract_text(pdf_bytes):
    import io
    pages = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            pages.append(page.extract_text() or "")
    return pages


def split_notices(pages):
    """Join pages with a marker, then split into per-notice blocks on the
    county clerk's own standalone 6-digit control number -- see
    CONTROL_NUM_RE's comment for why this beats splitting on the "NOTICE
    OF ... SALE" title text (repeated as a running header on some
    multi-page notices).
    """
    full = "\n---PAGEBREAK---\n".join(pages)
    starts = [m.start() for m in CONTROL_NUM_RE.finditer(full)]
    if not starts:
        # fall back to title-text splitting for a PDF format with no
        # control-number stamps at all
        starts = [m.start() for m in NOTICE_START_RE.finditer(full)]
        if not starts:
            return []
    blocks = []
    for i, s in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(full)
        blocks.append(full[s:end])
    return blocks


def clean_city(raw):
    return re.sub(r"\s+", " ", raw).strip().upper()


def clean_street(raw):
    """Barcode/tracking noise (long digit runs, sometimes with an OCR'd
    stray letter breaking it up, e.g. '000000 I 0860716') sometimes rides
    along after the real street text on the header-line match path. Cut
    the string at the first token that's mostly digits and 5+ chars."""
    s = re.sub(r"\s+", " ", raw).strip().rstrip(".,")
    tokens = s.split(" ")
    out = []
    for t in tokens:
        digits = sum(ch.isdigit() for ch in t)
        if len(t) >= 5 and digits >= len(t) - 1:
            break
        out.append(t)
    return " ".join(out).strip().rstrip(".,") or s


def extract_address(block):
    m = ADDR_LABEL_RE.search(block)
    if m:
        return clean_street(m.group(1)), clean_city(m.group(2)), m.group(3), "label"

    m = HEADER_ADDR_RE.search(block)
    if m:
        return clean_street(m.group(1)), clean_city(m.group(2)), m.group(3), "header"

    m = ADDR_LABEL_NOCITY_RE.search(block)
    if m:
        return clean_street(m.group(1)), clean_city(m.group(2)), m.group(3), "label_nextline"

    return "", "", "", "none"


def extract_owner(block):
    m = GRANTOR_A_RE.search(block)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip().rstrip(",")
    m = GRANTOR_B_RE.search(block)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip().rstrip(",")
    m = GRANTOR_C_RE.search(block)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip().rstrip(",")
    return ""


def extract_lender(block):
    m = MORTGAGEE_B_RE.search(block)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip().rstrip(",")
    m = MORTGAGEE_A_RE.search(block)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip().rstrip(",")
    return ""


def extract_legal_lot_block(block):
    """(lot, block_num, subdivision_name_sig) or (None, None, None).
    subdivision_name_sig is normalized (upper, collapsed whitespace, no
    trailing punctuation) -- used to disambiguate when a GCAD lot+block
    query returns more than one candidate (same lot/block numbers reused
    in a different subdivision elsewhere in the county)."""
    m = LOT_BLOCK_RE.search(block)
    if not m:
        return None, None, None
    lot = m.group(1).strip().upper()
    blk = m.group(2).strip().upper()
    # "BLOCK l" -- a lowercase L misread for "1" on at least one real
    # notice (confirmed: "LOT 1, BLOCK l, OF LILY SPRINGS, UNIT 2").
    if blk == "L":
        blk = "1"
    subdiv_sig = re.sub(r"\s+", " ", m.group(3)).strip().rstrip(",.")
    return lot, blk, subdiv_sig


def extract_doc_number(block, sale_date, idx):
    m = INSTRUMENT_RE.search(block)
    if m:
        return m.group(1)
    m = FILE_NO_RE.search(block)
    if m:
        return m.group(1)
    return f"GDL-{sale_date.strftime('%Y%m%d')}-{idx:03d}"


def build_record(block, sale_date, idx):
    street, city, zip_, addr_source = extract_address(block)
    owner = extract_owner(block)
    lender = extract_lender(block)
    loan_m = LOAN_AMT_RE.search(block)
    loan_amount = loan_m.group(1).replace(",", "") if loan_m else ""
    doc_number = extract_doc_number(block, sale_date, idx)
    legal_lot, legal_block, legal_subdiv = extract_legal_lot_block(block)

    flags = ["NEW"]
    if not street:
        flags.append("NO ADDRESS - LEGAL DESC ONLY")
    if not owner:
        flags.append("NO OWNER - PARSE MISS")

    days_until = (sale_date.date() - TODAY_CT.date()).days

    return {
        "type": "NOF",
        "source": "guadalupe_pdf",
        "county": "guadalupe",
        "owner": owner.title() if owner else "",
        "address": street if street else "",
        "mail_addr": "",
        "city": city,
        "zip": zip_,
        "school_dist": "",
        "date_filed": "",
        "sale_date": sale_date.strftime("%m/%d/%Y"),
        "days_until_sale": days_until,
        "run_ts": RUN_TS,
        "is_new": True,
        "duplicate": False,
        "absentee": False,
        "flags": flags,
        "doc_number": doc_number,
        "lender": lender,
        "loan_amount": loan_amount,
        "loan_date": "",
        "trustee": "",
        "sale_date_arcgis": "",
        "tenure_years": None,
        "tenure_score_bonus": 0,
        "prop_id": "",
        "deed_date": "",
        "last_sale_amt": "",
        "appr_history": [],
        "appr_trend": "",
        "appraised_value": "",
        "annual_taxes": "",
        "land_value": "",
        "stacked": False,
        "score": 8 if street else 4,
        "_addr_source": addr_source,  # diagnostic only, stripped before commit
        "_legal_lot": legal_lot,  # internal, stripped before commit -- see enrich_from_gcad()
        "_legal_block": legal_block,
        "_legal_subdiv": legal_subdiv,
    }


def norm_addr(rec):
    a = (rec.get("address") or "").strip().upper()
    sd = (rec.get("sale_date") or "").strip()
    return (a, sd) if a else None


def load_known_docs():
    if not RECORDS_PATH.exists():
        return {}, set(), {}, []
    prev = json.loads(RECORDS_PATH.read_text(encoding="utf-8"))
    # 2026-09-22: used to be a bare set of doc_numbers -- once a doc_number
    # was seen once, it was skipped forever, even if owner/address/loan_amount
    # all came back blank that first time (e.g. a grantor-label format
    # extract_owner() didn't cover yet, added later). Confirmed live on doc
    # 202199004170 (Carlton Ray Creasy): loan_amount is plainly extractable
    # ($164,244.00, right there in the PDF body) but stayed blank on the
    # dashboard indefinitely because this doc_number was already "known".
    # Now a dict keyed by doc_number so main() can tell complete from
    # incomplete and only skip the former.
    known_docs = {r.get("doc_number"): r for r in prev if r.get("doc_number")}
    # The pre-existing manually-seeded records (source=guadalupe_pdf_manual)
    # use their own doc-number scheme (transcribed TS-/case IDs, e.g.
    # "CCFile-202199004170") that never matches this script's own doc
    # numbers (build_record() would produce "202199004170", no prefix) --
    # doc_number alone missed 21 of 37 as true duplicates on a live test run
    # (2026-09-18) -- same address+sale_date already covered by a manual
    # entry, re-added as a "new" auto entry with none of that record's
    # existing ARV/ghl_pushed enrichment. Guard on (address, sale_date) too,
    # and -- 2026-09-22 -- also use it as the backfill lookup key for exactly
    # these manually-seeded records, since doc_number will never match them.
    known_addrs = {norm_addr(r) for r in prev if norm_addr(r)}
    known_by_addr = {norm_addr(r): r for r in prev if norm_addr(r)}
    return known_docs, known_addrs, known_by_addr, prev


# Fields build_record() actually produces from the PDF text -- safe to
# backfill into an existing incomplete record. Never touches dashboard-owned
# fields (ghl_pushed, dash_phone, arv_estimate, on_market*, notes, etc.).
SCRAPER_OWNED_FIELDS = [
    "owner", "address", "city", "zip", "lender", "loan_amount",
    "mail_addr", "appraised_value", "prop_id", "deed_date",  # 2026-10-01: GCAD-sourced
]


def record_complete(r):
    return bool(r.get("owner") and r.get("address") and r.get("loan_amount"))


def backfill(existing, rec):
    """Fill blank scraper-owned fields on an existing record from a fresh
    parse. Never touches dashboard-owned fields. Returns the list of field
    names actually changed."""
    # 2026-12-24: records checked by hand against the notice are never refilled from a
    # later parse (merged notice blocks can carry a neighbor's values).
    if existing.get("hand_verified"):
        return []
    changed = []
    for field in SCRAPER_OWNED_FIELDS:
        if not existing.get(field) and rec.get(field):
            existing[field] = rec[field]
            changed.append(field)
    return changed


# ── GCAD parcel enrichment (2026-10-01) ────────────────────────────────────────
def _gcad_query(where):
    url = GCAD_PARCELS_URL + "?" + urllib.parse.urlencode({
        "where": where,
        "outFields": "file_as_name,legal_desc,tract_or_lot,block,situs_num,"
                      "situs_street,situs_street_prefx,situs_street_sufix,"
                      "situs_city,situs_zip,addr_line1,addr_city,addr_state,zip,"
                      "market,Deed_Date,prop_id",
        "resultRecordCount": "10",
        "f": "json",
    })
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [f["attributes"] for f in data.get("features", [])]


def _gcad_pick_candidate(candidates, subdiv_sig):
    """Lot+block alone is usually unique, but not always (same numbers can
    recur in a different subdivision elsewhere in the county) -- when more
    than one candidate comes back, prefer one whose legal_desc contains the
    notice's own subdivision name word(s)."""
    if len(candidates) == 1:
        return candidates[0]
    if not subdiv_sig:
        return candidates[0]
    sig_words = [w for w in re.split(r"\s+", subdiv_sig.upper()) if len(w) >= 4]
    for c in candidates:
        legal = (c.get("legal_desc") or "").upper()
        if any(w in legal for w in sig_words):
            return c
    return candidates[0]


_GCAD_SUFFIXES = {"DRIVE","DR","LANE","LN","ROAD","RD","BOULEVARD","BLVD","STREET","ST","AVENUE","AVE","COURT","CT","CIRCLE","CIR",
    "PARKWAY","PKWY","TRAIL","TRL","PLACE","PL","TERRACE","TER","CROSSING","XING","BEND","BND","COVE","CV","POINT","PT","HIGHWAY","HWY",
    "LOOP","WAY","RUN","PATH","CREEK","CRK","RIDGE","RDG","HILL","HL","PASS","PS"}


def enrich_by_address(records):
    """2026-12-02: records that already have a street address but no owner / value / mail address (the lot+block path above skips them).
    Matches situs_num + situs_street on the GCAD parcel layer; accepted only when exactly one parcel fits."""
    targets = [r for r in records if r.get("address") and not (r.get("prop_id") and r.get("appraised_value") and r.get("owner"))]
    hits = 0
    for rec in targets:
        toks = re.findall(r"[A-Z0-9]+", rec["address"].upper())
        if len(toks) < 2 or not toks[0].isdigit():
            continue
        core = toks[1:]
        if core and core[-1] in _GCAD_SUFFIXES:
            core = core[:-1]
        if not core:
            continue
        name = " ".join(core).replace("'", "''")
        try:
            cands = _gcad_query(f"situs_num='{toks[0]}' AND UPPER(situs_street) LIKE '{name}%'")
        except Exception as e:
            log.warning(f"  GCAD address lookup failed for {rec['address']}: {e}")
            continue
        if len({c.get("prop_id") for c in cands}) != 1:
            continue
        c = cands[0]
        if not rec.get("owner") and c.get("file_as_name"):
            rec["owner"] = str(c["file_as_name"]).title()
            rec["flags"] = [f for f in rec.get("flags", []) if f != "NO OWNER - PARSE MISS"]
            rec["enrich_source"] = "GCAD:address (owner from roll)"
        if not rec.get("mail_addr") and c.get("addr_line1"):
            rec["mail_addr"] = ", ".join(str(x) for x in (c.get("addr_line1"), c.get("addr_city"), c.get("addr_state"), c.get("zip")) if x)
        if not rec.get("appraised_value") and c.get("market"):
            rec["appraised_value"] = c["market"]
        if not rec.get("prop_id") and c.get("prop_id"):
            rec["prop_id"] = c["prop_id"]
        if not rec.get("deed_date") and c.get("Deed_Date"):
            rec["deed_date"] = c["Deed_Date"]
        hits += 1
        time.sleep(0.2)
    log.info(f"GCAD address enrichment: {hits}/{len(targets)} matched a parcel")


def enrich_from_gcad(records):
    """Fills address/owner/mail address/value for any record that captured
    a LOT/BLOCK legal description (see extract_legal_lot_block) but is
    still missing data -- covers the ~1/3 of notices whose only property
    identifier is a platted lot/block, not a street address. Metes-and-
    bounds-only notices (no lot/block at all) aren't covered -- those still
    need a different approach (abstract/survey matching) if tackled later.
    """
    targets = [
        r for r in records
        if r.get("_legal_lot") and r.get("_legal_block")
        and (not r.get("address") or not r.get("owner"))
    ]
    hits = 0
    for rec in targets:
        lot = rec["_legal_lot"].replace("'", "''")
        blk = rec["_legal_block"].replace("'", "''")
        where = f"UPPER(tract_or_lot)='{lot}' AND UPPER(block)='{blk}'"
        try:
            candidates = _gcad_query(where)
        except Exception as e:
            log.warning(f"  GCAD lookup failed for lot={lot} block={blk}: {e}")
            continue
        if not candidates:
            continue
        c = _gcad_pick_candidate(candidates, rec.get("_legal_subdiv"))

        if not rec.get("address") and c.get("situs_num") and c.get("situs_street"):
            parts = [c.get("situs_street_prefx"), c["situs_street"], c.get("situs_street_sufix")]
            rec["address"] = f"{c['situs_num']} " + " ".join(p for p in parts if p)
            if c.get("situs_city"):
                rec["city"] = clean_city(c["situs_city"])
            if c.get("situs_zip"):
                rec["zip"] = str(c["situs_zip"])[:5]
        if not rec.get("owner") and c.get("file_as_name"):
            rec["owner"] = str(c["file_as_name"]).title()
        if not rec.get("mail_addr") and c.get("addr_line1"):
            mail_parts = [c.get("addr_line1"), c.get("addr_city"), c.get("addr_state"), c.get("zip")]
            rec["mail_addr"] = ", ".join(str(p) for p in mail_parts if p)
        if not rec.get("appraised_value") and c.get("market"):
            rec["appraised_value"] = c["market"]
        if not rec.get("prop_id") and c.get("prop_id"):
            rec["prop_id"] = c["prop_id"]
        if not rec.get("deed_date") and c.get("Deed_Date"):
            rec["deed_date"] = c["Deed_Date"]

        if rec.get("address"):
            rec["flags"] = [f for f in rec.get("flags", []) if f != "NO ADDRESS - LEGAL DESC ONLY"]
        if rec.get("owner"):
            rec["flags"] = [f for f in rec.get("flags", []) if f != "NO OWNER - PARSE MISS"]
        rec["score"] = 8 if rec.get("address") else rec.get("score", 4)
        hits += 1
        time.sleep(0.2)  # light pacing -- live ArcGIS Online service, no need to hammer it

    log.info(f"GCAD enrichment: {hits}/{len(targets)} lot/block lookups matched a parcel")


# ── On-market status (ported from nueces-leads 2026-09-25) ────────────────────
_OM_STREET_SUFFIX_WORDS = {
    "ST", "STREET", "DR", "DRIVE", "RD", "ROAD", "AVE", "AVENUE", "LN", "LANE",
    "CT", "COURT", "BLVD", "BOULEVARD", "WAY", "CIR", "CIRCLE", "TRL", "TRAIL",
    "PL", "PLACE", "PKWY", "PARKWAY", "LOOP", "RUN", "PASS", "XING", "CROSSING",
    "COVE", "BND", "BEND", "VW", "VIEW", "HOLW", "HOLLOW", "RDG", "RIDGE",
    "MDW", "MDWS", "MEADOW", "MEADOWS", "GLN", "GLEN", "HL", "HILL", "HLS",
    "HILLS", "PT", "POINT", "SQ", "SQUARE", "TER", "TERRACE", "WALK", "GRV",
    "GROVE", "VLY", "VALLEY", "N", "S", "E", "W", "NE", "NW", "SE", "SW",
}


def _om_street_core_tokens(street):
    street = str(street) if street is not None else ""
    if street in ("nan", "<NA>", "None"):
        street = ""
    s = re.sub(r"[^A-Z0-9 ]", " ", street.upper())
    return [t for t in s.split() if t not in _OM_STREET_SUFFIX_WORDS]


def _om_address_matches(searched_addr, searched_zip, row_street, row_zip):
    """Verify a HomeHarvest/Realtor.com search result actually corresponds to
    the property searched for -- confirmed live (bexar-leads, 2026-09-22)
    that scrape_property() silently returns its best guess even when
    nothing real matches. Require the house number to match exactly, at
    least one distinctive street-name word to overlap, and zip to match
    when both sides have one."""
    searched_tokens = _om_street_core_tokens(searched_addr)
    row_tokens = _om_street_core_tokens(row_street)
    if not searched_tokens or not row_tokens:
        return False
    searched_num = searched_tokens[0] if searched_tokens[0].isdigit() else None
    row_num = row_tokens[0] if row_tokens[0].isdigit() else None
    if not searched_num or searched_num != row_num:
        return False
    if not (set(searched_tokens[1:]) & set(row_tokens[1:])):
        return False
    sz = str(searched_zip) if searched_zip is not None else ""
    rz = str(row_zip) if row_zip is not None else ""
    sz = "" if sz in ("nan", "<NA>", "None") else sz.strip()[:5]
    rz = "" if rz in ("nan", "<NA>", "None") else rz.strip()[:5]
    if sz and rz and sz != rz:
        return False
    return True


def _om_first_matching_row(df, searched_addr, searched_zip):
    for _, row in df.iterrows():
        if _om_address_matches(searched_addr, searched_zip, row.get("street"), row.get("zip_code")):
            return row
    return None


def fetch_on_market_status(records):
    """
    Flags leads already listed for sale/rent elsewhere via homeharvest
    (pip, MIT license) against Realtor.com's public page data -- no API
    key, no cost. Soft dependency: any failure (network, no match, library
    error) just leaves on_market unset for that lead rather than breaking
    the run. Two passes: never-checked leads first (ON_MARKET_FETCH_LIMIT),
    then a refresh of already-checked leads older than
    ON_MARKET_REFRESH_DAYS (ON_MARKET_REFRESH_LIMIT).
    """
    import pandas as pd
    from homeharvest import scrape_property

    def clean(val):
        if val is None or pd.isna(val):
            return None
        s = str(val).strip()
        return None if s in ("", "nan", "<NA>", "None") else val

    cutoff = datetime.now(ZoneInfo("UTC")) - timedelta(days=ON_MARKET_REFRESH_DAYS)

    def is_real_address(addr):
        return bool(addr) and addr.strip()[:1].isdigit()

    def needs_check(r):
        if not is_real_address(r.get("address")):
            return False
        checked_at = r.get("on_market_checked_at")
        if not checked_at:
            return True
        try:
            parsed = datetime.strptime(checked_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=ZoneInfo("UTC"))
            return parsed < cutoff
        except Exception:
            return True

    never_checked = [r for r in records if is_real_address(r.get("address")) and not r.get("on_market_checked_at")]
    stale_checked = [r for r in records if is_real_address(r.get("address")) and r.get("on_market_checked_at") and needs_check(r)]

    candidates = never_checked[:ON_MARKET_FETCH_LIMIT] + stale_checked[:ON_MARKET_REFRESH_LIMIT]

    if not candidates:
        log.info("On-market: no eligible leads — skipping")
        return records

    log.info(f"On-market: {len(never_checked[:ON_MARKET_FETCH_LIMIT])} new + "
             f"{len(stale_checked[:ON_MARKET_REFRESH_LIMIT])} refresh "
             f"(caps={ON_MARKET_FETCH_LIMIT}/{ON_MARKET_REFRESH_LIMIT})")
    changed = 0
    errors = 0

    for rec in candidates:
        full_addr = f"{rec['address']}, {rec.get('city', '')}, TX {rec.get('zip', '')}".strip(", ")
        try:
            df = scrape_property(location=full_addr, listing_type=["for_sale", "pending"])
            now_iso = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
            was_on_market = bool(rec.get("on_market"))

            if df is None or len(df) == 0:
                rec["on_market_checked_at"] = now_iso
                continue

            row = _om_first_matching_row(df, rec["address"], rec.get("zip"))
            if row is None:
                log.info(f"  On-market [{rec.get('doc_number')}] {full_addr}: "
                         f"{len(df)} result(s) returned but none verified against this address -- treating as no match")
                rec["on_market_checked_at"] = now_iso
                continue

            status = clean(row.get("status")) or ""
            rec["on_market"] = status in ON_MARKET_STATUSES
            rec["on_market_status"] = status
            rec["on_market_checked_at"] = now_iso

            if rec["on_market"] != was_on_market:
                changed += 1
                log.info(f"  On-market [{rec.get('doc_number')}] {full_addr}: "
                         f"{was_on_market} -> {rec['on_market']} (status={status})")
        except Exception as e:
            log.warning(f"  On-market [{rec.get('doc_number')}] {full_addr}: error: {e}")
            errors += 1
        finally:
            time.sleep(1)

    log.info(f"On-market: {changed} status changes, {errors} errors out of {len(candidates)} candidates")
    return records


def main():
    known_docs, known_addrs, known_by_addr, prev_records = load_known_docs()
    new_records = []
    skipped_dupe_addr = 0
    total_blocks = 0
    addr_hits = 0
    backfilled = 0

    for sale_date in upcoming_sale_dates():
        pdf_bytes, url = download_pdf(sale_date)
        if not pdf_bytes:
            log.info(f"{sale_date.strftime('%Y-%m-%d')}: no PDF posted yet")
            continue
        pages = extract_text(pdf_bytes)
        blocks = split_notices(pages)
        log.info(f"{sale_date.strftime('%Y-%m-%d')}: {len(blocks)} notices in PDF ({url})")
        total_blocks += len(blocks)

        for idx, block in enumerate(blocks):
            rec = build_record(block, sale_date, idx)
            # Enrich from GCAD before the dedup/backfill decision below, so
            # it reaches BOTH brand-new leads and the existing backlog --
            # backfill() further down copies whatever this fills onto an
            # already-known record via SCRAPER_OWNED_FIELDS.
            if rec.get("_legal_lot") and rec.get("_legal_block") and (not rec["address"] or not rec["owner"]):
                enrich_from_gcad([rec])
            na = norm_addr(rec)
            existing = known_docs.get(rec["doc_number"]) or (known_by_addr.get(na) if na else None)
            if existing is not None:
                if not record_complete(existing):
                    # backfill in place -- never touch dashboard-owned
                    # fields (ghl_pushed, dash_phone, arv_estimate,
                    # on_market*, notes, etc.)
                    changed = backfill(existing, rec)
                    if changed:
                        backfilled += 1
                        log.info(f"  backfilled {existing.get('doc_number')}: {', '.join(changed)}")
                continue
            if na and na in known_addrs:
                # covers both "already in records.json" and "already added
                # earlier in this same run" (e.g. one real notice that this
                # PDF's messier page-stamp layout split into two blocks,
                # confirmed live 2026-09-18 on the Oct 6 PDF: 309 Sunrose
                # Lane came back twice under two different doc numbers)
                skipped_dupe_addr += 1
                continue
            if rec["address"]:
                addr_hits += 1
            known_docs[rec["doc_number"]] = rec
            if na:
                known_addrs.add(na)
            new_records.append(rec)

    log.info(f"ADDRESS extraction: {addr_hits}/{len(new_records)} new notices yielded a street address "
              f"(out of {total_blocks} total notices seen across all sale-date PDFs)")
    log.info(f"Skipped {skipped_dupe_addr} notices already covered by an existing record (same address+sale_date)")
    log.info(f"Backfilled {backfilled} existing incomplete record(s) with fields this run could now extract")

    for r in new_records:
        r.pop("_addr_source", None)
        r.pop("_legal_lot", None)
        r.pop("_legal_block", None)
        r.pop("_legal_subdiv", None)

    # drop past-sale-date prev records the same way purge_past_leads.py would on next run;
    # just append new ones here, purge runs separately per repo convention.
    # prev_records entries were mutated in place above for any backfills.
    all_records = prev_records + new_records
    try:
        enrich_by_address(all_records)
    except Exception as e:
        log.warning(f"GCAD address enrichment skipped: {e}")

    try:
        all_records = fetch_on_market_status(all_records)
    except Exception as e:
        log.warning(f"On-market status error: {e}")

    # 2026-11-12 privacy: phones, notes and lookup dates live ONLY in the private repo
    # (e4property/e4-leads-private). Never publish them; public records get dash_has_phone only.
    for _r in all_records:
        if _r.get("dash_phone"):
            _r["dash_has_phone"] = True
        for _k in ("dash_phone", "dash_notes", "dash_searched_at"):
            _r.pop(_k, None)

    RECORDS_PATH.write_text(json.dumps(all_records, indent=2), encoding="utf-8")
    print(f"new={len(new_records)} backfilled={backfilled}")


if __name__ == "__main__":
    main()
