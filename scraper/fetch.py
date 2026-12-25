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
import hashlib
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
from PIL import ImageChops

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

CITY_RE = r"(NEW\s+BRAUNFELS|SAN\s+ANTONIO|SAN\s+MARCOS|UNIVERSAL\s+CITY|CONVERSE|NEW\s+BERLIN|GERONIMO|STAPLES|LULING|NIXON|SEGUIN|CIBOLO|SCHERTZ|SELMA|MARION|MCQUEENEY|KINGSBURY|ZUEHL)"

INSTRUMENT_RE = re.compile(r"(?:INSTRUMENT\s+NO\.?|Instrument\s+No:?)\s*([A-Z0-9-]{6,20})", re.IGNORECASE)
FILE_NO_RE = re.compile(r"File\s+No\.?:?\s*([A-Z0-9-]{5,20})", re.IGNORECASE)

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


# 2026-12-25: the clerk's control number often OCRs as junk ("0006~0", "00 os21"),
# which merged several notices into one block and mixed their owners and amounts.
# The purple "POSTED" stamp on each notice's first page is read from the page
# image instead: first pages measure 200+ purple pixels at 40 dpi, others under 15.
STAMP_MIN_PIXELS = 60


def is_stamped(image):
    """True when a rendered page carries the clerk's purple POSTED stamp."""
    r, g, b = image.convert("RGB").split()
    blue = ImageChops.subtract(b, g).point(lambda v: 255 if v > 45 else 0)
    red = ImageChops.subtract(r, g).point(lambda v: 255 if v > 8 else 0)
    return ImageChops.multiply(blue, red).histogram()[255] >= STAMP_MIN_PIXELS


def extract_text(pdf_bytes):
    """(page_texts, stamped_flags) for one compiled notice PDF."""
    import io
    pages, stamped = [], []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            pages.append(page.extract_text() or "")
            try:
                stamped.append(is_stamped(page.to_image(resolution=40).original))
            except Exception as e:
                log.warning(f"  stamp check failed on page {len(pages)}: {e}")
                stamped.append(False)
    return pages, stamped


def split_notices(pages, stamped=None):
    """One text block per notice. A notice starts on a page with the POSTED
    stamp, or with a readable control number in its first lines. Falls back to
    the control number / title text for a PDF with no colored stamps at all.
    """
    if stamped and any(stamped):
        starts = []
        for i, text in enumerate(pages):
            top = [ln.strip() for ln in text.split("\n") if ln.strip()][:3]
            if stamped[i] or any(CONTROL_NUM_RE.fullmatch(ln) for ln in top):
                starts.append(i)
        starts[0] = 0
        ends = starts[1:] + [len(pages)]
        return ["\n---PAGEBREAK---\n".join(pages[s:e]) for s, e in zip(starts, ends)]

    full = "\n---PAGEBREAK---\n".join(pages)
    starts = [m.start() for m in CONTROL_NUM_RE.finditer(full)]
    if not starts:
        starts = [m.start() for m in NOTICE_START_RE.finditer(full)]
        if not starts:
            return []
    ends = starts[1:] + [len(full)]
    return [full[s:e] for s, e in zip(starts, ends)]


# ── Field extraction (rewritten 2026-12-25) ──────────────────────────────────
# Every rule below comes from a layout seen in the county's Jan-Mar 2027 PDFs.
# When a value cannot be read with confidence it is left blank.

def flatten(block):
    return re.sub(r"\s+", " ", block.replace("---PAGEBREAK---", " ")).strip()


def clean_city(raw):
    return re.sub(r"\s+", " ", raw).strip().upper()


def clean_street(raw):
    """Drop loan-number / barcode noise that can follow the street text."""
    s = re.sub(r"\s+", " ", raw).strip().rstrip(".,")
    out = []
    for t in s.split(" "):
        digits = sum(ch.isdigit() for ch in t)
        if out and len(t) >= 5 and digits >= len(t) - 1:
            break
        out.append(t)
    return " ".join(out).strip().rstrip(".,") or s


_STREET = r"(\d{1,6}\s+[A-Za-z][A-Za-z0-9 .'&#-]{2,45}?)"
_CITY_ZIP = r"[.,]?\s*" + CITY_RE + r"[.,]?\s*(?:TX|TEXAS)\.?,?\s*(\d{5})"
ADDR_LABEL_RE = re.compile(
    r"(?:Commonly\s+known\s+as|(?:Property|Reported)\s+Address(?:\s*/\s*Mailing\s+Address)?)\s*[:;]?\s*"
    + _STREET + _CITY_ZIP, re.IGNORECASE)
