#!/usr/bin/env python3
"""Check that bibliography entries in a LaTeX-generated PDF have valid hyperlinks
pointing to the correct papers (matching title and first author)."""

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Optional

import fitz  # PyMuPDF
import requests
from bs4 import BeautifulSoup


# -- Data structures ----------------------------------------------------------

@dataclass
class BibEntry:
    """A single bibliography entry extracted from the PDF."""
    raw_text: str  # full text of the entry
    authors: str = ""  # author string before the year
    year: str = ""
    title: str = ""  # the title (blue text)
    url: str = ""  # hyperlink URI, if any
    status: str = "UNCHECKED"  # OK, NO_LINK, TITLE_MISMATCH, AUTHOR_MISMATCH, HTTP_ERROR, TIMEOUT
    detail: str = ""


# -- PDF extraction -----------------------------------------------------------

def find_references_pages(doc: fitz.Document):
    """Find the page range containing the bibliography.

    Returns (start_page, start_y, end_page, end_y) where the references
    section lives.  end_y may be None if references run to the bottom of
    end_page.
    """
    heading_font = "NimbusRomNo9L-Medi"
    min_heading_size = 11.0

    ref_page = ref_y = None
    end_page = end_y = None

    for page_num in range(len(doc)):
        page = doc[page_num]
        text_dict = page.get_text("dict")
        for block in text_dict["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block["lines"]:
                for span in line["spans"]:
                    if span["font"] == heading_font and span["size"] >= min_heading_size:
                        heading_text = span["text"].strip()
                        if heading_text == "References":
                            ref_page = page_num
                            ref_y = line["bbox"][1]
                        elif ref_page is not None and end_page is None:
                            # First heading AFTER References that looks like a
                            # new section (single letter = appendix, or known names)
                            if (heading_text in ("Appendix",)
                                    or re.match(r"^[A-Z]$", heading_text)
                                    or (page_num > ref_page + 1)):
                                end_page = page_num
                                end_y = line["bbox"][1]

    if ref_page is None:
        raise RuntimeError("Could not find 'References' heading in PDF")

    if end_page is None:
        # References run to the last page that has URI links
        for p in range(len(doc) - 1, ref_page - 1, -1):
            links = doc[p].get_links()
            if any(lnk.get("uri") for lnk in links):
                end_page = p
                end_y = None
                break
        if end_page is None:
            end_page = ref_page
            end_y = None

    return ref_page, ref_y, end_page, end_y


def extract_entries(doc: fitz.Document):
    """Extract bibliography entries with their hyperlinks from the PDF."""
    ref_page, ref_y, end_page, end_y = find_references_pages(doc)
    BLUE = 128  # color value for hyperlink text in this PDF style
    GAP_THRESHOLD = 14.0  # entries are ~18px apart; lines within ~11px

    # Collect all URI links in the references region
    # Map: page_num -> list of (rect, uri)
    page_links = {}
    for p in range(ref_page, end_page + 1):
        page = doc[p]
        uri_links = []
        for lnk in page.get_links():
            uri = lnk.get("uri")
            if not uri:
                continue
            rect = fitz.Rect(lnk["from"])
            if p == ref_page and rect.y0 < ref_y:
                continue
            if p == end_page and end_y is not None and rect.y0 >= end_y:
                continue
            uri_links.append((rect, uri))
        page_links[p] = uri_links

    # Collect all text lines in reading order across the references region.
    # Each item: (page, col, y, line_dict)
    all_lines = []
    for p in range(ref_page, end_page + 1):
        page = doc[p]
        text_dict = page.get_text("dict")
        page_width = page.rect.width
        mid_x = page_width / 2
        # Determine which column the References heading is in
        ref_col = 1 if ref_y > page.rect.height / 3 else 0  # heuristic

        for block in text_dict["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block["lines"]:
                bbox = line["bbox"]
                col = 0 if bbox[0] < mid_x else 1
                # Skip the heading line itself
                if p == ref_page and abs(bbox[1] - ref_y) < 2:
                    continue
                # On the first references page, skip lines before the heading
                # and skip the opposite column entirely
                if p == ref_page:
                    if col == ref_col and bbox[1] < ref_y:
                        continue
                    if col != ref_col:
                        continue
                # On the end page, stop before the next section
                if p == end_page and end_y is not None and bbox[1] >= end_y:
                    continue
                all_lines.append((p, col, bbox[1], line))

    # Sort in reading order: page, then column (left before right), then y
    all_lines.sort(key=lambda x: (x[0], x[1], x[2]))

    # Group lines into entries based on vertical gaps
    entries = []
    current_lines = []
    current_blue_spans = []
    current_urls = set()
    prev_page, prev_col, prev_y = None, None, None

    def flush():
        if current_lines:
            entry = _build_entry(current_lines, current_blue_spans, current_urls)
            if entry:
                entries.append(entry)

    for p, col, y, line in all_lines:
        # Detect entry boundary
        new_entry = False
        if prev_page is not None:
            if p != prev_page or col != prev_col:
                new_entry = True  # column or page break
            elif y - prev_y > GAP_THRESHOLD:
                new_entry = True  # vertical gap between entries

        if new_entry:
            flush()
            current_lines = []
            current_blue_spans = []
            current_urls = set()

        prev_page, prev_col, prev_y = p, col, y

        # Collect text and blue spans
        line_text = ""
        for span in line["spans"]:
            line_text += span["text"]
            if span["color"] == BLUE:
                current_blue_spans.append(span["text"])
                # Match span to URI link by rectangle intersection
                span_rect = fitz.Rect(span["bbox"])
                for link_rect, uri in page_links.get(p, []):
                    if span_rect.intersects(link_rect):
                        current_urls.add(uri)
        current_lines.append(line_text)

    flush()
    return entries


def _build_entry(lines, blue_spans, urls):
    """Build a BibEntry from collected lines, blue spans, and URLs."""
    raw = " ".join(l.strip() for l in lines if l.strip())
    if not raw or len(raw) < 20:
        return None

    title = " ".join(blue_spans).strip()
    # Clean up hyphenation artifacts
    title = re.sub(r"- ", "", title)

    # Extract first URL (prefer non-fragment links)
    url = ""
    for u in sorted(urls):
        if u.startswith("http"):
            url = u
            break

    # Parse authors: everything before the year
    year_match = re.search(r"\b(19|20)\d{2}[a-z]?\b", raw)
    authors = ""
    year = ""
    if year_match:
        authors = raw[:year_match.start()].strip().rstrip(".")
        year = year_match.group()

    return BibEntry(
        raw_text=raw,
        authors=authors,
        year=year,
        title=title,
        url=url,
    )


# -- Link validation ----------------------------------------------------------

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
})
TIMEOUT = 20


