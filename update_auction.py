#!/usr/bin/env python3
"""
update_auction.py
=================

Daily updater that pulls the latest USDA AMS livestock auction reports
for the two dominant Montana cattle auction yards (PAYS and BLS) plus
the statewide weekly summary, parses them into structured JSON, and
writes the results to the repo.

Data sources (all publicly accessible, no auth):
    AMS_1773  Miles City Livestock Commission - Miles City, MT (Tue)
    AMS_1774  Public Auction Yards (PAYS) - Billings, MT (Wed)
    AMS_1776  Public Auction Yards (PAYS) - Billings, MT (Fri)
    AMS_1775  Billings Livestock Commission (BLS) - Billings, MT (Mon weigh-up)
    AMS_1777  Billings Livestock Commission (BLS) - Billings, MT (Thu)
    AMS_1778  Montana Weekly Livestock Auction Summary

The per-barn reports (1773/1774/1776/1777) post the day of or after each
sale, while AMS_1778 only posts the Monday after its Sun-Sat week. AMS_1778
is the sum of those barn reports -- including AMS_1775, the Monday
weigh-up sale BLS runs through the fall, whose omission here understated
the statewide week by 873 head (w/e 2026-10-17) and 1,303 head
(w/e 2026-10-24), so this script also builds the week's
statewide figures itself as soon as the barn reports land
(auction/mt_composite_latest.json, source_key "mt_composite"), and checks
them against AMS_1778 once it posts (auction/mt_composite_check.json).

    AMS_2772  Northern Livestock Video Auction (NLVA)   - seasonal video
    AMS_2713  Superior Livestock Auction                 - seasonal video
    AMS_3242  Western Video Market (WVM)                 - seasonal video

The three video sales are consolidated into auction/video_latest.json (the
freshest sale across them), which backs the iOS Market page video card.

Each PDF is a USDA AMS Livestock Weighted Average Report containing:
    - Sale date, total receipts, category breakdown
    - Market narrative (analyst commentary on demand, trends, CME)
    - Price tables by category: Head | Wt Range | Avg Wt | Price Range | Avg Price

The script downloads the PDFs, extracts text via pdftotext, parses
the structured data, and writes JSON files. It also maintains a
running history file for trend analysis.

Requires pdftotext (poppler-utils) on the system PATH.
Standard library only otherwise — runs in GitHub Actions with
poppler pre-installed on ubuntu-latest.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

AMS_BASE = "https://www.ams.usda.gov/mnreports"
USER_AGENT = "honestcattle-auction-updater/1.0 (+https://honestcattle.net)"
REQUEST_TIMEOUT = 30

REPORTS = {
    "miles_city": {"id": "AMS_1773", "name": "Miles City Livestock Commission", "day": "Tuesday", "channel": "auction"},
    "pays_wed": {"id": "AMS_1774", "name": "Public Auction Yards (Wednesday)", "day": "Wednesday", "channel": "auction"},
    "pays": {"id": "AMS_1776", "name": "Public Auction Yards", "day": "Friday", "channel": "auction"},
    "bls":  {"id": "AMS_1777", "name": "Billings Livestock Commission", "day": "Thursday", "channel": "auction"},
    "bls_mon": {"id": "AMS_1775", "name": "Billings Livestock Commission (Monday)", "day": "Monday", "channel": "auction"},
    # Seasonal bred-female specials (e.g. the Annual Northland sale). AMS_1778 sums
    # this report too; leaving it out understated Dec 13-19 2026 by 3,590 head.
    "pays_repl": {"id": "AMS_2257", "name": "Public Auction Yards Replacement Cattle Special", "day": "Seasonal", "channel": "auction"},
    "mt_weekly": {"id": "AMS_1778", "name": "Montana Weekly Summary", "day": "Monday", "channel": "auction"},
}

# Video / satellite auctions — seasonal (summer), USDA AMS same report format.
# NLVA is Montana's home video sale; Superior and WVM carry Montana consignments.
#
# IMPORTANT: USDA video reports do NOT break consignments out by state of
# origin — every Montana lot is grouped into a multi-state "North Central
# (CO, IA, MT, ND, NE, SD, WY)" region. Superior in particular publishes five
# regions in one report (North Central, South Central, Southeast, NE/Upper
# Midwest, West). Parsing the whole report would blend southern/eastern markets
# into the Montana number (observed ~$50/cwt understatement on calves), so for
# video we restrict the price tables to the North Central (MT) region block.
#
# owner_group flags the two commonly-owned Billings outfits (NLVA + BLC share
# ownership with the Billings auction yards) so the page does not lean on them.
VIDEO_REPORTS = {
    "nlva":      {"id": "AMS_2772", "name": "Northern Livestock Video Auction", "day": "Seasonal", "channel": "video",
                  "base": "Billings, MT", "owner_group": "billings"},
    "blc_video": {"id": "AMS_3631", "name": "Billings Livestock Commission Video", "day": "Seasonal", "channel": "video",
                  "base": "Billings, MT", "owner_group": "billings"},
    "wvm":       {"id": "AMS_3242", "name": "Western Video Market", "day": "Seasonal", "channel": "video",
                  "base": "Cottonwood, CA", "owner_group": "independent"},
    "superior":  {"id": "AMS_2713", "name": "Superior Livestock Auction", "day": "Ongoing", "channel": "video",
                  "base": "Fort Worth, TX", "owner_group": "independent"},
}

ALL_REPORTS = {**REPORTS, **VIDEO_REPORTS}

PDFTOTEXT = os.environ.get("PDFTOTEXT", "pdftotext")

# Below this many head, a 50-lb feeder band is too thin to publish on its own
# (flagged "thin"); consumers fall back to the combined 550_649 view.
THIN_BAND_HEAD_FLOOR = 50


# ---------------------------------------------------------------------------
# PDF download and text extraction
# ---------------------------------------------------------------------------

def download_pdf(report_id: str) -> bytes:
    """Fetch an AMS report PDF with a hard wall-clock budget.

    urllib's ``timeout`` parameter only governs the socket connect; it does
    NOT enforce a read deadline. AMS occasionally accepts the connection
    on `search.ams.usda.gov` and then drips bytes slowly, which can hang
    for hours. We wrap the whole call (connect + redirect follow + read)
    in a wall-clock deadline and retry on transient errors.
    """
    url = f"{AMS_BASE}/{report_id}.pdf"
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        deadline = time.monotonic() + REQUEST_TIMEOUT
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                chunks: list[bytes] = []
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"AMS read exceeded {REQUEST_TIMEOUT}s budget"
                        )
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    chunks.append(chunk)
                return b"".join(chunks)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            last_exc = exc
            backoff = 2 ** (attempt - 1) * 5  # 5, 10, 20 seconds
            print(
                f"[auction] {report_id} attempt {attempt}/3 failed: {exc}; "
                f"retrying in {backoff}s",
                file=sys.stderr,
            )
            if attempt < 3:
                time.sleep(backoff)
    raise last_exc if last_exc else RuntimeError("download_pdf: unknown failure")


def pdf_to_text(pdf_bytes: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(pdf_bytes)
        tmp_path = f.name
    try:
        result = subprocess.run(
            [PDFTOTEXT, "-layout", tmp_path, "-"],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            print(f"[auction] pdftotext error: {result.stderr}", file=sys.stderr)
            return ""
        return result.stdout
    finally:
        os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# Report parser
# ---------------------------------------------------------------------------

def _to_iso_named(s: str) -> str | None:
    """'June 18, 2026' or 'Jun 18, 2026' -> '2026-06-18'."""
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return dt.datetime.strptime(s.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _to_iso_slash(s: str) -> str | None:
    """'6/17/2026' -> '2026-06-17'."""
    try:
        return dt.datetime.strptime(s.strip(), "%m/%d/%Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


# A region divider in a video report is a bare state-list line, e.g.
# "(CO, IA, MT, ND, NE, SD, WY)", preceded by the region name on its own line.
_STATE_LIST_RE = re.compile(r"^\s*\(([A-Z]{2}(?:,\s*[A-Z]{2})+)\)\s*$")
MT_STATE = "MT"


def _select_mt_region(text: str) -> tuple[str | None, str]:
    """For multi-region video reports, return (label, text) for the region
    block that contains Montana. If the report has no region dividers (barn
    reports, or single-region video), return (None, text) unchanged.

    Receipts/narrative/terms are parsed from the full text by the caller;
    only the price tables are restricted to the MT region so southern/eastern
    consignments don't blend into the Montana number.
    """
    lines = text.splitlines()
    blocks: list[tuple[str, list[str], list[str]]] = []  # (name, states, body)
    cur = None
    prev_nonempty = ""
    for ln in lines:
        m = _STATE_LIST_RE.match(ln)
        if m:
            if cur is not None:
                blocks.append(cur)
            states = [s.strip() for s in m.group(1).split(",")]
            label = f"{prev_nonempty.strip()} ({', '.join(states)})".strip()
            cur = (label, states, [])
        elif cur is not None:
            cur[2].append(ln)
        if ln.strip():
            prev_nonempty = ln
    if cur is not None:
        blocks.append(cur)

    if not blocks:
        return None, text  # no region dividers → barn report; use full text
    for label, states, body in blocks:
        if MT_STATE in states:
            return label, "\n".join(body)
    # Region dividers present but none list MT (e.g. an off-season southern-only
    # Superior sale) → no Montana-relevant data this sale.
    return None, ""


def _parse_video_terms(text: str) -> dict:
    """Extract the sale terms producers compare across video houses:
    pencil shrink, price slide above/below 600 lb, FOB basis, delivery window."""
    flat = re.sub(r"\s+", " ", text)
    terms: dict = {}
    m = re.search(r"(\d+(?:-\d+)?)\s*%\s*pencil shrink", flat, re.I)
    if m:
        terms["pencil_shrink_pct"] = m.group(1)
    m = re.search(r"(\d+(?:-\d+)?)\s*cent slide\s*>\s*600", flat, re.I)
    if m:
        terms["slide_over_600_cents"] = m.group(1)
    m = re.search(r"(\d+(?:-\d+)?)\s*cent slide\s*<\s*600", flat, re.I)
    if m:
        terms["slide_under_600_cents"] = m.group(1)
    terms["fob_net_weights"] = bool(re.search(r"FOB based on net weights", flat, re.I))
    m = re.search(r"[Cc]urrent delivery is ([^.]+)\.", flat) \
        or re.search(r"[Cc]urrent delivery cattle deliver ([^.]+)\.", flat)
    if m:
        terms["current_delivery"] = m.group(1).strip()[:160]
    m = re.search(r"Deliveries are ([^.]+)\.", flat)
    if m:
        terms["delivery_window"] = m.group(1).strip()[:160]
    return terms


def parse_report(text: str, key: str) -> dict | None:
    if not text.strip():
        return None

    report: dict = {"source_key": key}
    info = ALL_REPORTS[key]
    report["auction"] = info["name"]
    report["report_id"] = info["id"]
    report["sale_day"] = info["day"]
    report["channel"] = info.get("channel", "auction")
    if info.get("base"):
        report["base"] = info["base"]
    if info.get("owner_group"):
        report["owner_group"] = info["owner_group"]

    # Report period (barn weekly + video sale window) — parsed first so it can
    # serve as a sale-date fallback for video reports.
    period_match = re.search(
        r"Livestock Weighted Average Report for (\d+/\d+/\d+)\s*-\s*(\d+/\d+/\d+)",
        text,
    )
    if period_match:
        report["period_start"] = period_match.group(1)
        report["period_end"] = period_match.group(2)

    # Sale date. Barn reports prefix a weekday ("Mon June 18, 2026"); video
    # reports print a bare "June 18, 2026" header plus the window above. Try
    # weekday-prefixed → sale-window end → any bare "Month DD, YYYY".
    sale_date = None
    m = re.search(
        r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\.?,?\s+(\w+\s+\d+,\s+\d{4})", text
    )
    if m:
        sale_date = _to_iso_named(m.group(1))
    if sale_date is None and period_match:
        sale_date = _to_iso_slash(period_match.group(2))
    if sale_date is None:
        m = re.search(
            r"\b((?:January|February|March|April|May|June|July|August|"
            r"September|October|November|December)\s+\d{1,2},\s+\d{4})\b",
            text,
        )
        if m:
            sale_date = _to_iso_named(m.group(1))
    if sale_date is None:
        return None
    report["sale_date"] = sale_date

    # Total receipts. Barn reports list a single head count; video reports list
    # two columns — Offered then Reported (sold) — followed by a %PO. Capture
    # the sold count as total_receipts (the meaningful sale size), and record
    # offered separately when present.
    vid_receipts = re.search(
        r"Total Receipts:\s+([\d,]+)\s+([\d,]+)\s+[\d.]+\s*%", text
    )
    if vid_receipts:
        report["receipts_offered"] = int(vid_receipts.group(1).replace(",", ""))
        report["total_receipts"] = int(vid_receipts.group(2).replace(",", ""))
    else:
        receipts_match = re.search(r"Total Receipts:\s+([\d,]+)", text)
        if receipts_match:
            report["total_receipts"] = int(receipts_match.group(1).replace(",", ""))

    # Breakdown. Barn: "Feeder Cattle: 1,234(56.7%)". Video: an Offered and a
    # Reported count precede the pct, e.g. "Feeder Cattle: 75,424 64,503 (99.4%)"
    # — take the reported (sold) head when both are present.
    breakdown = {}
    for cat, bkey in [
        ("Feeder", "feeder"),
        ("Slaughter", "slaughter"),
        ("Replacement", "replacement"),
    ]:
        m = re.search(
            rf"{cat} Cattle:\s+([\d,]+)(?:\s+([\d,]+))?\s*\((\d+\.?\d*)%\)", text
        )
        if m:
            head = int((m.group(2) or m.group(1)).replace(",", ""))
            breakdown[bkey] = {"head": head, "pct": float(m.group(3))}
    report["breakdown"] = breakdown

    # Market narrative. Barn reports open with "Compared to/Special Note/The
    # last"; video reports (esp. NLVA/WVM) run a free-form paragraph right after
    # the receipts/breakdown block. Try the keyed opener, then fall back to the
    # prose that sits between the breakdown lines and the first price table.
    narr_match = re.search(
        r"((?:Compared to|Special Note:|The last).*?)(?=\n\s*FEEDER CATTLE|\n\s*SLAUGHTER|\n\s*STOCK SUMMARY)",
        text,
        re.DOTALL,
    )
    if narr_match:
        report["narrative"] = re.sub(r"\s+", " ", narr_match.group(1).strip())[:3000]
    else:
        anchor = 0
        for mm in re.finditer(r"(?:Feeder|Slaughter|Replacement) Cattle:[^\n]*", text):
            anchor = mm.end()
        tail = text[anchor:]
        stop = re.search(
            r"\n\s*(?:FEEDER CATTLE|SLAUGHTER|STOCK SUMMARY|STEERS|HEIFERS|"
            r"COWS|BULLS|Source:|Email us)",
            tail,
        )
        chunk = re.sub(r"\s+", " ", (tail[:stop.start()] if stop else tail[:2000]).strip())
        if len(chunk) > 40 and "." in chunk:
            report["narrative"] = chunk[:3000]

    # Price tables. For video reports, restrict to the North Central (MT)
    # region so southern/eastern consignments don't blend into the Montana
    # number. Barn reports have no region dividers and parse unchanged.
    if report["channel"] == "video":
        mt_label, region_text = _select_mt_region(text)
        report["mt_region_label"] = mt_label
        report["has_mt_region"] = mt_label is not None
        report["mt_region_note"] = (
            "USDA groups Montana cattle into this multi-state region; "
            "figures are regional, not Montana-only."
        )
        report["terms"] = _parse_video_terms(text)
        table_text = region_text
    else:
        table_text = text

    entries = _parse_price_tables(table_text)
    report["entries"] = entries

    # Build summary by weight class for quick access
    report["summary"] = _build_summary(entries)

    report["parsed_at"] = dt.datetime.utcnow().isoformat() + "Z"
    return report


# USDA AMS reports group class tables under these top-level headers. Which one a
# BULLS table sits under is the ONLY reliable way to tell a slaughter bull from a
# feeding/breeding bull: the grade label is not sufficient, because feeder bull
# tables print as "Medium and Large 1", "Large 1", "Large 1-2" and "Medium 1" in
# different weeks and at different barns.
_TOP_SECTIONS = re.compile(
    r"^[ \t]*(FEEDER CATTLE|SLAUGHTER CATTLE|REPLACEMENT CATTLE)[ \t]*$",
    re.MULTILINE,
)


def _section_at(marks: list[tuple[int, str]], pos: int):
    """The top-level section header in effect at `pos`, or None."""
    name = None
    for at, nm in marks:
        if at < pos:
            name = nm
        else:
            break
    return name


def _parse_price_tables(text: str) -> list[dict]:
    entries: list[dict] = []
    section_marks = [(m.start(), m.group(1)) for m in _TOP_SECTIONS.finditer(text)]

    # Find category sections
    # Pattern: "ANIMAL_TYPE - Grade (Per Cwt / Actual Wt)"
    sections = re.finditer(
        r"(STEERS|HEIFERS|COWS|BULLS|STOCK COWS|BRED COWS|BRED HEIFERS|COW-CALF PAIRS)"
        r"\s*[-–]\s*"
        r"(.*?)"
        r"\s*\(Per (Cwt|Head|Unit).*?\)",
        text,
    )

    for section_match in sections:
        animal_type = section_match.group(1).strip()
        grade = section_match.group(2).strip()
        pricing = section_match.group(3).strip()
        start = section_match.end()
        usda_section = _section_at(section_marks, section_match.start())

        # Find the end of this section (next category header or end of text).
        # NOTE: we deliberately do NOT bound on "Source:" — video reports print
        # a "Source:" footer on every page, which would truncate a multi-page
        # price table at the first page break. Rows are matched individually, so
        # repeated page headers/footers between rows are simply skipped.
        next_section = re.search(
            r"\n\s*(?:STEERS|HEIFERS|COWS|BULLS|STOCK|BRED|COW-CALF|REPLACEMENT|SLAUGHTER)",
            text[start:],
        )
        end = start + next_section.start() if next_section else len(text)
        table_text = text[start:end]

        # Parse data rows. Barn rows start with Head; video rows may carry an
        # optional leading Delivery token ("Current", "Jun", "May-Jun") and use
        # spaced hyphens in ranges plus multi-word notes ("Value Added"). The
        # optional/whitespace-tolerant pattern handles both without changing
        # barn behavior.
        row_pattern = re.compile(
            r"^[ \t]*"
            r"(?:(Current|[A-Z][a-z]{2}(?:-[A-Z][a-z]{2})?)\s+)?"  # opt Delivery
            # opt Age + Stage (AMS_2257 replacement rows: "2-4 T1", ">8 T2-3").
            # Gated on the T<digit> stage token so a barn row cannot match it.
            r"(?:(\d+-\d+|[<>]\d+)\s+(T\d(?:-\d)?)\s+)?"
            r"(\d{1,4})\s+"                                          # Head
            r"([\d,]+(?:\s*-\s*[\d,]+)?)\s+"                         # Wt Range
            r"([\d,]+)\s+"                                           # Avg Wt
            r"([\d,.]+(?:\s*-\s*[\d,.]+)?)\s+"                       # Price Range
            r"([\d,.]+)"                                             # Avg Price
            r"(?:\s+([A-Za-z][A-Za-z ]*?))?[ \t]*$",                # opt note
            re.MULTILINE,
        )

        for m in row_pattern.finditer(table_text):
            wt_parts = m.group(5).replace(",", "").replace(" ", "").split("-")
            price_parts = m.group(7).replace(",", "").replace(" ", "").split("-")

            entry = {
                "type": animal_type,
                "grade": grade,
                "section": usda_section,
                "pricing": pricing.lower(),
                "head": int(m.group(4)),
                "wt_low": int(wt_parts[0]),
                "wt_high": int(wt_parts[-1]),
                "avg_wt": int(m.group(6).replace(",", "")),
                "price_low": float(price_parts[0]),
                "price_high": float(price_parts[-1]),
                "avg_price": float(m.group(8).replace(",", "")),
            }
            if m.group(1):
                entry["delivery"] = m.group(1).strip()
            if m.group(2):
                entry["age"] = m.group(2)
                entry["stage"] = m.group(3)
            if m.group(9):
                entry["note"] = m.group(9).strip()
            entries.append(entry)

    return entries


_COW_CLASS_RE = re.compile(r"\b(Breaker|Boner|Lean)\b\s*(\d{2})\s*-\s*(\d{2})", re.I)

# Combined weight-band views that mirror the weight classes published on the
# Montana Cattle Auction Trends page. A single 50-lb band can be too thin on a
# quiet sale, so consumers can fall back to these blended bands.
_COMBINED_BANDS = {
    "550_649": ("550_599", "600_649"),
    "650_749": ("650_699", "700_749"),
    "750_849": ("750_799", "800_899"),
}


def _cow_class(grade: str) -> str | None:
    """'Breaker 75-80%' -> 'breaker_75_80'; 'Boner 80-85%' -> 'boner_80_85'."""
    m = _COW_CLASS_RE.search(grade or "")
    if not m:
        return None
    return f"{m.group(1).lower()}_{m.group(2)}_{m.group(3)}"


def _agg(rows: list[dict]) -> dict:
    """Head-weighted average + observed low/high across a set of price rows.
    Works for both $/cwt (feeders, cows, bulls) and $/head (bred) rows — they
    share the same numeric fields."""
    total_head = sum(r["head"] for r in rows)
    wtd_price = (
        sum(r["avg_price"] * r["head"] for r in rows) / total_head
        if total_head else 0
    )
    return {
        "head": total_head,
        "wtd_avg_price": round(wtd_price, 2),
        "price_low": min(r["price_low"] for r in rows),
        "price_high": max(r["price_high"] for r in rows),
        # A band thinner than this is too sparse to trust on its own; consumers
        # should fall back to a combined view.
        "thin": total_head < THIN_BAND_HEAD_FLOOR,
    }


def _build_summary(entries: list[dict]) -> dict:
    """Structured, quick-reference aggregates for every class the auction-trends
    page tables track: feeder steers/heifers by weight band (Tables 3-4), cull
    cows by lean class (Table 5), slaughter bulls (Table 6), and top bred
    cow/heifer prices (Table 7)."""
    summary: dict = {"steers": {}, "heifers": {}}
    raw_feeder: dict = {"steers": {}, "heifers": {}}
    cows_by_class: dict = {}
    bulls_by_kind: dict = {"slaughter": [], "feeder": []}
    bred_rows: dict = {"cow": [], "heifer": []}

    for e in entries:
        pricing = e.get("pricing")
        typ = e.get("type", "")
        grade = e.get("grade", "")

        if pricing == "cwt" and typ in ("STEERS", "HEIFERS") \
                and "Medium and Large 1" in grade:
            gender = "steers" if typ == "STEERS" else "heifers"
            bucket = _weight_bucket(e["avg_wt"])
            if bucket:
                raw_feeder[gender].setdefault(bucket, []).append(e)
        elif pricing == "cwt" and typ == "COWS":
            cls = _cow_class(grade)
            if cls:
                cows_by_class.setdefault(cls, []).append(e)
        elif pricing == "cwt" and typ == "BULLS":
            # A bull is a SLAUGHTER bull only if its table sits under the report's
            # "SLAUGHTER CATTLE" header. The grade label cannot carry this: feeder
            # bull tables have printed as "Medium and Large 1", "Medium and Large
            # 1-2", "Large 1", "Large 1-2" and "Medium 1" in different weeks and at
            # different barns, and every grade-based test has leaked high-priced
            # feeding bulls into Table 6's slaughter range. Where the section
            # header is absent (an older cached report), fall back to the old
            # grade heuristic rather than silently emptying the table.
            sec = e.get("section")
            if sec:
                kind = "slaughter" if sec == "SLAUGHTER CATTLE" else "feeder"
            else:
                kind = "feeder" if "Medium and Large" in grade else "slaughter"
            bulls_by_kind[kind].append(e)
        elif pricing in ("head", "unit") and typ in ("BRED COWS", "BRED HEIFERS"):
            bred_rows["cow" if typ == "BRED COWS" else "heifer"].append(e)

    # Feeders: each 50-lb band, plus the combined bands the page publishes.
    for gender in ("steers", "heifers"):
        for bucket, rows in raw_feeder[gender].items():
            summary[gender][bucket] = _agg(rows)
        for name, parts in _COMBINED_BANDS.items():
            combined: list[dict] = []
            for p in parts:
                combined += raw_feeder[gender].get(p, [])
            if combined:
                key = "550_649_combined" if name == "550_649" else name
                summary[gender][key] = _agg(combined)

    # Cull (slaughter) cows by lean class + an all-class range (Table 5).
    if cows_by_class:
        cc = {cls: _agg(rows) for cls, rows in cows_by_class.items()}
        cc["all"] = _agg([r for rows in cows_by_class.values() for r in rows])
        summary["cull_cows"] = cc

    # Bulls — slaughter (yield-grade) kept separate from feeding/breeding bulls
    # so Table 6's slaughter range isn't inflated by high-priced feeder bulls.
    bulls = {k: _agg(rows) for k, rows in bulls_by_kind.items() if rows}
    if bulls:
        summary["bulls"] = bulls

    # Bred females — the single top $/head (Table 7) plus a weighted average.
    bred: dict = {}
    for k, rows in bred_rows.items():
        if not rows:
            continue
        top = max(rows, key=lambda r: r.get("price_high", r["avg_price"]))
        bred[k] = {
            "top_per_head": top.get("price_high", top["avg_price"]),
            "wtd_avg_per_head": _agg(rows)["wtd_avg_price"],
            "head": sum(r["head"] for r in rows),
        }
    if bred:
        summary["bred"] = bred

    return summary


def _weight_bucket(wt: int) -> str | None:
    if wt < 400:
        return "under_400"
    elif wt < 500:
        return "400_499"
    elif wt < 550:
        return "500_549"
    elif wt < 600:
        return "550_599"
    elif wt < 650:
        return "600_649"
    elif wt < 700:
        return "650_699"
    elif wt < 750:
        return "700_749"
    elif wt < 800:
        return "750_799"
    elif wt < 900:
        return "800_899"
    else:
        return "900_plus"


# ---------------------------------------------------------------------------
# History management
# ---------------------------------------------------------------------------

def update_history(history_path: Path, report: dict) -> bool:
    """Append a sale to the history file if it's new. Returns True if added."""
    history: list = []
    if history_path.exists():
        try:
            history = json.loads(history_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, ValueError):
            history = []

    # Check for duplicate (same auction + sale_date)
    key = (report.get("source_key"), report.get("sale_date"))
    for existing in history:
        if (existing.get("source_key"), existing.get("sale_date")) == key:
            return False

    # Strip the full entries list from history records to keep size manageable
    slim = {k: v for k, v in report.items() if k != "entries"}
    slim["entry_count"] = len(report.get("entries", []))
    history.append(slim)

    history.sort(key=lambda r: (r.get("sale_date", ""), r.get("source_key", "")))
    history_path.write_text(
        json.dumps(history, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("."),
        help="Output directory (default: current dir = repo root).",
    )
    parser.add_argument(
        "--reports",
        nargs="*",
        default=list(ALL_REPORTS.keys()),
        choices=list(ALL_REPORTS.keys()),
        help="Which reports to fetch (default: all auction + video).",
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    auction_dir = args.out / "auction"
    auction_dir.mkdir(parents=True, exist_ok=True)

    changed = 0
    for key in args.reports:
        info = ALL_REPORTS[key]
        if args.verbose:
            print(f"[auction] Fetching {info['id']} ({info['name']})...")

        try:
            pdf_bytes = download_pdf(info["id"])
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            print(
                f"[auction] Failed to download {info['id']}: {exc}",
                file=sys.stderr,
            )
            continue

        text = pdf_to_text(pdf_bytes)
        if not text:
            print(f"[auction] pdftotext returned empty for {info['id']}", file=sys.stderr)
            continue

        report = parse_report(text, key)
        if not report:
            print(f"[auction] Failed to parse {info['id']}", file=sys.stderr)
            continue

        # Write latest report
        latest_path = auction_dir / f"{key}_latest.json"
        new_text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"

        # Check if sale date changed
        if latest_path.exists():
            try:
                existing = json.loads(latest_path.read_text(encoding="utf-8"))
                if existing.get("sale_date") == report.get("sale_date"):
                    if args.verbose:
                        print(
                            f"[auction] {key}: unchanged (sale date {report['sale_date']})"
                        )
                    continue
            except (json.JSONDecodeError, ValueError):
                pass

        latest_path.write_text(new_text, encoding="utf-8")
        changed += 1

        # Update history
        history_path = auction_dir / "history.json"
        added = update_history(history_path, report)

        if args.verbose:
            bd = report.get("breakdown", {})
            summary = report.get("summary", {})
            steer_500 = summary.get("steers", {}).get("500_549", {})
            steer_price = steer_500.get("wtd_avg_price", "n/a")
            print(
                f"[auction] {key}: {report['sale_date']} | "
                f"{report.get('total_receipts', '?')} head | "
                f"{len(report.get('entries', []))} entries | "
                f"500-549 steers ${steer_price}/cwt | "
                f"{'added to history' if added else 'already in history'}"
            )

    # Build this week's statewide composite from the per-barn USDA reports
    # (current by Friday) and check it against AMS_1778 once that posts.
    try:
        build_mt_composite(auction_dir, verbose=args.verbose)
    except Exception as exc:  # noqa: BLE001 — never fail the job over the composite
        print(f"[auction] composite skipped: {exc}", file=sys.stderr)

    # Consolidate the freshest video sale across NLVA / Superior / WVM into a
    # single video_latest.json the app reads. Reads from disk (not just this
    # run's results) so an unchanged-but-present sale still surfaces. The app
    # decides seasonality from sale_date freshness.
    consolidate_video_latest(auction_dir, verbose=args.verbose)

    # Refresh the forecast accuracy scorecard (MPE/MAD/MSE + calibration
    # regression) now that this run has freshened the realized actuals in
    # history.json. Lives here because the auction workflow commits auction/.
    # Best-effort: never fail the auction job over the scorecard.
    try:
        import forecast_accuracy as fa
        acc = fa.build(args.out, fetch=True)
        (auction_dir / "forecast_accuracy.json").write_text(
            json.dumps(acc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.verbose:
            o = acc.get("overall", {})
            print(f"[auction] accuracy: {o.get('n', 0)} pairs | MPE {o.get('mpe_pct', '-')}% "
                  f"RMSE {o.get('rmse_cwt', '-')} (sufficient={o.get('sufficient', False)})")
    except Exception as exc:  # noqa: BLE001
        print(f"[auction] accuracy refresh skipped: {exc}", file=sys.stderr)

    print(f"[auction] {changed} of {len(args.reports)} reports updated")
    return 0


# ---------------------------------------------------------------------------
# Statewide composite (same-week stand-in for AMS_1778)
# ---------------------------------------------------------------------------

# Barn reports that AMS_1778 sums. Verified 2026-09-10: for Aug 30-Sep 5,
# AMS_1778 feeder/slaughter/replacement head = PAYS Wed + Miles City + BLS
# exactly (1,842 / 617 / 142); for Aug 23-29 = BLS + Miles City (921 / 689 /
# 173); single-barn weeks reproduce that barn's summary line for line. In
# multi-barn weeks USDA merges like lots across barns, so 50-lb feeder band
# figures can differ slightly from the composite; the check file records it.
# pays_repl (AMS_2257) added 2026-12-29: AMS_1778 includes the seasonal PAYS
# replacement specials, and without it the composite ran short by the whole sale.
COMPOSITE_KEYS = ("miles_city", "pays_wed", "pays", "bls", "bls_mon", "pays_repl")


def _week_bounds(iso: str) -> tuple[dt.date, dt.date]:
    """Sunday-Saturday week containing an ISO date (AMS_1778's week)."""
    d = dt.date.fromisoformat(iso)
    start = d - dt.timedelta(days=(d.weekday() + 1) % 7)
    return start, start + dt.timedelta(days=6)


def _mdy(d: dt.date) -> str:
    return f"{d.month}/{d.day}/{d.year}"


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _compare_summaries(comp: dict, usda: dict) -> dict:
    """Category head and every summary band: composite vs AMS_1778."""
    out: dict = {"breakdown": {}, "bands": [], "max_abs_price_diff": 0.0,
                 "head_mismatches": 0}
    for cat in ("feeder", "slaughter", "replacement"):
        a = (comp.get("breakdown") or {}).get(cat, {}).get("head", 0)
        b = (usda.get("breakdown") or {}).get(cat, {}).get("head", 0)
        out["breakdown"][cat] = {"composite": a, "usda": b, "diff": a - b}
        if a != b:
            out["head_mismatches"] += 1
    cs, us = comp.get("summary") or {}, usda.get("summary") or {}
    for grp in ("steers", "heifers", "cull_cows", "bulls"):
        for band in sorted(set(cs.get(grp, {})) | set(us.get(grp, {}))):
            a, b = cs.get(grp, {}).get(band), us.get(grp, {}).get(band)
            if not (isinstance(a, dict) or isinstance(b, dict)):
                continue
            row = {"group": grp, "band": band,
                   "composite_head": (a or {}).get("head"), "usda_head": (b or {}).get("head"),
                   "composite_price": (a or {}).get("wtd_avg_price"),
                   "usda_price": (b or {}).get("wtd_avg_price")}
            if a and b and "wtd_avg_price" in a and "wtd_avg_price" in b:
                row["price_diff"] = round(a["wtd_avg_price"] - b["wtd_avg_price"], 2)
                out["max_abs_price_diff"] = max(out["max_abs_price_diff"], abs(row["price_diff"]))
            out["bands"].append(row)
    out["status"] = ("match" if out["head_mismatches"] == 0 and out["max_abs_price_diff"] < 0.01
                     else "category heads match; band prices differ" if out["head_mismatches"] == 0
                     else "differs")
    return out


def build_mt_composite(auction_dir: Path, verbose: bool = False) -> None:
    """Write auction/mt_composite_latest.json for the newest Sun-Sat week that
    has per-barn reports, upsert it into history.json (one record per week,
    source_key "mt_composite", sale_date = the week's Saturday), and, when
    AMS_1778 for that week exists, record the check in the history record and
    auction/mt_composite_check.json."""
    comps = []
    for key in COMPOSITE_KEYS:
        rep = _load_json(auction_dir / f"{key}_latest.json")
        # A report with a category breakdown but no parsed price rows still
        # contributes head; dropping it understates the week silently.
        if rep and rep.get("sale_date") and (rep.get("entries") or rep.get("breakdown")):
            comps.append(rep)
    if not comps:
        return
    wk_start, wk_end = _week_bounds(max(r["sale_date"] for r in comps))
    week = [r for r in comps if wk_start <= dt.date.fromisoformat(r["sale_date"]) <= wk_end]
    week.sort(key=lambda r: r["sale_date"])

    entries = [e for r in week for e in r.get("entries", [])]
    breakdown: dict = {}
    for cat in ("feeder", "slaughter", "replacement"):
        head = sum((r.get("breakdown") or {}).get(cat, {}).get("head", 0) for r in week)
        if head:
            breakdown[cat] = {"head": head}
    cattle = sum(v["head"] for v in breakdown.values())
    for v in breakdown.values():
        v["pct"] = round(100.0 * v["head"] / cattle, 1) if cattle else 0.0

    composite = {
        "source_key": "mt_composite",
        "auction": "Montana statewide composite (USDA per-barn reports)",
        "report_id": "+".join(r["report_id"] for r in week),
        "sale_day": "Saturday",
        "channel": "auction",
        "period_start": _mdy(wk_start),
        "period_end": _mdy(wk_end),
        "sale_date": wk_end.isoformat(),
        "total_receipts": cattle,
        "breakdown": breakdown,
        "components": [{"key": r["source_key"], "report_id": r["report_id"],
                        "auction": r.get("auction"), "sale_date": r["sale_date"],
                        "total_receipts": r.get("total_receipts")} for r in week],
        "note": ("Built from the USDA per-barn reports for this week, which AMS_1778 "
                 "sums. Preliminary until AMS_1778 posts the Monday after the week; "
                 "see usda_check."),
        "summary": _build_summary(entries),
        "entry_count": len(entries),
    }

    history_path = auction_dir / "history.json"
    history = _load_json(history_path) or []
    usda = next((r for r in history if r.get("source_key") == "mt_weekly"
                 and r.get("period_start") == composite["period_start"]), None)
    if usda:
        check = _compare_summaries(composite, usda)
        check.update({"period_start": composite["period_start"],
                      "period_end": composite["period_end"],
                      "usda_report_date": usda.get("sale_date"),
                      "components": [c["key"] for c in composite["components"]]})
        composite["usda_check"] = {k: check[k] for k in
                                   ("status", "head_mismatches", "max_abs_price_diff", "usda_report_date")}

    # Keep a stable parsed_at unless the content changed, so an unchanged
    # composite doesn't churn a daily commit.
    latest_path = auction_dir / "mt_composite_latest.json"
    prev = _load_json(latest_path)
    body = {k: v for k, v in composite.items()}
    if prev and {k: v for k, v in prev.items() if k not in ("parsed_at", "entries")} == body:
        composite["parsed_at"] = prev.get("parsed_at")
    else:
        composite["parsed_at"] = dt.datetime.utcnow().isoformat() + "Z"
    latest_path.write_text(json.dumps({**composite, "entries": entries}, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    if usda:
        (auction_dir / "mt_composite_check.json").write_text(
            json.dumps(check, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Upsert one composite record per week (the week fills in Tue -> Fri).
    history = [r for r in history if not (r.get("source_key") == "mt_composite"
                                         and r.get("period_start") == composite["period_start"])]
    history.append(composite)
    history.sort(key=lambda r: (r.get("sale_date", ""), r.get("source_key", "")))
    history_path.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if verbose:
        bd = {k: v["head"] for k, v in breakdown.items()}
        print(f"[auction] composite {composite['period_start']}-{composite['period_end']}: "
              f"{[c['key'] for c in composite['components']]} | {cattle} cattle {bd}"
              + (f" | USDA check: {composite['usda_check']['status']}" if usda else " | AMS_1778 not yet posted"))


def consolidate_video_latest(auction_dir: Path, verbose: bool = False) -> None:
    candidates: list[dict] = []
    for key in VIDEO_REPORTS:
        path = auction_dir / f"{key}_latest.json"
        if not path.exists():
            continue
        try:
            candidates.append(json.loads(path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, ValueError):
            continue

    if not candidates:
        if verbose:
            print("[auction] video: no per-sale files yet — video_latest.json not written")
        return

    # Freshest by sale_date (ISO sorts lexically); ties broken by receipts.
    freshest = max(
        candidates,
        key=lambda r: (r.get("sale_date", ""), r.get("total_receipts", 0)),
    )
    freshest = dict(freshest)
    freshest["channel"] = "video"
    # Roster of the sales we track, so the app can name the series even off-season.
    freshest["series_roster"] = [
        {"key": k, "name": v["name"], "report_id": v["id"]}
        for k, v in VIDEO_REPORTS.items()
    ]

    # Seasonality + cross-house sale-terms comparison for the website page.
    today = dt.date.today()
    latest_iso = freshest.get("sale_date", "")
    days_since = None
    try:
        days_since = (today - dt.date.fromisoformat(latest_iso)).days
    except ValueError:
        pass
    in_window = 4 <= today.month <= 10  # video season ~Apr-Oct
    freshest["season"] = {
        "in_season_window": in_window,
        "latest_sale_date": latest_iso or None,
        "days_since_latest": days_since,
        "stale": days_since is not None and days_since > 45,
        "banner": (
            "Video auction season is active — figures update as sales report."
            if in_window else
            "Off-season — video auctions are seasonal (≈April–October). "
            "Figures are from the most recent sales."
        ),
    }
    freshest["mt_region_disclaimer"] = (
        "USDA AMS video reports group Montana cattle into a multi-state North "
        "Central region (CO, IA, MT, ND, NE, SD, WY). Figures are regional, "
        "not Montana-only."
    )
    freshest["terms_comparison"] = [
        {
            "key": c.get("source_key"),
            "auction": c.get("auction"),
            "base": c.get("base"),
            "owner_group": c.get("owner_group"),
            "report_id": c.get("report_id"),
            "sale_date": c.get("sale_date"),
            "has_mt_region": c.get("has_mt_region"),
            **(c.get("terms") or {}),
        }
        for c in sorted(candidates, key=lambda r: r.get("source_key", ""))
    ]

    # Per-house calf-band summary so the app can show more than one house
    # (e.g. Superior + NLVA) with the tight 550-599 / 600-649 bands. Only houses
    # that actually have North Central steer calf data this season are included
    # (drops dormant/off-region houses like BLC or a heifers-only WVM sale).
    _BANDS = ("550_599", "600_649", "550_649_combined")

    def _bands(summary, sex):
        out = {}
        for b in _BANDS:
            s = (summary or {}).get(sex, {}).get(b)
            if s and s.get("head"):
                out[b] = {"head": s["head"], "wtd_avg_price": s.get("wtd_avg_price"),
                          "price_low": s.get("price_low"), "price_high": s.get("price_high"),
                          "thin": s.get("thin", False)}
        return out

    houses = []
    for c in sorted(candidates, key=lambda r: r.get("sale_date", ""), reverse=True):
        steers = _bands(c.get("summary"), "steers")
        heifers = _bands(c.get("summary"), "heifers")
        if not steers:  # no calf-weight steer data in the MT region this sale
            continue
        houses.append({
            "key": c.get("source_key"),
            "name": c.get("auction"),
            "owner_group": c.get("owner_group"),
            "sale_date": c.get("sale_date"),
            "total_receipts": c.get("total_receipts"),
            "has_mt_region": c.get("has_mt_region"),
            "mt_region_label": c.get("mt_region_label"),
            "steers": steers,
            "heifers": heifers,
        })
    freshest["houses"] = houses

    out_path = auction_dir / "video_latest.json"
    new_text = json.dumps(freshest, ensure_ascii=False, indent=2) + "\n"
    if out_path.exists() and out_path.read_text(encoding="utf-8") == new_text:
        if verbose:
            print(f"[auction] video_latest.json unchanged ({freshest.get('sale_date')})")
        return
    out_path.write_text(new_text, encoding="utf-8")
    if verbose:
        print(
            f"[auction] video_latest.json → {freshest.get('auction')} "
            f"{freshest.get('sale_date')} ({freshest.get('total_receipts', '?')} head)"
        )


if __name__ == "__main__":
    raise SystemExit(main())