# A bare "123 Name St, CITY, TX 78155" line: the header of many notices, or the "// ADDRESS" page footer.
ADDR_LINE_RE = re.compile(r"^\W*(?:[\w-]+\s*//\s*)?" + _STREET + _CITY_ZIP, re.IGNORECASE | re.MULTILINE)
# Courthouse, trustee and servicer offices that appear in notices but are never the property.
_OFFICE_RE = re.compile(r"COURT\s+ST|BLANCO\s+R|IH[\s-]*10|CONGRESS|DALLAS\s+P|CYPRESS\s+WATERS|SUITE|\bSTE\b|\bPMB\b", re.IGNORECASE)


ZIP_CITY = {"78155": "SEGUIN", "78108": "CIBOLO", "78154": "SCHERTZ", "78124": "MARION",
            "78130": "NEW BRAUNFELS", "78666": "SAN MARCOS"}


def extract_address(block):
    flat = flatten(block)
    for m in ADDR_LABEL_RE.finditer(flat):
        if not _OFFICE_RE.search(m.group(1)):
            return clean_street(m.group(1)), clean_city(m.group(2)), m.group(3), "label"
    m = re.search(r"(?:Property|Reported)\s+Address\s*[:;]?\s*" + _STREET + r"[.,]\s*[A-Za-z!]{3,}[.,]?\s*TX\.?\s*(\d{5})",
                  flat, re.IGNORECASE)
    if m and m.group(2) in ZIP_CITY and not _OFFICE_RE.search(m.group(1)):
        return clean_street(m.group(1)), ZIP_CITY[m.group(2)], m.group(2), "label_zip"
    lines = block.split("\n")
    for part in ("\n".join(lines[:20]), "\n".join(ln for ln in lines if "//" in ln)):
        for m in ADDR_LINE_RE.finditer(part):
            if not _OFFICE_RE.search(m.group(0)):
                return clean_street(m.group(1)), clean_city(m.group(2)), m.group(3), "line"
    return "", "", "", "none"


_OWNER_PATTERNS = [
    r"ORIGINAL MORTGAGOR\s*:\s*(.+?)\s*(?:ORIGINAL MORTGAGEE|MORTGAGE SERV)",
    r"Original Mortgagor\s*/\s*Grantor\s*[:;]\s*(.+?)\s*(?:foreclosure of|Original Beneficiary|Current)",
    r"executed by (.{3,120}?),? and payable",
    r"Grantor\(s\)\s*/\s*Mortg\w*(?:\(s\))?\s*:\s*(.+?)\s*(?:LEGAL DESCRIPTION|Original |PROPERTY)",
    r"Grantor\(s\)\s*:\s*(.+?)\s*(?:Original (?:Trustee|Mortgag|Benefic)|Current|Recording|Trustee\s*:)",
    r"Grantor ?\(?s\)?\s+(.{3,90}?)\s+Deed of Trust Date",
    r"Trustor\(s\)\s*:\s*(.+?)\s*Original",
    r"\bwith (.{3,120}?),? (?:\()?grantor\(s\)",
    r"\bwith (.{3,120}?),? as Grantor\(s\)",
    r"WHEREAS, on [\d/]+,? (.+?),? as Grantor",
    r"WHEREAS, (.{3,120}?) delivered that one certain Deed of Trust",
    r"(?:Deed of Trust|Trust or Contract Lien) executed by (.{3,120}?)(?:,? securing|,? secures|,? securi|,? provides|,? to secure)",
    r"executed by (.{3,100}?),? (?:provides|securing|secures|to secure)",
    r"executed by ([A-Z][A-Z .,'&-]{5,100}?) \d\. ",
    r"\bGrantor\s*:\s*(.+?)\s*(?:Trustee|Lender|Substitute|Recorded|of Guadalupe|Secures)",
    r"Borrower\s*:?\s+([A-Z][A-Z .'-]{5,60}?) became indebted",
    r", ([A-Z][A-Z .'-]{5,60}?) \(\"Borrower\"\) became",
    r"WHEREAS, ([A-Z][A-Z .'-]{5,60}?) \(\"Borrower\"\)",
]