def normalize(text: str) -> str:
    """Lowercase, collapse whitespace, strip punctuation for fuzzy matching."""
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def first_author_surname(authors: str) -> str:
    """Extract the surname of the first author."""
    # Handle "Last, First and ..." or "First Last, ..."
    authors = authors.strip()
    if not authors:
        return ""
    first = authors.split(",")[0].split(" and ")[0].strip()
    # Take the last word as surname
    parts = first.split()
    if not parts:
        return ""
    # If it looks like "Last, First" the first part is the surname
    if "," in authors.split(" and ")[0].split(".")[0][:len(first) + 5]:
        return parts[0].rstrip(",")
    return parts[-1]


def fetch_page_text(url: str) -> Optional[str]:
    """Fetch a URL and return its visible text content."""
    try:
        resp = SESSION.get(url, timeout=TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        # Remove script/style elements
        for tag in soup(["script", "style"]):
            tag.decompose()
        return soup.get_text(separator=" ", strip=True)
    except requests.Timeout:
        return None
    except requests.RequestException:
        return None


def _title_is_url(title: str) -> bool:
    """Check if the extracted 'title' is actually just a URL."""
    cleaned = re.sub(r"\s+", "", title)
    return cleaned.startswith("http") or "://" in cleaned


def _match_title(title_norm: str, page_text_norm: str) -> float:
    """Return the ratio of title words found in the page text."""
    title_words = title_norm.split()
    if len(title_words) >= 3:
        matches = sum(1 for w in title_words if w in page_text_norm)
        return matches / len(title_words)
    else:
        return 1.0 if title_norm in page_text_norm else 0.0


def check_entry(entry: BibEntry) -> BibEntry:
    """Validate a single bibliography entry's URL."""
    if not entry.url:
        entry.status = "NO_LINK"
        entry.detail = "No hyperlink found on the title"
        return entry

    if not entry.title:
        entry.status = "NO_TITLE"
        entry.detail = "Could not extract title text from entry"
        return entry

    # If the "title" is just the URL text (e.g. @misc with \url{}),
    # we can only check that the URL is reachable
    title_is_url = _title_is_url(entry.title)

    try:
        # For PDF links, just do a HEAD request
        if entry.url.lower().endswith(".pdf"):
            resp = SESSION.head(entry.url, timeout=TIMEOUT, allow_redirects=True)
            resp.raise_for_status()
            entry.status = "OK_HEAD"
            entry.detail = "PDF link is reachable (content not checked)"
            return entry

        resp = SESSION.get(entry.url, timeout=TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
    except requests.Timeout:
        entry.status = "TIMEOUT"
        entry.detail = f"Timeout fetching {entry.url}"
        return entry
    except requests.RequestException as e:
        # Distinguish 403 (blocked by publisher) from real errors
        status_code = getattr(getattr(e, 'response', None), 'status_code', None)
        if status_code == 403:
            entry.status = "FORBIDDEN"
            entry.detail = f"Access blocked (403) at {resp.url} — cannot verify"
        else:
            entry.status = "HTTP_ERROR"
            entry.detail = f"HTTP error for {entry.url}: {e}"
        return entry

    # If title is a URL, just check reachability
    if title_is_url:
        entry.status = "OK"
        entry.detail = "URL-type entry; link is reachable"
        return entry

    content_type = resp.headers.get("content-type", "")
    if "pdf" in content_type.lower():
        entry.status = "OK_HEAD"
        entry.detail = "Response is a PDF (content not checked)"
        return entry

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    page_text = soup.get_text(separator=" ", strip=True)
    page_text_norm = normalize(page_text)

    # Check title
    title_norm = normalize(entry.title)
    title_match_ratio = _match_title(title_norm, page_text_norm)

    if title_match_ratio < 0.6:
        entry.status = "TITLE_MISMATCH"
        entry.detail = (f"Title '{entry.title}' not found at {entry.url} "
                        f"(match ratio: {title_match_ratio:.0%})")
        return entry

    # Check first author surname
    surname = first_author_surname(entry.authors)
    if surname and normalize(surname) not in page_text_norm:
        entry.status = "AUTHOR_MISMATCH"
        entry.detail = f"First author surname '{surname}' not found at {entry.url}"
        return entry

    entry.status = "OK"
    entry.detail = ""
    return entry


# -- Output -------------------------------------------------------------------

# ANSI colors
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
BOLD = "\033[1m"
RESET = "\033[0m"

STATUS_COLORS = {
    "OK": GREEN,
    "OK_HEAD": GREEN,
    "FORBIDDEN": CYAN,
    "NO_LINK": YELLOW,
    "NO_TITLE": YELLOW,
    "TITLE_MISMATCH": RED,
    "AUTHOR_MISMATCH": RED,
    "HTTP_ERROR": RED,
    "TIMEOUT": RED,
}


def print_entry(i: int, entry: BibEntry):
    color = STATUS_COLORS.get(entry.status, RESET)
    # Truncate title for display
    title_display = entry.title[:70] + ("..." if len(entry.title) > 70 else "") if entry.title else "(no title)"
    status_str = f"{color}{entry.status}{RESET}"

    print(f"  [{status_str}] {title_display}")
    if entry.detail and entry.status not in ("OK",):
        print(f"         {entry.detail}")
    if entry.url and entry.status not in ("OK", "OK_HEAD"):
        print(f"         URL: {entry.url}")


def print_summary(entries: list[BibEntry]):
    total = len(entries)
    ok = sum(1 for e in entries if e.status in ("OK", "OK_HEAD"))
    forbidden = sum(1 for e in entries if e.status == "FORBIDDEN")
    no_link = sum(1 for e in entries if e.status == "NO_LINK")
    errors = total - ok - forbidden - no_link

    print(f"\n{BOLD}Summary:{RESET} {total} entries, "
          f"{GREEN}{ok} OK{RESET}, "
          f"{CYAN}{forbidden} blocked (403){RESET}, "
          f"{YELLOW}{no_link} missing links{RESET}, "
          f"{RED}{errors} errors{RESET}")


# -- Main ---------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Check bibliography hyperlinks in a LaTeX-generated PDF")
    parser.add_argument("pdf", help="Path to the PDF file")
    parser.add_argument("--json", action="store_true", dest="json_output",
                        help="Output results as JSON")
    parser.add_argument("--no-fetch", action="store_true",
                        help="Skip URL fetching (only check for missing links)")
    parser.add_argument("--delay", type=float, default=0.5,
                        help="Delay in seconds between HTTP requests (default: 0.5)")
    args = parser.parse_args()

    doc = fitz.open(args.pdf)
    entries = extract_entries(doc)
    doc.close()

    if not args.json_output:
        print(f"{BOLD}Found {len(entries)} bibliography entries{RESET}\n")

    for i, entry in enumerate(entries):
        if not args.no_fetch and entry.url:
            check_entry(entry)
            if i < len(entries) - 1:
                time.sleep(args.delay)
        elif not entry.url:
            entry.status = "NO_LINK"
            entry.detail = "No hyperlink found on the title"

        if not args.json_output:
            print_entry(i, entry)

    if args.json_output:
        results = []
        for e in entries:
            results.append({
                "title": e.title,
                "authors": e.authors,
                "year": e.year,
                "url": e.url,
                "status": e.status,
                "detail": e.detail,
            })
        print(json.dumps(results, indent=2))
    else:
        print_summary(entries)

    # Exit code
    has_problems = any(e.status not in ("OK", "OK_HEAD", "FORBIDDEN", "UNCHECKED") for e in entries)
    sys.exit(1 if has_problems else 0)


if __name__ == "__main__":
    main()
