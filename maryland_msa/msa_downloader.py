#!/usr/bin/env python3
"""
Maryland State Archives (MSA) USCT Pension File Downloader
==========================================================
Collection: MSA SC 4126, Series 1 -- "U.S. Colored Troops Pension File Collection"
Index:      https://speccol.msa.maryland.gov/pages/speccol/series.aspx?speccol=4126&series=1

How it works
------------
1. INVENTORY  The series page is an ASP.NET grid. We post back to it (100 rows/page) and parse every
              unit (one unit = one soldier's pension file, or a placeholder saying the file was not
              available). Every unit is stored in table `msa_units` with status pending / unavailable /
              no_link. This step is cheap (~6 requests) and idempotent.
2. DOWNLOAD   MSA publishes each pension file as one PDF *per page*
              (<folder>/pdf/msa_sc4126_<unit>-<page:04d>.pdf). For each pending unit we fetch every page
              (tracked in `msa_pages`, so an interrupted run resumes), merge them with pypdf into ONE PDF
              per soldier, and record the result. The per-unit folder is taken from the unit's own viewer
              link (it varies: msa_sc4126_01, _02, ...), never guessed from the unit number.
3. STATS      `--stats` prints / writes a markdown summary from the database.

Data lives in the existing IAAM database `usct_pension_files/pension_data.db`, in NEW tables prefixed
`msa_` (the IAAM `items` / `files` / `logs` tables are never touched). Merged PDFs go to
`usct_pension_files/MSA_SC4126/` (separate from the IAAM A_B-style letter folders so the same soldier
in both sources can never overwrite one another).

Examples
--------
  python maryland_msa/msa_downloader.py --inventory-only      # load all 568 units, download nothing
  python maryland_msa/msa_downloader.py --sample 5            # download 5 short, varied-regiment files
  python maryland_msa/msa_downloader.py --unit 1 4            # download specific units
  python maryland_msa/msa_downloader.py --limit 20            # next 20 pending units
  python maryland_msa/msa_downloader.py                       # everything pending (~21k page requests)
  python maryland_msa/msa_downloader.py --stats               # report only

Be a good guest: pages are fetched sequentially with a random 1-3 s delay. Set MSA_CONTACT in the
environment to append a contact address to the User-Agent (it is never hard-coded here).
"""

import argparse
import html
import logging
import os
import random
import re
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

import requests
from pypdf import PdfReader, PdfWriter
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "usct_pension_files"
OUT_DIR = DATA_DIR / "MSA_SC4126"
PAGES_DIR = OUT_DIR / "_pages"
DB_FILE = DATA_DIR / "pension_data.db"
LOG_FILE = OUT_DIR / "msa_downloader.log"
STATS_FILE = OUT_DIR / "MSA_STATS.md"

SERIES_URL = "https://speccol.msa.maryland.gov/pages/speccol/series.aspx?speccol=4126&series=1"
FORM_PREFIX = "ctl00$ctl00$MainContent$MainContent$"
OLD_HOST = "http://mdhistory.net"
NEW_HOST = "https://mdhistory.msa.maryland.gov"
MAX_UNKNOWN_PAGES = 600  # safety cap when a unit has no declared page count

ua = "USCT-Pension-Downloader/1.0 (Carnegie Mellon University research project)"
if os.environ.get("MSA_CONTACT"):
    ua += f"; contact: {os.environ['MSA_CONTACT']}"
session = requests.Session()
session.headers.update({"User-Agent": ua, "Referer": SERIES_URL})


# ============================================================================
# Database
# ============================================================================