_DESCRIPTORS = [
    r"\bwho acquired\b.*$", r",?\s*\bjoined\b.*$", r",?\s*\bas\b.*$",
    r",?\s*\bsolely\b.*$",
    r",?\s*\b(?:a )?(?:husband and wife|wife and husband|wife and wife|married to each other|married couple)\b",
    r",?\s*\b(?:an? )?(?:un)?(?:married|single)\s+(?:man|woman|person)\b",
    r",?\s*\bunmarried\b", r",\s*(?:wife|husband)\b",
]


def clean_owner(raw):
    s = re.sub(r"\s+", " ", raw or "").strip()
    s = re.sub(r"\([^)]*\)", "", s)                     # ("Borrower")
    s = re.sub(r"(?<=[A-Z])1(?=[A-Z])", "I", s)          # OCR: YZAGU1RRE
    s = re.sub(r"(?<=[A-KM-Z])l(?=[A-Z])", "I", s)       # OCR: MlCHELLE
    s = re.sub(r"^(?:o?puty|oeputy|deputy)\s+", "", s, flags=re.IGNORECASE)   # clerk stamp bleed
    s = re.sub(r"^(?:[A-Z][a-z]+ \d{1,2}, ?\d{4}|[\dIl ]{1,3}/\s?\d{1,2}/\d{4})\s+", "", s)
    for pat in _DESCRIPTORS:
        s = re.sub(pat, "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*;\s*", " and ", s)
    s = re.sub(r"\s+", " ", s).strip(" ,.&")
    s = re.sub(r"\s+and$", "", s, flags=re.IGNORECASE).strip(" ,.")
    if not (5 <= len(s) <= 80) or re.search(r"\d", s) or len(s.split()) < 2:
        return ""
    if re.search(r"mortgag|trustee|deed|property|county|lender|beneficiary|\bnote\b|grantor|borrower", s, re.IGNORECASE):
        return ""
    return s


def _owner_two_column(block):
    """"Deed of Trust Date: Grantor(s)/Mortgagor(s):" forms: the names run from the date line down to
    the beneficiary heading."""
    lines = [ln.strip() for ln in block.split("\n")]
    for i, ln in enumerate(lines):
        if re.search(r"Gra\w{1,3}or\(s\s*\)\s*/\s*Mortgagor\(s\)", ln, re.IGNORECASE):
            names = []
            for nxt in lines[i + 1:i + 5]:
                if re.search(r"Beneficiary|Mortgagee|LEGAL", nxt, re.IGNORECASE):
                    break
                names.append(nxt)
            joined = " ".join(names)
            m = re.match(r"^[\dIl ]{1,3}/\s?\d{1,2}\s?/\d{4}\s+(.+)$", joined)
            if m:
                return clean_owner(m.group(1))
    return ""


def extract_owner(block):
    owner = _owner_two_column(block)
    if owner:
        return owner
    flat = flatten(block)
    for pat in _OWNER_PATTERNS:
        for m in re.finditer(pat, flat, re.IGNORECASE):
            owner = clean_owner(m.group(1))
            if owner:
                return owner
    return ""


def extract_lender(block):
    flat = flatten(block)
    patterns = [
        r"([A-Z][A-Za-z0-9 ,.&'-]{3,70}?),? is (?:the )?current mortgagee",
        r"Current Mortgagee\s*:\s*(.+?)\s*(?:Mortgage Servicer|Recording|Property|$)",
        r"([A-Z][A-Za-z0-9 ,.&'-]{3,60}?) is representing the Current",
        r"MORTGAGE SERVICER\s*:\s*(.+?)\s*(?:DEED OF TRUST|Mortgage Servicer|Address|Property)",
        r"payable to the order of (?!Lender)([A-Z][A-Za-z0-9 ,.&'-]{3,60}?(?:LLC|Inc\.?|Bank|Corporation|N\.A\.))",
    ]
    for pat in patterns:
        for m in re.finditer(pat, flat, re.IGNORECASE):
            s = re.split(r"(?<=[a-z]{2})\. ", m.group(1))[-1].strip(" ,.")
            company = re.match(r"(.*?\b(?:LLC|Inc|N\.A\.|Corporation|Company|Association|Bank))\b", s, re.IGNORECASE)
            s = re.sub(r"^A\s+(?=[A-Z]{2,4}\s)", "", company.group(1) if company else s)
            if 3 < len(s) <= 70 and not re.search(r"\d|executed|\bnote\b|blvd|whose|obligation|the sale|mortgage servicer|or less|if not",
                                                 s, re.IGNORECASE):
                return s
    return ""


