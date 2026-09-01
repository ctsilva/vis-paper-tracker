# CLAUDE.md

This file provides technical guidance to Claude Code (claude.ai/code) when working with the VIS Paper Tracker codebase.

## Project Overview

This is an IEEE VIS paper availability tracker that searches for academic papers on arXiv (Semantic Scholar is opt-in via `--sources`) and maintains an incremental index of their online availability with timestamps and abstracts. It defaults to VIS 2026 (`DEFAULT_YEAR` in `vis_paper_tracker.py`); `--year` selects any other conference year.

**For user documentation and usage instructions, see [README.md](README.md)**

## Technical Implementation Notes

### Command Line Interface
The script uses argparse for command-line arguments with the following key options:
- `--year`: Conference year to track (default: 2026)
- `--scrape`: Web scraping functionality
- `--add-papers`: Load papers from JSON file
- `--update`: Search for papers online
- `--report`: Generate status report
- `--download-pdfs`: Fetch arXiv PDFs for found papers into `paper_pdfs_<year>/` (`--pdf-dir` overrides)
- `--sources`: Comma-separated search sources (default `arxiv`; `arxiv,semantic_scholar` for a thorough sweep)
- `--log-file`: Enable detailed logging
- `--debug`: Enable debug-level logging

### Python Environment
The project environment is managed with `uv`: `uv venv && uv pip install -r requirements.txt`, then run scripts with `.venv/bin/python` (or `uv run`).

### Data Structures
Papers are represented using the PaperInfo dataclass with fields for title, authors, session, paper_type, venue (TVCG/CG&A tag), location (presentation site), URLs, abstracts, and tracking metadata.

## Architecture

### Core Components

1. **PaperInfo Dataclass**: Tracks each paper's metadata, discovery status, URLs, and abstract
   - Status values: `not_found`, `found`, `error`
   - Source types: `arxiv`, `semantic_scholar`, or comma-separated list
   - Paper type classification: full, short, unknown (posters are excluded)
   - Clean author lists with proper comma handling

2. **PaperSearcher Class**: Main orchestrator that:
   - Manages persistent storage in `paper_tracking_data_<year>/` (VIS 2025 keeps the legacy `paper_tracking_data/`)
   - Implements search across multiple academic sources
   - Maintains per-host rate limiting with backoff (`throttled_get()`)
   - Generates both JSON index and CSV exports
   - **Web Scraping**: Automatically fetches papers from the IEEE VIS website for the selected year
   - **Logging**: Optional detailed logging to file with statistics and progress tracking

### Data Flow

1. **Web Scraping** (optional): Fetch papers directly from the IEEE VIS website with session names and paper types (posters excluded)
2. **Paper Loading**: Papers are loaded from JSON files or existing index
3. **Author Cleaning**: Remove double commas and normalize author lists
4. **Search Process**: Each paper is searched across `self.sources` in priority order, lazily - Semantic Scholar (when enabled) is only queried if arXiv missed
5. **Discovery Tracking**: First discovery dates are recorded when papers are initially found
6. **Abstract Storage**: Longest abstract version is kept if found on multiple sources
7. **Persistence**: Data persists in `paper_index.json` and `paper_availability.csv`
8. **Logging** (optional): Detailed status reports are generated with paper type and session statistics

### Search Implementation

- **arXiv Search**: Uses XML API with title-based queries, supports partial title matching
- **Semantic Scholar**: REST API with author-assisted matching for better precision
- **Title Matching**: Fuzzy matching with 70% threshold using word overlap ratio
- **Web Scraping**: `scrape_papers()` fetches `https://ieeevis.org/year/<year>/info/program/papers_list/` and `parse_papers_html()` walks the article in document order: `<h1>` sets the full/short category, `<h2>` the session, and each `<p><strong>Title<span>(TVCG)</span></strong><br>Authors<span> · Site</span></p>` yields one paper. The parser also strips a leading "by " from author text, as used by older years' pages.

## Key Files

- `vis_paper_tracker.py`: Main script with all search and tracking logic
- `vis2026_papers.json`: Input file with IEEE VIS 2026 paper list (287 papers: 219 full, 68 short)
- `vis2025_papers.json`: Input file with the IEEE VIS 2025 paper list (290 papers)
- `paper_tracking_data_2026/paper_index.json`: Persistent tracking database (auto-saved every 10 searches)
- `paper_tracking_data_2026/paper_availability.csv`: Export for data analysis
- `paper_tracking_data/`: VIS 2025 tracking database (legacy directory name)
- Log files (optional): Detailed tracking status and statistics

## Project Structure

The repository maintains a clean structure with only essential files:
- No duplicate JSON variants (cleaned up during development)
- One seed JSON per conference year (`vis<year>_papers.json`)
- Separate live tracking database per year (`paper_tracking_data_<year>/`)
- Standard Python project layout with requirements.txt and .gitignore

## Rate Limits and API Considerations

- Per-host spacing in `PaperSearcher.host_delays`: 5 s for arXiv (search and PDF hosts), 3 s for Semantic Scholar
- `throttled_get()` retries HTTP 429/5xx up to `max_retries` (4) with exponential backoff, honouring `Retry-After`
- arXiv enforces an IP-level cooldown after bursts; sustained 429s clear after ~15 minutes
- arXiv API: No authentication required, 15-second timeout
- Semantic Scholar: No API key needed for basic search, returns top 5 results
- IEEE VIS website: No authentication needed for scraping

## Dependencies

Install with uv:
```bash
uv venv
uv pip install -r requirements.txt
```

## Error Handling

The script continues processing even if individual paper searches fail, logging errors but not stopping the batch process. Failed searches retain their previous status in the index. All errors are logged with timestamps when using the `--log-file` option.

## Development Notes

### 2026 Update
- Generalized the tracker to any conference year via `--year` (default 2026)
- Rewrote the scraper for the current ieeevis.org markup (the old "Title by Authors" layout is gone; the 2025 URL now 404s)
- Added `venue` (TVCG/CG&A) and `location` fields to PaperInfo
- Per-year data directories; VIS 2025 data stays in `paper_tracking_data/`
- `analyze_authors.py` takes `--year` and defaults to the matching directory
- Removed the unused `extract_vis2025_papers()` regex fallback and the hardcoded VIS 2025 sample papers
- Environment now managed with `uv`
- Added `throttled_get()`: per-host request spacing with exponential backoff on 429/5xx. Searches return a fourth `errored` flag so a failed request is recorded as status `error` (retried by the next `--update`) instead of `not_found` - `update_all_papers()` re-checks both statuses.
- Added `--sources` (`DEFAULT_SOURCES = ['arxiv']`): Semantic Scholar is opt-in. On the VIS 2026 data it added 11 of 172 finds while turning a ~25 minute run into several hours, and its hits have no fetchable PDF.
- Added `--download-pdfs`: downloads arXiv PDFs (Semantic Scholar hits have no fetchable PDF) and records the local path in `PaperInfo.pdf_path`

### Recent Improvements (2025)
- Added web scraping capability with BeautifulSoup4
- Implemented paper type detection (Full/Short, posters excluded)
- Enhanced session name capture from HTML
- Added author list cleaning to remove double commas
- Integrated comprehensive logging with statistics
- Improved error handling and rate limiting
- **Fixed critical bug**: Sample papers no longer interfere with user data
- **Fixed persistence bug**: Papers now properly save to disk after adding
- **Fixed encoding issues**: Proper UTF-8 handling and character replacement in web scraping
- **Added incremental saving**: Progress saved every 10 papers during updates to prevent data loss
- **Improved progress tracking**: Shows counters and only searches unfound papers for efficiency