def init_db(path):
    conn = sqlite3.connect(path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS msa_units (
            unit_id          INTEGER PRIMARY KEY,      -- N in 'MSA SC 4126-1-N'
            accession        TEXT NOT NULL,
            availability     TEXT NOT NULL,            -- record | unavailable | other
            name_raw         TEXT,
            surname          TEXT,
            given            TEXT,
            life_dates       TEXT,
            birthplace       TEXT,
            rank             TEXT,
            company          TEXT,
            regiment         TEXT,
            enlistment_date  TEXT,
            discharge_date   TEXT,
            declared_pages   INTEGER,
            viewer_url       TEXT,
            base_url         TEXT,
            description      TEXT,
            status           TEXT NOT NULL DEFAULT 'pending',
                -- pending | in_progress | completed | partial | error | unavailable | no_link
            pages_downloaded INTEGER,
            extra_page_found INTEGER,                  -- 1 if page declared+1 exists (count under-declared)
            merged_pdf_pages INTEGER,
            merged_path      TEXT,
            merged_bytes     INTEGER,
            error_message    TEXT,
            date_inventory   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            date_downloaded  TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS msa_pages (
            unit_id  INTEGER NOT NULL,
            page     INTEGER NOT NULL,
            url      TEXT NOT NULL,
            status   TEXT NOT NULL DEFAULT 'pending',  -- pending | downloaded | missing | error
            bytes    INTEGER,
            local_path TEXT,
            PRIMARY KEY (unit_id, page),
            FOREIGN KEY (unit_id) REFERENCES msa_units(unit_id)
        );
        CREATE TABLE IF NOT EXISTS msa_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            level TEXT NOT NULL,
            message TEXT NOT NULL,
            unit_id INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_msa_units_status ON msa_units(status);
        CREATE INDEX IF NOT EXISTS idx_msa_pages_status ON msa_pages(status);
    """)
    conn.commit()
    return conn


def db_log(conn, level, message, unit_id=None):
    if level in ("WARNING", "ERROR"):
        conn.execute("INSERT INTO msa_log (level, message, unit_id) VALUES (?,?,?)", (level, message, unit_id))
        conn.commit()


# ============================================================================
# Inventory (ASP.NET postback scraping)
# ============================================================================

def _hidden_fields(t):
    f = {}
    for m in re.finditer(r'<input[^>]*type="hidden"[^>]*>', t):
        tag = m.group(0)
        n = re.search(r'name="([^"]+)"', tag)
        v = re.search(r'value="([^"]*)"', tag)
        if n:
            f[n.group(1)] = html.unescape(v.group(1)) if v else ""
    return f


def _is_error(t):
    return len(t) < 20000 and ("Runtime Error" in t or "Server Error" in t)


def _grid_page(p, delay, tries=6):
    """Fetch grid page p (100 rows/page). The MSA ASP.NET host intermittently answers a postback with a
    'Runtime Error' page, so on any failure restart from a clean GET and replay the postbacks."""
    last_err = None
    for attempt in range(tries):
        try:
            sess = requests.Session()
            sess.headers.update(session.headers)
            t = sess.get(SERIES_URL, timeout=30).text
            f = _hidden_fields(t)
            f.update({"__EVENTTARGET": FORM_PREFIX + "NumberOfItemsDropDownList", "__EVENTARGUMENT": "",
                      FORM_PREFIX + "NumberOfItemsDropDownList": "100"})
            t = sess.post(SERIES_URL, data=f, timeout=60).text
            if _is_error(t):
                raise RuntimeError("runtime error on page-size postback")
            if p > 1:
                time.sleep(delay)
                f = _hidden_fields(t)
                f.update({"__EVENTTARGET": FORM_PREFIX + "resultsGrid", "__EVENTARGUMENT": f"Page${p}"})
                t = sess.post(SERIES_URL, data=f, timeout=60).text
                if _is_error(t):
                    raise RuntimeError(f"runtime error on page {p} postback")
            return t
        except (requests.RequestException, RuntimeError) as e:
            last_err = e
            logging.info(f"  inventory page {p}: attempt {attempt + 1}/{tries} failed ({e}); retrying")
            time.sleep(delay * (attempt + 1))
    raise RuntimeError(f"inventory page {p} failed after {tries} attempts: {last_err}")


def fetch_inventory_pages(delay=3.0):
    """Return (list of HTML strings, one per 100-row grid page, total units reported by the site)."""
    pages, total, p = [], None, 1
    while True:
        t = _grid_page(p, delay)
        if total is None:
            m = re.search(r"contains\s*</?[^>]*>\s*(\d+)", t, re.S)
            total = int(m.group(1)) if m else None
        pages.append(t)
        m = re.search(r"Showing results\s+(\d+)\s+to\s+(\d+)", re.sub(r"<[^>]+>", " ", t))
        last = int(m.group(2)) if m else 0
        logging.info(f"  inventory page {p}: rows up to {last} of {total}")
        if total is None or last >= total or p >= 50:
            break
        p += 1
        time.sleep(delay)
    return pages, total


def parse_name(name_raw):
    """'Levan N. Purnell, alias Levan Newton (c. 1845-1910)' -> (surname, given, life_dates)."""
    s = name_raw.strip()
    life = None
    m = re.search(r"\(([^)]*)\)\s*$", s)
    if m:
        life, s = m.group(1).strip(), s[: m.start()].strip()
    s = re.split(r",?\s+alias\s+", s, flags=re.I)[0]
    suffix = ""
    m = re.search(r",?\s+(Jr|Sr|II|III|IV)\.?$", s, flags=re.I)
    if m:
        suffix, s = m.group(1).title(), s[: m.start()].strip()
    toks = s.replace(",", " ").split()
    if not toks:
        return None, None, life
    surname = toks[-1]
    given = " ".join(toks[:-1]) + (f" {suffix}" if suffix else "")
    return surname, given.strip(), life


def parse_inventory(pages):
    units = {}
    for t in pages:
        links = {}
        for m in re.finditer(r'href="(https?://mdhistory[^"]+/html/msa_sc4126_(\d+)-\d+\.html)"', t):
            links.setdefault(int(m.group(2)), m.group(1))
        body = re.sub(r"(?s)<script.*?</script>|<style.*?</style>", "", t)
        txt = html.unescape(re.sub(r"<[^>]+>", "\n", body))
        txt = re.sub(r"\n\s*\n+", "\n", txt)
        parts = re.split(r"\n(MSA SC 4126-1-\d+)\n", txt)
        for i in range(1, len(parts), 2):
            acc, chunk = parts[i], parts[i + 1]
            uid = int(acc.rsplit("-", 1)[1])
            field = lambda label: (re.search(rf"^{label}:\s*(.*)$", chunk, re.M | re.I) or [None, None])[1]
            rec = re.search(r"Copy of Pension Record for:\s*(.+)", chunk)
            pg = re.search(r"[Ff]older [Cc]ontains\s+([\d,]+)\s+[Pp]ages?", chunk)
            if "not available" in chunk.lower():
                avail = "unavailable"
            elif rec:
                avail = "record"
            else:
                avail = "other"
            name_raw = rec.group(1).strip() if rec else None
            surname, given, life = parse_name(name_raw) if name_raw else (None, None, None)
            viewer = links.get(uid)
            base = None
            if viewer:
                viewer = viewer.replace(OLD_HOST, NEW_HOST)
                base = viewer.rsplit("/html/", 1)[0]
            units[uid] = dict(
                unit_id=uid, accession=acc, availability=avail, name_raw=name_raw, surname=surname,
                given=given, life_dates=life, birthplace=(field("Birthplace") or "").strip() or None,
                rank=(field("Rank") or "").strip() or None, company=(field("Company") or "").strip() or None,
                regiment=(field("Regiment") or "").strip() or None,
                enlistment_date=(field("Enlistment Date") or "").strip() or None,
                discharge_date=(field("Discharged Date") or "").strip() or None,
                declared_pages=int(pg.group(1).replace(",", "")) if pg else None,
                viewer_url=viewer, base_url=base,
                description=re.sub(r"\s+", " ", chunk.strip())[:600],
            )
    return units


def load_inventory(conn, delay=3.0):
    logging.info("Fetching inventory from MSA ...")
    pages, total = fetch_inventory_pages(delay)
    units = parse_inventory(pages)
    logging.info(f"  site reports {total} units; parsed {len(units)}")
    if total is not None and len(units) != total:
        logging.warning(f"  parsed {len(units)} units but site says {total}")
        db_log(conn, "WARNING", f"inventory parsed {len(units)} units, site says {total}")
    cols = ["unit_id", "accession", "availability", "name_raw", "surname", "given", "life_dates", "birthplace",
            "rank", "company", "regiment", "enlistment_date", "discharge_date", "declared_pages", "viewer_url",
            "base_url", "description"]
    for u in units.values():
        status = "unavailable" if u["availability"] == "unavailable" else ("pending" if u["base_url"] else "no_link")
        exists = conn.execute("SELECT 1 FROM msa_units WHERE unit_id=?", (u["unit_id"],)).fetchone()
        if exists:  # refresh descriptive fields only; never reset download progress
            sets = ", ".join(f"{c}=?" for c in cols[1:])
            conn.execute(f"UPDATE msa_units SET {sets} WHERE unit_id=?", [u[c] for c in cols[1:]] + [u["unit_id"]])
            conn.execute("""UPDATE msa_units SET status=? WHERE unit_id=? AND status IN
                            ('pending','unavailable','no_link')""", (status, u["unit_id"]))
        else:
            conn.execute(f"INSERT INTO msa_units ({','.join(cols)}, status) VALUES ({','.join('?'*len(cols))}, ?)",
                         [u[c] for c in cols] + [status])
    conn.commit()
    return units


# ============================================================================
# Downloading
# ============================================================================

def sanitize(name):
    for ch in '/\\:*?"<>|\n\r':
        name = name.replace(ch, "_")
    return re.sub(r"\s+", " ", name).strip()[:150]


def out_filename(u):
    who = f"{u['surname']} {u['given']}".strip() if u["surname"] else "Unknown"
    return sanitize(f"{who} - {u['accession']}") + ".pdf"


def page_url(base, unit_id, page):
    return f"{base}/pdf/msa_sc4126_{unit_id}-{page:04d}.pdf"


def fetch_page(url, dest, min_delay, max_delay):
    """Return ('downloaded', bytes) | ('missing', 0) | raises on persistent error."""
    for attempt in range(3):
        try:
            r = session.get(url, timeout=60)
            if r.status_code == 404:
                return "missing", 0
            r.raise_for_status()
            if not r.content.startswith(b"%PDF"):
                raise ValueError(f"not a PDF (content-type {r.headers.get('content-type')})")
            dest.write_bytes(r.content)
            return "downloaded", len(r.content)
        except (requests.RequestException, ValueError):
            if attempt == 2:
                raise
            time.sleep(random.uniform(min_delay, max_delay) * (attempt + 2))


def download_unit(conn, uid, min_delay, max_delay, keep_pages):
    u = dict(zip([c[1] for c in conn.execute("PRAGMA table_info(msa_units)")],
                 conn.execute("SELECT * FROM msa_units WHERE unit_id=?", (uid,)).fetchone()))
    conn.execute("UPDATE msa_units SET status='in_progress', error_message=NULL WHERE unit_id=?", (uid,))
    conn.commit()
    pdir = PAGES_DIR / str(uid)
    pdir.mkdir(parents=True, exist_ok=True)
    declared = u["declared_pages"]
    limit = declared or MAX_UNKNOWN_PAGES
    missing, errors, files = [], [], []
    bar = tqdm(total=declared, desc=f"unit {uid} {u['surname'] or ''}", leave=False)
    for p in range(1, limit + 1):
        url = page_url(u["base_url"], uid, p)
        row = conn.execute("SELECT status, local_path FROM msa_pages WHERE unit_id=? AND page=?", (uid, p)).fetchone()
        dest = pdir / f"{p:04d}.pdf"
        if row and row[0] == "downloaded" and Path(row[1]).exists():
            files.append(dest)
            bar.update(1)
            continue
        try:
            status, nbytes = fetch_page(url, dest, min_delay, max_delay)
        except Exception as e:
            status, nbytes = "error", 0
            errors.append(f"page {p}: {e}")
        conn.execute("""INSERT INTO msa_pages (unit_id,page,url,status,bytes,local_path) VALUES (?,?,?,?,?,?)
                        ON CONFLICT(unit_id,page) DO UPDATE SET status=excluded.status, bytes=excluded.bytes,
                        local_path=excluded.local_path, url=excluded.url""",
                     (uid, p, url, status, nbytes, str(dest) if status == "downloaded" else None))
        conn.commit()
        if status == "downloaded":
            files.append(dest)
        elif status == "missing":
            if not declared:   # undeclared count: first 404 = end of file
                break
            missing.append(p)
        bar.update(1)
        time.sleep(random.uniform(min_delay, max_delay))
    bar.close()

    # Is the declared count right? Probe one page past the end.
    extra = None
    if declared and not errors:
        time.sleep(random.uniform(min_delay, max_delay))
        try:
            st, _ = fetch_page(page_url(u["base_url"], uid, declared + 1), pdir / "_probe.pdf", min_delay, max_delay)
            extra = 1 if st == "downloaded" else 0
            (pdir / "_probe.pdf").unlink(missing_ok=True)
        except Exception as e:
            errors.append(f"probe page {declared + 1}: {e}")

    notes = []
    if missing:
        notes.append(f"missing pages {missing}")
    notes += errors
    if extra:
        notes.append(f"page {declared + 1} exists beyond declared count {declared}")

    if not files:
        conn.execute("UPDATE msa_units SET status='error', error_message=?, pages_downloaded=0 WHERE unit_id=?",
                     ("; ".join(notes) or "no pages downloaded", uid))
        conn.commit()
        db_log(conn, "ERROR", "; ".join(notes) or "no pages", uid)
        return "error"

    writer = PdfWriter()
    for f in files:
        for pg in PdfReader(str(f)).pages:
            writer.add_page(pg)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / out_filename(u)
    with open(out, "wb") as fh:
        writer.write(fh)
    merged_pages = len(PdfReader(str(out)).pages)
    if merged_pages != len(files):
        notes.append(f"merged PDF has {merged_pages} pages from {len(files)} page files")
    complete = not missing and not errors and (declared is None or len(files) == declared) and not extra
    status = "completed" if complete else "partial"
    conn.execute("""UPDATE msa_units SET status=?, pages_downloaded=?, extra_page_found=?, merged_pdf_pages=?,
                    merged_path=?, merged_bytes=?, error_message=?, date_downloaded=CURRENT_TIMESTAMP
                    WHERE unit_id=?""",
                 (status, len(files), extra, merged_pages, str(out.relative_to(DATA_DIR)), out.stat().st_size,
                  "; ".join(notes) or None, uid))
    conn.commit()
    if notes:
        db_log(conn, "WARNING", "; ".join(notes), uid)
    if not keep_pages:
        for f in pdir.glob("*.pdf"):
            f.unlink()
        try:
            pdir.rmdir()
        except OSError:
            pass
    logging.info(f"unit {uid} {u['surname']}: {status}, {len(files)} pages -> {out.name} ({out.stat().st_size//1024} KB)")
    return status


def choose_sample(conn, n):
    """Short files (cheap to download and email), spread across regiments."""
    rows = conn.execute("""SELECT unit_id, regiment, declared_pages FROM msa_units
                           WHERE status='pending' AND declared_pages BETWEEN 8 AND 25
                           ORDER BY declared_pages, unit_id""").fetchall()
    chosen, seen = [], set()
    for uid, reg, _ in rows:
        if reg not in seen:
            chosen.append(uid)
            seen.add(reg)
        if len(chosen) == n:
            break
    return chosen


# ============================================================================
# Stats
# ============================================================================

def build_stats(conn):
    q = lambda sql, *a: conn.execute(sql, a).fetchall()
    one = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
    L = ["# Maryland State Archives USCT Pension Files (MSA SC 4126-1): inventory & download statistics", ""]
    total = one("SELECT COUNT(*) FROM msa_units")
    L += [f"Source: {SERIES_URL}", "", "## Inventory", ""]
    L += [f"- Units listed on the series page: **{total}**"]
    for av, n in q("SELECT availability, COUNT(*) FROM msa_units GROUP BY availability ORDER BY 2 DESC"):
        label = {"record": "pension record described", "unavailable": '"File not available at time of collection processing"',
                 "other": "other / unrecognised description"}[av]
        L.append(f"  - {n} {label}")
    recs = one("SELECT COUNT(*) FROM msa_units WHERE availability='record'")
    linked = one("SELECT COUNT(*) FROM msa_units WHERE availability='record' AND base_url IS NOT NULL")
    nolink = recs - linked
    undeclared = one("SELECT COUNT(*) FROM msa_units WHERE availability='record' AND declared_pages IS NULL")
    other_linked = one("SELECT COUNT(*) FROM msa_units WHERE availability!='record' AND base_url IS NOT NULL")
    L += [f"- Of the {recs} records: **{linked} have a downloadable scan link**, {nolink} have none",
          f"- Records with no declared page count: {undeclared} (the downloader walks them until a 404)",
          f"- Non-record units that nonetheless carry a viewer link: {other_linked}", ""]
    tot_pages = one("SELECT COALESCE(SUM(declared_pages),0) FROM msa_units WHERE base_url IS NOT NULL")
    L += ["## Size", "", f"- Declared pages across downloadable records: **{tot_pages:,}**"]
    ps = sorted(r[0] for r in q("SELECT declared_pages FROM msa_units WHERE base_url IS NOT NULL AND declared_pages IS NOT NULL"))
    if ps:
        L.append(f"- Pages per record: min {ps[0]}, median {ps[len(ps)//2]}, mean {sum(ps)/len(ps):.0f}, max {ps[-1]}")
    dl = one("SELECT COUNT(*) FROM msa_pages WHERE status='downloaded'")
    if dl:
        b = one("SELECT SUM(bytes) FROM msa_pages WHERE status='downloaded'")
        per = b / dl
        L.append(f"- Measured so far: {dl} page files, {b/1e6:.1f} MB, **{per/1024:.0f} KB/page** "
                 f"-> full collection estimate ~{per*tot_pages/1e9:.1f} GB "
                 f"(small sample of short files; treat as rough)")
    L += ["", "## People", ""]
    L.append("Top regiments: " + ", ".join(f"{r} ({n})" for r, n in q(
        "SELECT regiment, COUNT(*) FROM msa_units WHERE availability='record' AND regiment IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 8")))
    L.append("")
    L.append("Top ranks: " + ", ".join(f"{r} ({n})" for r, n in q(
        "SELECT rank, COUNT(*) FROM msa_units WHERE availability='record' AND rank IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 6")))
    L.append("")
    L.append("Top birthplaces: " + ", ".join(f"{r} ({n})" for r, n in q(
        "SELECT birthplace, COUNT(*) FROM msa_units WHERE availability='record' AND birthplace IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 6")))
    L += ["", "## Download status", ""]
    for s, n in q("SELECT status, COUNT(*) FROM msa_units GROUP BY status ORDER BY 2 DESC"):
        L.append(f"- {s}: {n}")
    done = q("""SELECT unit_id, surname, given, regiment, declared_pages, pages_downloaded, merged_pdf_pages,
                       merged_bytes, status, error_message FROM msa_units WHERE merged_path IS NOT NULL ORDER BY unit_id""")
    if done:
        L += ["", "## Downloaded files", "",
              "| Unit | Soldier | Regiment | Declared pp | Downloaded pp | Merged PDF pp | Size | Status |",
              "|---|---|---|---|---|---|---|---|"]
        for uid, sn, gn, reg, dp, pd, mp, mb, st, err in done:
            L.append(f"| 4126-1-{uid} | {gn} {sn} | {reg} | {dp} | {pd} | {mp} | {mb/1024:.0f} KB | {st}{' ('+err+')' if err else ''} |")
        L.append("")
        L.append(f"Total on disk: {sum(r[7] for r in done)/1e6:.1f} MB in {len(done)} file(s).")
    L += ["", "---", "Credit: Maryland State Archives, U.S. Colored Troops Pension File Collection (MSA SC 4126). "
          "Source records: National Archives and Records Administration pension files."]
    return "\n".join(L) + "\n"


# ============================================================================
# Main
# ============================================================================

def main():
    ap = argparse.ArgumentParser(description="Download MSA SC 4126 USCT pension files")
    ap.add_argument("--inventory-only", action="store_true", help="load the unit inventory, download nothing")
    ap.add_argument("--refresh-inventory", action="store_true", help="re-fetch inventory even if already loaded")
    ap.add_argument("--sample", type=int, metavar="N", help="download N short, varied-regiment records")
    ap.add_argument("--unit", type=int, nargs="+", help="download these unit numbers")
    ap.add_argument("--limit", type=int, help="max units to download this run")
    ap.add_argument("--min-delay", type=float, default=1.0)
    ap.add_argument("--max-delay", type=float, default=3.0)
    ap.add_argument("--keep-pages", action="store_true", help="keep the per-page PDFs after merging")
    ap.add_argument("--stats", action="store_true", help="print/write statistics and exit")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s",
                        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()])
    conn = init_db(DB_FILE)
    logging.info(f"Database: {DB_FILE}  |  User-Agent: {ua}")

    if args.stats:
        text = build_stats(conn)
        STATS_FILE.write_text(text, encoding="utf-8")
        sys.stdout.buffer.write(text.encode("utf-8", "replace"))
        return

    if args.refresh_inventory or conn.execute("SELECT COUNT(*) FROM msa_units").fetchone()[0] == 0:
        load_inventory(conn)
    if args.inventory_only:
        STATS_FILE.write_text(build_stats(conn), encoding="utf-8")
        logging.info("Inventory loaded. Run with --stats to see the summary.")
        return

    if args.unit:
        todo = args.unit
    elif args.sample:
        todo = choose_sample(conn, args.sample)
    else:
        todo = [r[0] for r in conn.execute(
            "SELECT unit_id FROM msa_units WHERE status IN ('pending','in_progress','error','partial') "
            "AND base_url IS NOT NULL ORDER BY unit_id")]
    if args.limit:
        todo = todo[: args.limit]
    logging.info(f"Units to download: {todo}")
    for uid in todo:
        row = conn.execute("SELECT base_url, status FROM msa_units WHERE unit_id=?", (uid,)).fetchone()
        if not row or not row[0]:
            logging.warning(f"unit {uid}: no downloadable link, skipping")
            continue
        if row[1] == "completed":
            logging.info(f"unit {uid}: already completed, skipping")
            continue
        try:
            download_unit(conn, uid, args.min_delay, args.max_delay, args.keep_pages)
        except Exception as e:
            logging.error(f"unit {uid} failed: {e}")
            conn.execute("UPDATE msa_units SET status='error', error_message=? WHERE unit_id=?", (str(e), uid))
            conn.commit()
            db_log(conn, "ERROR", str(e), uid)
        time.sleep(random.uniform(args.min_delay, args.max_delay))

    STATS_FILE.write_text(build_stats(conn), encoding="utf-8")
    logging.info(f"Stats written to {STATS_FILE}")


if __name__ == "__main__":
    main()