# "$" often OCRs as "5" and "1" as "I", so amounts are normalized before parsing.
_AMT = r"(?:\(\s*)?(?:US\s*)?[$§]\s*([\dIl][\dIl, ]{2,12}\.\s?\d{2})"
_LOAN_PATTERNS = [
    r"original pr[il1]ncipal (?:\w{3,8} )?[^$§]{0,8}" + _AMT,
    r"original principal (?:amount|sum) of [A-Z0-9/ -]{10,120}?\(\s*(?:US\s*)?[$§]\s*([\d,]+\.\d{2})",
    r"Original Principal(?: Amount)?\s*:?\s*" + _AMT,
    r"original amount\s*(?:of)?\s*" + _AMT,
    r"principal amount\s*(?::\s*o\s*f|of)?\s*" + _AMT,
    r"Note dated [^$]{3,40}? in the amount of\s*" + _AMT,
    r"Deed of Trust Dated:[^$]{3,40}?Amount:\s*" + _AMT,
    r"principal amount of 5(\d{3},\d{3}\.\d{2})",
]


def extract_loan_amount(block):
    flat = flatten(block)
    for pat in _LOAN_PATTERNS:
        m = re.search(pat, flat, re.IGNORECASE)
        if not m:
            continue
        raw = re.sub(r"[ ,]", "", m.group(1)).replace("I", "1").replace("l", "1")
        try:
            value = float(raw)
        except ValueError:
            continue
        if 1000 <= value <= 5000000:
            return f"{value:.2f}"
    return ""


_DATE = r"([A-Za-z]{3,9}\.? ?\d{1,2}, ?\d{4}|\d{1,2}/\d{1,2}/\d{4})"
_DATE_PATTERNS = [
    r"Grantor\(s\s*\)\s*/\s*Mortgagor\(s\):?\s*" + _DATE,
    r"Deed of Trust or Contract Lien dated " + _DATE,
    r"Deed of Trust (?:is )?dated:? " + _DATE,
    r"DEED OF TRUST DATED " + _DATE,
    r"Deed of Trust Date:? " + _DATE,
    r"Deed of Trust Dated:? " + _DATE,
    r"Date:\s*" + _DATE + r"\s*Grantor",
    r"WHEREAS, on " + _DATE,
    r"Deed of Trust (?:\(\"Deed of Trust\"\): )?Dated: " + _DATE,
]


def extract_loan_date(block):
    flat = flatten(block)
    for pat in _DATE_PATTERNS:
        m = re.search(pat, flat, re.IGNORECASE)
        if not m:
            continue
        s = re.sub(r"\s+", " ", m.group(1).replace(".", "")).strip()
        s = re.sub(r",(?=\d)", ", ", s)
        for fmt in ("%m/%d/%Y", "%B %d, %Y", "%b %d, %Y"):
            try:
                d = datetime.strptime(s, fmt)
            except ValueError:
                continue
            if 1980 <= d.year <= TODAY_CT.year:
                return d.strftime("%m/%d/%Y")
    return ""


_LOT_BLOCK_RES = [
    re.compile(r"\bLOT\s+([0-9A-Z]{1,5}),?\s+(?:IN\s+)?BLOCK\s+([0-9A-Za-z]{1,4})\s*[,.]?\s+(.{3,90})", re.IGNORECASE),
]
_SUBDIV_END_RE = re.compile(
    r"\s*(?:,|\.\s|\(|\bACCORDING\b|\bSUBD\w*|\bSUBDM\w*|\bADDITION\b|\bAN ADDITION\b|\bA SUBD|\bSITUATED\b|"
    r"\bIN THE\b|\bIN GUADALUPE\b|\bCITY OF\b|\bGUADALUPE\b|\bPUD\b|\bP\.U\.D|\bUNIT\b|\bPHASE|\bSECTION\b|\bNO\.\s)",
    re.IGNORECASE)
_UNIT_RE = re.compile(r"\b(?:UNIT|PHASES?|SECTION|NO\.)\s*[-#]?\s*([0-9A-Z]{1,3}(?:-[0-9A-Z]{1,3})?)\b", re.IGNORECASE)


