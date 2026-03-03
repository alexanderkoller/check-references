# check_references.py

Checks that bibliography entries in a LaTeX-generated PDF have valid hyperlinks pointing to the correct papers.

## What it does

1. **Extracts** all bibliography entries from the "References" section of a PDF (stops before appendices)
2. **Finds hyperlinks** on blue title text via PDF link annotations
3. **Warns** if any entry has no hyperlink on its title (`NO_LINK`)
4. **Fetches** each linked URL and checks that the page contains:
   - The paper **title** (fuzzy word matching, >=60% of title words must appear)
   - The **first author's surname**

## Usage

```bash
python scripts/check_references.py latex/acl_latex.pdf              # colored terminal output
python scripts/check_references.py --json latex/acl_latex.pdf       # JSON output
python scripts/check_references.py --no-fetch latex/acl_latex.pdf   # extraction only, no HTTP
python scripts/check_references.py --delay 1.0 latex/acl_latex.pdf  # custom delay between requests (default: 0.5s)
```

## Status codes

| Status | Color | Meaning |
|--------|-------|---------|
| `OK` | Green | Title and first author verified on the linked page |
| `OK_HEAD` | Green | Link points to a PDF; reachable but content not parsed |
| `FORBIDDEN` | Cyan | Publisher returned 403; link exists but cannot be verified |
| `NO_LINK` | Yellow | No hyperlink found on the entry's title |
| `NO_TITLE` | Yellow | Could not extract title text from the entry |
| `TITLE_MISMATCH` | Red | Linked page does not contain the expected title |
| `AUTHOR_MISMATCH` | Red | Linked page does not contain the first author's surname |
| `HTTP_ERROR` | Red | HTTP error (connection failure, 404, 500, etc.) |
| `TIMEOUT` | Red | Request timed out (20s) |

Exit code is 0 if all entries are OK/OK_HEAD/FORBIDDEN, 1 otherwise.

## Dependencies

All already available in this project's Python environment:
- `PyMuPDF` (fitz) - PDF parsing
- `requests` - HTTP fetching
- `beautifulsoup4` - HTML text extraction

## How it works (implementation notes)

- Finds the "References" heading by matching font (`NimbusRomNo9L-Medi`, size >= 11) in the PDF's text dict
- Detects end of references by finding the next section heading (appendix letters like "A", "B", etc.)
- Groups text lines into entries using vertical gap detection (~18px between entries vs ~11px within)
- Identifies title text by color value 128 (dark blue = hyperlinked text in this LaTeX style)
- Associates URIs with title spans by intersecting PDF link annotation rectangles with text span bounding boxes
- Handles two-column layout by sorting lines: left column top-to-bottom, then right column

## Known limitations

- The heading font name and blue color value (128) are specific to the ACL LaTeX style; other styles may need adjustment
- Some publishers (tandfonline, iospress, techrxiv, MIT Press) block automated requests with 403
- PDF-linked papers (e.g. NeurIPS direct PDF URLs) are only checked for reachability, not content
- Entries where the title is a `\url{...}` (like game websites) are checked for reachability only