_NUMBER_WORDS = {"ONE": "1", "TWO": "2", "THREE": "3", "FOUR": "4", "FIVE": "5", "SIX": "6",
                 "SEVEN": "7", "EIGHT": "8", "NINE": "9", "TEN": "10",
                 "I": "1", "II": "2", "III": "3", "IV": "4", "V": "5", "VI": "6"}


def norm_unit(u):
    """'1B', 'IB', '-E3', '3-A', 'TWO' and 'II' compare as 1B, 1B, E3, 3A, 2 and 2."""
    u = re.sub(r"[^0-9A-Z]", "", (u or "").upper())
    u = _NUMBER_WORDS.get(u, u)
    if re.fullmatch(r"I[A-Z]?", u):
        u = "1" + u[1:]
    return u.lstrip("0")


def extract_legal_lot_block(block):
    """(lot, block, subdivision, unit) from the platted legal description, or (None,)*4."""
    flat = flatten(block)
    for rx in _LOT_BLOCK_RES:
        for m in rx.finditer(flat):
            lot, blk, rest = m.group(1).upper(), m.group(2).upper(), m.group(3)
            if blk == "L":
                blk = "1"
            rest = re.sub(r"^(?:OF\s+)?(?:(?:THE\s+)?(?:FINAL|AMENDING)\s+PLAT\s+OF\s+)?(?:THE\s+)?", "", rest, flags=re.IGNORECASE)
            end = _SUBDIV_END_RE.search(rest)
            name = (rest[:end.start()] if end else rest[:50]).strip(" -,.")
            if re.match(r"(?:OF\s+)?(?:NEW )?CITY BLOCK", name, re.IGNORECASE) or len(name) < 3:
                continue
            unit = _UNIT_RE.search(rest[:90])
            return lot, blk, name, (unit.group(1) if unit else "")
    return None, None, None, None


def notice_key(block):
    """Fingerprint of a notice's own opening text: the same PDF pages give the same key on every
    run, even for scans too poor to read."""
    return hashlib.sha1(re.sub(r"[^A-Z0-9]", "", block.upper())[:1500].encode()).hexdigest()[:12]


def extract_doc_number(block, sale_date, idx):
    m = INSTRUMENT_RE.search(block)
    if m and re.search(r"\d{4}", m.group(1)):
        return m.group(1)
    m = FILE_NO_RE.search(block)
    if m and re.search(r"\d{4}", m.group(1)):
        return m.group(1)
    # Built from the notice's own text, not its position, so the id does not shift
    # when the county adds notices to the same PDF.
    return f"GDL-{sale_date.strftime('%Y%m%d')}-{notice_key(block)[:8]}"


def build_record(block, sale_date, idx):
    street, city, zip_, addr_source = extract_address(block)
    owner = extract_owner(block)
    lender = extract_lender(block)
    loan_amount = extract_loan_amount(block)
    doc_number = extract_doc_number(block, sale_date, idx)
    legal_lot, legal_block, legal_subdiv, legal_unit = extract_legal_lot_block(block)

    hint = re.search(r"CITY OF " + CITY_RE, flatten(block), re.IGNORECASE)

    flags = ["NEW"]
    if not street and not owner:
        flags.append("UNREADABLE SCAN - CHECK THE PDF")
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
        "notice_key": notice_key(block),
        "lender": lender,
        "loan_amount": loan_amount,
        "loan_date": extract_loan_date(block),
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
        "_legal_unit": legal_unit,
        "_city_hint": clean_city(hint.group(1)) if hint else "",
    }


def load_records():
    if not RECORDS_PATH.exists():
        return []
    return json.loads(RECORDS_PATH.read_text(encoding="utf-8"))


def _addr_key(rec):
    toks = re.findall(r"[A-Z0-9]+", (rec.get("address") or "").upper())
    return (toks[0], toks[1]) if len(toks) >= 2 and toks[0].isdigit() else None


def _name_tokens(rec):
    skip = {"AND", "LLC", "INC", "THE", "III", "TRUST"}
    return {t for t in re.findall(r"[A-Z]+", (rec.get("owner") or "").upper()) if len(t) > 2 and t not in skip}


def _amount(rec):
    try:
        return float(rec.get("loan_amount") or 0)
    except ValueError:
        return 0.0


def find_existing(rec, records):
    """The record already on file for this notice, or None. Address decides when both have one;
    otherwise document number, borrower name, then loan amount."""
    same_sale = [r for r in records if r.get("sale_date") == rec.get("sale_date")]
    for r in same_sale:
        if rec.get("notice_key") and r.get("notice_key") == rec["notice_key"]:
            return r
    key = _addr_key(rec)
    if key:
        for r in same_sale:
            if _addr_key(r) == key:
                return r
    open_ = [r for r in same_sale if not (key and _addr_key(r))]
    names = _name_tokens(rec)
    for r in open_:
        other = _name_tokens(r)
        if r.get("doc_number") == rec.get("doc_number") and not (names and other and not names & other):
            return r
    for r in open_:
        if len(names & _name_tokens(r)) >= 2:
            return r
    for r in open_:
        if _amount(rec) and _amount(r) == _amount(rec):
            return r
    return None


# Fields build_record() actually produces from the PDF text -- safe to
# backfill into an existing incomplete record. Never touches dashboard-owned
# fields (ghl_pushed, dash_phone, arv_estimate, on_market*, notes, etc.).
SCRAPER_OWNED_FIELDS = [
    "owner", "address", "city", "zip", "lender", "loan_amount",
    "mail_addr", "appraised_value", "prop_id", "deed_date",  # 2026-10-01: GCAD-sourced
    "loan_date",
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
def _gcad_query(where, count=10):
    url = GCAD_PARCELS_URL + "?" + urllib.parse.urlencode({
        "where": where,
        "outFields": "file_as_name,legal_desc,tract_or_lot,block,situs_num,"
                      "situs_street,situs_street_prefx,situs_street_sufix,"
                      "situs_city,situs_zip,addr_line1,addr_city,addr_state,zip,"
                      "market,Deed_Date,prop_id",
        "resultRecordCount": str(count),
        "f": "json",
    })
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [f["attributes"] for f in data.get("features", [])]


_SUBDIV_GENERIC = {"SUBDIVISION", "SUBD", "SUB", "ADDITION", "UNIT", "UN", "PHASE", "PHASES", "PH",
                   "SECTION", "SEC", "THE", "OF", "PUD", "NO", "AC"}
def _subdiv_parts(name):
    """Split a subdivision name into (name words, unit designators)."""
    words, units = [], set()
    name = re.sub(r"(?<=\w)\.(?=\w)", "", name)                 # HILl.S, P.U.D
    name = re.sub(r"(?<=[A-KM-Z])l(?=[A-Z])", "I", name).upper()    # OCR: SPRlNGS
    name = re.sub(r"\b(UNIT|PH)\s*-?\s*(?=\w)", r"\1 ", name)        # UNIT2, UNIT-E3
    name = re.sub(r"(?<=\w)-(?=\w)", "", name)                      # 3-A
    for tok in re.findall(r"[A-Z0-9]+", name):
        tok = _NUMBER_WORDS.get(tok, tok)
        if tok in _SUBDIV_GENERIC:
            continue
        if any(c.isdigit() for c in tok) or len(tok) == 1 or re.fullmatch(r"I[A-Z]", tok):
            units.add(norm_unit(tok))
        else:
            words.append(tok)
    return words, units


def _gcad_pick_candidate(candidates, subdiv, unit):
    """The one parcel whose subdivision name matches the notice, or None. Lot and block numbers
    repeat all over the county, so a parcel is never taken on those alone."""
    words, units = _subdiv_parts(subdiv or "")
    if unit:
        units.add(norm_unit(unit))
    units |= {u[0] + "B" for u in units if re.fullmatch(r"\d8", u)}   # OCR reads 1B as 18
    if not words:
        return None
    matches = []
    for c in candidates:
        legal = (c.get("legal_desc") or "").upper()
        legal = re.sub(r"\bLOT:\s*\S+|\bBLK:\s*\S+|\bADDN:", " ", legal)   # "LOT: 1 BLK: 2 NAME" form
        c_words, c_units = _subdiv_parts(re.split(r"\bBLOCK\b", legal)[0])
        if set(c_words) == set(words):
            matches.append((c, c_units))
    if units:
        exact = [(c, u) for c, u in matches if units & u]
        matches = exact or [(c, u) for c, u in matches if not u]
    if len({c.get("prop_id") for c, _ in matches}) != 1:
        return None
    return matches[0][0]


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
            rec["flags"].append("OWNER FROM COUNTY ROLL - VERIFY")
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
        words, _ = _subdiv_parts(rec.get("_legal_subdiv") or "")
        if not words:
            continue
        blocks_in = "'I','1'" if blk == "I" else f"'{blk}'"   # OCR: "BLOCK I" may be 1
        where = (f"UPPER(tract_or_lot)='{lot}' AND UPPER(block) IN ({blocks_in}) "
                 f"AND UPPER(legal_desc) LIKE '%{words[0]}%'")
        try:
            candidates = _gcad_query(where, count=100)
        except Exception as e:
            log.warning(f"  GCAD lookup failed for lot={lot} block={blk}: {e}")
            continue
        c = _gcad_pick_candidate(candidates, rec.get("_legal_subdiv"), rec.get("_legal_unit"))
        if c is None:
            continue

        if not rec.get("address") and c.get("situs_num") and c.get("situs_street"):
            parts = [c.get("situs_street_prefx"), c["situs_street"], c.get("situs_street_sufix")]
            rec["address"] = f"{c['situs_num']} " + " ".join(p for p in parts if p)
            if c.get("situs_city"):
                rec["city"] = clean_city(c["situs_city"])
            if c.get("situs_zip"):
                rec["zip"] = str(c["situs_zip"])[:5]
        if not rec.get("owner") and c.get("file_as_name"):
            rec["owner"] = str(c["file_as_name"]).title()
            rec.setdefault("flags", []).append("OWNER FROM COUNTY ROLL - VERIFY")
        if not rec.get("mail_addr") and c.get("addr_line1"):
            mail_parts = [c.get("addr_line1"), c.get("addr_city"), c.get("addr_state"), c.get("zip")]
            rec["mail_addr"] = ", ".join(str(p) for p in mail_parts if p)
        if not rec.get("appraised_value") and c.get("market"):
            rec["appraised_value"] = c["market"]
        if not rec.get("prop_id") and c.get("prop_id"):
            rec["prop_id"] = c["prop_id"]
        if not rec.get("deed_date") and c.get("Deed_Date"):
            rec["deed_date"] = c["Deed_Date"]

        if rec.get("address") and not rec.get("city"):
            rec["city"] = rec.get("_city_hint", "")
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
    prev_records = load_records()
    new_records = []
    skipped_known = 0
    total_blocks = 0
    addr_hits = 0
    backfilled = 0

    for sale_date in upcoming_sale_dates():
        pdf_bytes, url = download_pdf(sale_date)
        if not pdf_bytes:
            log.info(f"{sale_date.strftime('%Y-%m-%d')}: no PDF posted yet")
            continue
        pages, stamped = extract_text(pdf_bytes)
        blocks = split_notices(pages, stamped)
        log.info(f"{sale_date.strftime('%Y-%m-%d')}: {len(blocks)} notices in PDF ({url})")
        total_blocks += len(blocks)

        for idx, block in enumerate(blocks):
            rec = build_record(block, sale_date, idx)
            # Enrich from GCAD before matching, so it reaches both brand-new leads and
            # the existing backlog through backfill() below.
            if rec.get("_legal_lot") and rec.get("_legal_block") and (not rec["address"] or not rec["owner"]):
                enrich_from_gcad([rec])
            existing = find_existing(rec, prev_records + new_records)
            if existing is not None:
                skipped_known += 1
                existing.setdefault("notice_key", rec["notice_key"])
                if not record_complete(existing):
                    # backfill in place -- never touch dashboard-owned fields
                    # (ghl_pushed, dash_phone, arv_estimate, on_market*, notes, etc.)
                    changed = backfill(existing, rec)
                    if changed:
                        backfilled += 1
                        log.info(f"  backfilled {existing.get('doc_number')}: {', '.join(changed)}")
                continue
            if rec["address"]:
                addr_hits += 1
            used = {r.get("doc_number") for r in prev_records + new_records}
            base, n = rec["doc_number"], 2
            while rec["doc_number"] in used:
                rec["doc_number"] = f"{base}-{n}"
                n += 1
            new_records.append(rec)

    log.info(f"ADDRESS extraction: {addr_hits}/{len(new_records)} new notices yielded a street address "
              f"(out of {total_blocks} total notices seen across all sale-date PDFs)")
    log.info(f"{skipped_known} notices already covered by an existing record")
    log.info(f"Backfilled {backfilled} existing incomplete record(s) with fields this run could now extract")

    for r in new_records:
        r.pop("_addr_source", None)
        r.pop("_legal_lot", None)
        r.pop("_legal_block", None)
        r.pop("_legal_subdiv", None)
        r.pop("_legal_unit", None)
        r.pop("_city_hint", None)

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
