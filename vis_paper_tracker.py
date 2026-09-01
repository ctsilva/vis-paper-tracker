#!/usr/bin/env python3
"""
VIS Paper Tracker

A tool for tracking the online availability of IEEE VIS conference papers across multiple academic sources.
Defaults to VIS 2026; any conference year can be selected with --year.

Main Features:
- Automatic web scraping from the IEEE VIS website for the selected year
- Searches papers across multiple academic sources (arXiv, Semantic Scholar)
- Paper type classification (Full Paper, Short Paper - posters excluded)
- Session tracking and author list cleaning
- Tracks first discovery date and last checked date for each paper
- Stores paper abstracts when found
- Exports data in both JSON and CSV formats for analysis
- Supports incremental updates to avoid re-searching already found papers
- Optional detailed logging with statistics

Usage:
    python3 vis_paper_tracker.py --scrape --add-papers vis2026_papers.json --update --report

Authors: Claudio Silva & Claude
License: MIT License
Version: 1.2.0 (September 2026)
Date: 2026
"""

import json
import csv
import time
import requests
from datetime import datetime, date
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, asdict
from pathlib import Path
import argparse
import logging
from urllib.parse import quote_plus, urlparse
import re
from bs4 import BeautifulSoup
import html

# Default conference year to track (override with --year)
DEFAULT_YEAR = 2026

# Search sources that can be queried, in the order they are tried (--sources)
ALL_SOURCES = ['arxiv', 'semantic_scholar']

# Sources used by default. Semantic Scholar's unauthenticated API is throttled
# hard enough that it dominates the runtime while adding few finds, so it is
# opt-in: --sources arxiv,semantic_scholar
DEFAULT_SOURCES = ['arxiv']

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

@dataclass
class PaperInfo:
    """
    Data structure for tracking paper information and availability status.

    Attributes:
        title: Full paper title as it appears in the conference
        authors: Comma-separated list of author names
        session: Conference session name (e.g., "Best Papers", "Visual Design")
        award: Award designation if any (e.g., "Best Paper", "Honorable Mention")
        paper_type: Type of paper ("full", "short", "unknown" - posters are excluded from tracking)
        venue: Publication venue tag shown next to the title, if any (e.g. "TVCG", "CG&A")
        location: Presentation location or mode listed by the conference (e.g. "Boston")
        first_found_date: ISO date string when paper was first found online
        last_checked_date: ISO date string of most recent availability check
        urls: List of URLs where the paper has been found
        abstract: Paper abstract text (longest version if found from multiple sources)
        pdf_path: Path to the downloaded PDF, relative to the project, if one was fetched
        source_type: Comma-separated list of sources where found (arxiv, semantic_scholar)
        status: Current availability status ("not_found", "found", "error")
    """
    title: str
    authors: str
    session: str = ""
    award: str = ""
    paper_type: str = ""  # full, short, unknown (posters excluded)
    venue: str = ""  # TVCG, CG&A, or "" for conference-only papers
    location: str = ""  # presentation site or mode, when listed
    first_found_date: Optional[str] = None
    last_checked_date: Optional[str] = None
    urls: List[str] = None
    abstract: str = ""
    pdf_path: str = ""  # local PDF once downloaded with --download-pdfs
    source_type: str = ""  # arxiv, semantic_scholar, etc.
    status: str = "not_found"  # not_found, found, error
    
    def __post_init__(self):
        """Initialize default values after dataclass construction."""
        if self.urls is None:
            self.urls = []

class PaperSearcher:
    """
    Main class for searching and tracking paper availability across academic sources.

    This class manages the complete lifecycle of paper tracking:
    - Loading existing tracking data
    - Searching for papers across multiple academic databases
    - Persisting results with timestamps
    - Generating reports on availability status

    Attributes:
        year: IEEE VIS conference year being tracked
        sources: Search sources to query, in priority order
        data_dir: Directory path for storing tracking data
        index_file: Path to JSON index file
        csv_file: Path to CSV export file
        papers: Dictionary mapping paper titles to PaperInfo objects
        request_delay: Seconds to wait between API requests (rate limiting)
    """

    def __init__(self, data_dir: str = "paper_tracking_data", log_file: Optional[str] = None,
                 year: int = DEFAULT_YEAR, sources: Optional[List[str]] = None):
        """
        Initialize the PaperSearcher with a data directory.

        Args:
            data_dir: Directory path for storing tracking data (default: "paper_tracking_data")
            log_file: Optional log file path for detailed logging
            year: IEEE VIS conference year to track (default: DEFAULT_YEAR)
            sources: Search sources to query, in priority order (default: DEFAULT_SOURCES)
        """
        self.year = year
        self.sources = sources or list(DEFAULT_SOURCES)
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(exist_ok=True)
        self.index_file = self.data_dir / "paper_index.json"
        self.csv_file = self.data_dir / "paper_availability.csv"
        self.log_file = log_file
        self.papers = self.load_existing_data()

        # Set up file logging if specified
        if self.log_file:
            file_handler = logging.FileHandler(self.log_file)
            file_handler.setLevel(logging.DEBUG)
            formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
            logger.info(f"Logging to file: {self.log_file}")
        
        # Search endpoints and patterns
        self.search_configs = {
            'arxiv': {
                'url': 'http://export.arxiv.org/api/query',
                'params_template': {'search_query': 'all:"{title}"', 'max_results': 5}
            },
            'google_scholar': {
                'url': 'https://scholar.google.com/scholar',
                'params_template': {'q': '"{title}"', 'hl': 'en'}
            }
        }
        
        # Rate limiting. arXiv asks for one request every 3 seconds and answers
        # with HTTP 429 when that is exceeded, so each host gets its own spacing.
        self.request_delay = 1.5  # default seconds between requests to one host
        # Semantic Scholar's unauthenticated pool is shared across all callers and
        # answers 429 readily, so it gets the same conservative spacing as arXiv.
        self.host_delays = {
            'export.arxiv.org': 5.0,
            'arxiv.org': 5.0,
            'api.semanticscholar.org': 3.0,
        }
        # arXiv asks API clients to identify themselves
        self.api_headers = {
            'User-Agent': f'VISPaperTracker/1.2 (+https://github.com/; VIS{year} paper availability)'
        }
        self.last_request_time = {}  # host -> monotonic timestamp of last request
        self.max_retries = 4  # retries per request when rate limited or on server errors
        
    def load_existing_data(self) -> Dict[str, PaperInfo]:
        """
        Load existing paper tracking data from JSON index file.

        Returns:
            Dictionary mapping paper titles to PaperInfo objects.
            Returns empty dict if file doesn't exist or loading fails.
        """
        if self.index_file.exists():
            try:
                with open(self.index_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    # Reconstruct PaperInfo objects from stored JSON data
                    return {title: PaperInfo(**info) for title, info in data.items()}
            except Exception as e:
                logger.error(f"Error loading existing data: {e}")
                return {}
        return {}
    
    def save_data(self) -> None:
        """
        Save paper tracking data to both JSON and CSV files.

        The JSON file preserves full data structure for the tracker,
        while the CSV file enables easy analysis in spreadsheet tools.
        """
        # Save to JSON for persistent storage
        json_data = {title: asdict(paper) for title, paper in self.papers.items()}
        with open(self.index_file, 'w', encoding='utf-8') as f:
            json.dump(json_data, f, indent=2, ensure_ascii=False)

        # Save to CSV for easy analysis in Excel/pandas
        with open(self.csv_file, 'w', newline='', encoding='utf-8') as f:
            if self.papers:
                fieldnames = list(asdict(next(iter(self.papers.values()))).keys())
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for paper in self.papers.values():
                    row = asdict(paper)
                    # Convert URL list to semicolon-separated string for CSV
                    row['urls'] = '; '.join(row['urls'])
                    writer.writerow(row)

    def papers_list_url(self, year: Optional[int] = None) -> str:
        """
        Build the URL of the accepted-papers page for a conference year.

        Args:
            year: Conference year (defaults to the tracker's year)

        Returns:
            URL string for the papers list page.
        """
        return f"https://ieeevis.org/year/{year or self.year}/info/program/papers_list/"

    def fetch_papers_page(self, year: Optional[int] = None) -> Optional[str]:
        """
        Fetch the IEEE VIS accepted-papers page for a given year.

        Args:
            year: Conference year (defaults to the tracker's year)

        Returns:
            HTML content of the page, or None if fetch fails.
        """
        year = year or self.year
        url = self.papers_list_url(year)
        try:
            logger.info(f"Fetching VIS {year} papers from {url}")
            response = requests.get(url, timeout=30, headers={
                'User-Agent': f'Mozilla/5.0 (compatible; VISPaperTracker/1.2; +VIS{year})',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Charset': 'utf-8'
            })
            response.raise_for_status()

            # Force UTF-8 encoding and handle common encoding issues
            response.encoding = 'utf-8'
            html_content = response.text

            # Fix common HTML entity encoding issues
            html_content = html_content.replace('\xe2\x80\x9c', '"')  # Left double quote
            html_content = html_content.replace('\xe2\x80\x9d', '"')  # Right double quote
            html_content = html_content.replace('\xe2\x80\x99', "'")  # Right single quote
            html_content = html_content.replace('\xe2\x80\x93', '\u2013')  # En dash
            html_content = html_content.replace('\xe2\x80\x94', '\u2014')  # Em dash

            return html_content
        except Exception as e:
            logger.error(f"Failed to fetch VIS {year} papers page: {e}")
            return None

    def clean_author_list(self, authors: str) -> str:
        """
        Clean up author list by removing HTML entities, fixing punctuation, and normalizing separators.

        Args:
            authors: Raw author string from HTML

        Returns:
            Cleaned author string
        """
        # Decode HTML entities
        authors = html.unescape(authors).strip()

        # Remove trailing punctuation
        authors = re.sub(r'[,;.]$', '', authors)

        # Fix double commas and extra spaces
        authors = re.sub(r',\s*,', ',', authors)
        authors = re.sub(r'\s+', ' ', authors)

        # Normalize separators
        authors = authors.replace(' & ', ', ').replace(' and ', ', ')

        # Remove any remaining double commas after normalization
        authors = re.sub(r',\s*,', ',', authors)

        return authors.strip()

    def clean_existing_authors(self) -> int:
        """
        Clean author lists in all existing papers to fix double commas and formatting issues.

        Returns:
            Number of papers that had their author lists cleaned
        """
        cleaned_count = 0
        for paper in self.papers.values():
            original_authors = paper.authors
            cleaned_authors = self.clean_author_list(paper.authors)
            if original_authors != cleaned_authors:
                paper.authors = cleaned_authors
                cleaned_count += 1
                logger.debug(f"Cleaned authors for '{paper.title[:50]}...': '{original_authors}' -> '{cleaned_authors}'")

        if cleaned_count > 0:
            logger.info(f"Cleaned author lists for {cleaned_count} papers")
            self.save_data()  # Save the cleaned data

        return cleaned_count

    def determine_award(self, heading: str) -> str:
        """
        Extract an award designation from a heading, if present.

        Args:
            heading: Section or session heading text

        Returns:
            "Best Paper", "Honorable Mention", or "" when no award is mentioned.
        """
        if "Best Paper" in heading:
            return "Best Paper"
        if "Honorable Mention" in heading:
            return "Honorable Mention"
        return ""

    def determine_paper_type(self, session_name: str, title: str) -> str:
        """
        Determine paper type based on session name and title patterns.

        Args:
            session_name: Name of the conference session
            title: Paper title (currently unused but kept for future enhancement)

        Returns:
            Paper type string: "short", "full", "poster", "workshop", "tutorial", or "unknown"
            Note: Posters are filtered out during scraping and not tracked
        """
        session_lower = session_name.lower()
        # title_lower kept for potential future use in classification

        if "short" in session_lower:
            return "short"
        elif "poster" in session_lower:
            return "poster"
        elif "workshop" in session_lower:
            return "workshop"
        elif "tutorial" in session_lower:
            return "tutorial"
        elif "panel" in session_lower:
            return "panel"
        else:
            return "full"

    def scrape_papers(self, year: Optional[int] = None) -> List[PaperInfo]:
        """
        Scrape papers directly from the IEEE VIS website for a given year.

        The page groups papers under an "Accepted Full Papers" / "Accepted Short
        Papers" heading, with one <h2> per session and one <p> per paper of the
        form: <strong>Title<span> (TVCG)</span></strong><br>Authors<span> - Site</span>

        Args:
            year: Conference year (defaults to the tracker's year)

        Returns:
            List of PaperInfo objects scraped from the website.
        """
        year = year or self.year
        html_content = self.fetch_papers_page(year)
        if not html_content:
            return []

        return self.parse_papers_html(html_content, year)

    def parse_papers_html(self, html_content: str, year: Optional[int] = None) -> List[PaperInfo]:
        """
        Parse the accepted-papers HTML into PaperInfo objects.

        Kept separate from fetching so the parser can be exercised on saved HTML.

        Args:
            html_content: Raw HTML of the accepted-papers page
            year: Conference year used only for logging

        Returns:
            List of unique PaperInfo objects.
        """
        year = year or self.year
        papers = []
        soup = BeautifulSoup(html_content, 'html.parser')

        # Remove script and style elements
        for script in soup(["script", "style"]):
            script.decompose()

        # Only the main article carries papers; the nav/footer must be ignored
        content = soup.find('article') or soup.find('main') or soup

        current_category = ""   # from the h1 ("Accepted Full Papers", ...)
        current_session = ""    # from the h2 (session title)
        current_award = ""

        for elem in content.find_all(['h1', 'h2', 'h3', 'h4', 'p']):
            text = elem.get_text(" ", strip=True)

            if elem.name == 'h1':
                current_category = text
                current_session = ""
                current_award = self.determine_award(text)
                continue

            if elem.name in ('h2', 'h3', 'h4'):
                current_session = text
                current_award = self.determine_award(text) or self.determine_award(current_category)
                continue

            strong_tag = elem.find('strong')
            if not strong_tag:
                continue

            # A trailing "(TVCG)" / "(CG&A)" tag lives inside the <strong>
            venue = ""
            venue_span = strong_tag.find('span')
            if venue_span:
                venue = venue_span.get_text(strip=True).strip('() ')
                venue_span.extract()

            raw_title = strong_tag.get_text(strip=True)
            strong_tag.extract()

            # A trailing span after the authors carries the presentation site
            location = ""
            location_span = elem.find('span')
            if location_span:
                location = location_span.get_text(strip=True).lstrip('\u00b7-\u2013\u2014 ').strip()
                location_span.extract()

            # Whatever text remains in the paragraph is the author list
            raw_authors = elem.get_text(" ", strip=True)
            raw_authors = re.sub(r'^by\s+', '', raw_authors, flags=re.IGNORECASE).strip()

            title = html.unescape(raw_title).strip()
            title = re.sub(r'^["\'\u201c\u201d]|["\'\u201c\u201d]$', '', title)  # Remove wrapping quotes

            # Awards are sometimes bracketed in the title itself
            award = current_award
            for marker, label in (("[Honorable Mention]", "Honorable Mention"),
                                  ("[Best Paper]", "Best Paper")):
                if marker in title:
                    award = label
                    title = title.replace(marker, "").strip()

            authors = self.clean_author_list(html.unescape(raw_authors))

            paper_type = self.determine_paper_type(f"{current_category} {current_session}", title)

            # Skip posters - we only track full and short papers
            if paper_type == "poster":
                logger.debug(f"Skipping poster: {title[:50]}...")
                continue

            # Validate this looks like a real paper
            if not (len(title) > 10 and len(authors) > 3 and len(title.split()) >= 3):
                logger.debug(f"Skipping non-paper entry: {title[:50]}...")
                continue

            logger.debug(f"Found paper: {title[:50]}... in session: {current_session}")

            papers.append(PaperInfo(
                title=title,
                authors=authors,
                session=current_session or current_category,
                award=award,
                paper_type=paper_type,
                venue=venue,
                location=location,
                last_checked_date=str(date.today())
            ))

        # Remove duplicates based on title similarity
        unique_papers = []
        for paper in papers:
            is_duplicate = False
            for existing in unique_papers:
                if self.titles_match(paper.title, existing.title, threshold=0.8):
                    is_duplicate = True
                    break
            if not is_duplicate:
                unique_papers.append(paper)

        logger.info(f"Scraped {len(unique_papers)} unique papers from the VIS {year} website")

        # Log summary by paper type and session
        type_counts = {}
        session_counts = {}
        for paper in unique_papers:
            type_counts[paper.paper_type] = type_counts.get(paper.paper_type, 0) + 1
            session_counts[paper.session] = session_counts.get(paper.session, 0) + 1

        logger.info(f"Paper types: {type_counts}")
        logger.info(f"Found {len(session_counts)} sessions")

        return unique_papers

    def save_scraped_papers_to_json(self, papers: List[PaperInfo], filename: Optional[str] = None) -> None:
        """
        Save scraped papers to JSON file.

        Args:
            papers: List of PaperInfo objects to save
            filename: Output filename (default: vis<year>_papers.json)
        """
        filename = filename or f"vis{self.year}_papers.json"
        papers_data = [asdict(paper) for paper in papers]

        # Remove tracking fields that aren't needed in the input file
        for paper_data in papers_data:
            paper_data.pop('first_found_date', None)
            paper_data.pop('last_checked_date', None)
            paper_data.pop('urls', None)
            paper_data.pop('abstract', None)
            paper_data.pop('source_type', None)
            paper_data.pop('status', None)

        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(papers_data, f, indent=2, ensure_ascii=False)

        logger.info(f"Saved {len(papers)} papers to {filename}")

    def load_papers_from_file(self, filepath: str) -> List[PaperInfo]:
        """
        Load papers from a file (JSON or TXT format).

        Args:
            filepath: Path to the file containing paper information.
                     JSON files should contain a list of paper dictionaries.
                     TXT files should have one paper per line as "Title by Authors".

        Returns:
            List of PaperInfo objects loaded from the file.
        """
        papers = []
        file_path = Path(filepath)
        
        if file_path.suffix.lower() == '.json':
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                for item in data:
                    papers.append(PaperInfo(**item))
        else:
            # Assume text format: one paper per line as "Title by Authors"
            with open(file_path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line and ' by ' in line:
                        parts = line.split(' by ', 1)
                        if len(parts) == 2:
                            papers.append(PaperInfo(
                                title=parts[0].strip(),
                                authors=parts[1].strip(),
                                last_checked_date=str(date.today())
                            ))
        
        return papers
    
    def throttled_get(self, url: str, params: Dict, timeout: int = 15) -> requests.Response:
        """
        Issue a GET request with per-host spacing and backoff on rate limiting.

        Waits out the host's minimum request interval, then retries HTTP 429 and
        5xx responses with exponential backoff, honouring Retry-After when the
        server sends it.

        Args:
            url: Request URL
            params: Query parameters
            timeout: Per-request timeout in seconds

        Returns:
            The successful Response object.

        Raises:
            requests.RequestException: If every attempt fails.
        """
        host = urlparse(url).netloc
        min_interval = self.host_delays.get(host, self.request_delay)
        backoff = min_interval * 2

        last_error = None
        for attempt in range(self.max_retries + 1):
            # Respect the minimum spacing between requests to this host
            elapsed = time.monotonic() - self.last_request_time.get(host, 0.0)
            if elapsed < min_interval:
                time.sleep(min_interval - elapsed)

            try:
                self.last_request_time[host] = time.monotonic()
                response = requests.get(url, params=params, timeout=timeout,
                                        headers=self.api_headers)

                if response.status_code == 429 or response.status_code >= 500:
                    last_error = requests.HTTPError(
                        f"{response.status_code} from {host}", response=response)
                    if attempt == self.max_retries:
                        break
                    # Prefer the server's own Retry-After hint when present
                    retry_after = response.headers.get('Retry-After')
                    wait = backoff
                    if retry_after:
                        try:
                            wait = max(wait, float(retry_after))
                        except ValueError:
                            pass
                    logger.warning(
                        f"{host} returned {response.status_code}; waiting {wait:.0f}s "
                        f"before retry {attempt + 1}/{self.max_retries}")
                    time.sleep(wait)
                    backoff *= 2
                    continue

                response.raise_for_status()
                return response

            except requests.RequestException as e:
                last_error = e
                if attempt == self.max_retries:
                    break
                logger.warning(f"Request to {host} failed ({e}); retrying in {backoff:.0f}s")
                time.sleep(backoff)
                backoff *= 2

        raise last_error

    def search_arxiv(self, title: str) -> Tuple[bool, str, str, bool]:
        """
        Search for a paper on arXiv using its title.

        Args:
            title: The paper title to search for

        Returns:
            Tuple of (found, url, abstract, errored) where:
            - found: Boolean indicating if paper was found
            - url: arXiv URL if found, empty string otherwise
            - abstract: Paper abstract if found, empty string otherwise
            - errored: True if the search could not be completed (so "not found"
              is unknown rather than negative)
        """
        try:
            # Clean up title for better search - remove special characters
            clean_title = re.sub(r'[^\w\s]', ' ', title)
            # Use first 10 words to avoid overly specific searches
            search_terms = ' '.join(clean_title.split()[:10])

            params = {
                'search_query': f'ti:"{search_terms}" OR all:"{title}"',
                'max_results': 5
            }

            response = self.throttled_get(
                'https://export.arxiv.org/api/query',
                params=params,
                timeout=15
            )
            
            # Parse XML response
            import xml.etree.ElementTree as ET
            root = ET.fromstring(response.text)
            
            # Look for entries
            entries = root.findall('.//{http://www.w3.org/2005/Atom}entry')
            
            for entry in entries:
                entry_title = entry.find('.//{http://www.w3.org/2005/Atom}title')
                entry_summary = entry.find('.//{http://www.w3.org/2005/Atom}summary')
                entry_id = entry.find('.//{http://www.w3.org/2005/Atom}id')
                
                if entry_title is not None:
                    # Simple title matching (could be improved)
                    if self.titles_match(title, entry_title.text):
                        url = entry_id.text if entry_id is not None else ""
                        abstract = entry_summary.text.strip() if entry_summary is not None else ""
                        return True, url, abstract, False

            return False, "", "", False

        except Exception as e:
            logger.error(f"Error searching arXiv for '{title}': {e}")
            return False, "", "", True
    
    def titles_match(self, title1: str, title2: str, threshold: float = 0.7) -> bool:
        """
        Check if two titles match using fuzzy string similarity.

        Args:
            title1: First title to compare
            title2: Second title to compare
            threshold: Minimum similarity ratio (0.0 to 1.0) to consider a match

        Returns:
            True if the titles match above the threshold, False otherwise
        """
        # Normalize titles by removing punctuation and converting to lowercase
        t1 = re.sub(r'[^\w\s]', '', title1.lower())
        t2 = re.sub(r'[^\w\s]', '', title2.lower())
        
        # Simple word overlap ratio
        words1 = set(t1.split())
        words2 = set(t2.split())
        
        if not words1 or not words2:
            return False
        
        intersection = len(words1.intersection(words2))
        union = len(words1.union(words2))
        
        return intersection / union >= threshold
    
    def search_semantic_scholar(self, title: str, authors: str = "") -> Tuple[bool, str, str, bool]:
        """
        Search for a paper on Semantic Scholar using title and optional authors.

        Args:
            title: The paper title to search for
            authors: Comma-separated author names to improve search accuracy

        Returns:
            Tuple of (found, url, abstract, errored) where:
            - found: Boolean indicating if paper was found
            - url: Semantic Scholar URL if found, empty string otherwise
            - abstract: Paper abstract (truncated to 1000 chars) if found, empty otherwise
            - errored: True if the search could not be completed
        """
        try:
            # Clean up title by removing special characters
            clean_title = re.sub(r'[^\w\s]', ' ', title)

            # Use Semantic Scholar API
            search_query = clean_title
            if authors:
                # Extract first author's last name
                first_author = authors.split(',')[0].split('&')[0].strip()
                author_parts = first_author.split()
                if author_parts:
                    search_query += f" {author_parts[-1]}"

            params = {
                'query': search_query,
                'fields': 'title,abstract,url,paperId',
                'limit': 5
            }

            response = self.throttled_get(
                'https://api.semanticscholar.org/graph/v1/paper/search',
                params=params,
                timeout=15
            )

            data = response.json()
            papers = data.get('data', [])

            for paper_data in papers:
                if self.titles_match(title, paper_data.get('title', '')):
                    url = f"https://www.semanticscholar.org/paper/{paper_data.get('paperId', '')}"
                    abstract = paper_data.get('abstract', '')
                    return True, url, abstract[:1000] if abstract else "", False

            return False, "", "", False

        except Exception as e:
            logger.error(f"Error searching Semantic Scholar for '{title}': {e}")
            return False, "", "", True

    def search_paper_online(self, paper: PaperInfo) -> PaperInfo:
        """
        Search for a paper across multiple academic sources.

        Searches are performed in priority order over self.sources (arXiv first,
        then Semantic Scholar, unless narrowed with --sources).
        Updates the paper's status, URLs, abstract, and timestamps based on findings.

        Args:
            paper: PaperInfo object to search for

        Returns:
            Updated PaperInfo object with search results
        """
        today = str(date.today())
        paper.last_checked_date = today
        was_found = paper.status == "found"
        search_errors = 0

        # Try search sources in priority order, lazily: a hit on arXiv means the
        # Semantic Scholar request is never made.
        searchers = {
            'arxiv': lambda: self.search_arxiv(paper.title),
            'semantic_scholar': lambda: self.search_semantic_scholar(paper.title, paper.authors),
        }
        sources = [(name, searchers[name]) for name in self.sources]

        for source_name, search in sources:
            found, url, abstract, errored = search()
            if errored:
                search_errors += 1

            if found:
                if not was_found:
                    paper.first_found_date = today
                    logger.info(f"Found new paper on {source_name}: {paper.title[:60]}...")

                paper.status = "found"
                if not paper.source_type:
                    paper.source_type = source_name
                else:
                    paper.source_type = f"{paper.source_type},{source_name}"

                if url and url not in paper.urls:
                    paper.urls.append(url)
                if abstract and len(paper.abstract) < len(abstract):
                    paper.abstract = abstract

                # If we found it on arXiv, that's usually the best source, so stop
                if source_name == 'arxiv':
                    break

        if paper.status != "found":
            if search_errors:
                # A source that never answered makes "not found" unreliable, so mark
                # the paper for another attempt instead of recording it as missing.
                paper.status = "error"
                logger.warning(f"Search incomplete ({search_errors} source(s) failed): "
                               f"{paper.title[:60]}...")
            else:
                paper.status = "not_found"
                logger.debug(f"Paper not found: {paper.title[:60]}...")

        return paper
    
    def update_all_papers(self) -> None:
        """
        Update availability status for all tracked papers.

        Iterates through all papers, searches for each one online,
        and saves results after all searches complete.
        Includes rate limiting to avoid overwhelming APIs.
        """
        logger.info(f"Checking {len(self.papers)} papers for availability "
                    f"using: {', '.join(self.sources)}")

        papers_to_check = [(title, paper) for title, paper in self.papers.items()
                           if paper.status in ("not_found", "error")]
        total_papers = len(papers_to_check)

        for i, (title, paper) in enumerate(papers_to_check, 1):
            # Log progress with truncated title for readability
            logger.info(f"Checking ({i}/{total_papers}): {title[:50]}...")
            updated_paper = self.search_paper_online(paper)
            self.papers[title] = updated_paper

            # Save progress every 10 papers to avoid losing work
            if i % 10 == 0 or i == total_papers:
                self.save_data()
                logger.debug(f"Progress saved after {i} papers")

            # Rate limiting is handled per host inside throttled_get()

        errored = sum(1 for _, paper in papers_to_check if paper.status == "error")
        if errored:
            logger.warning(f"{errored} papers could not be checked (search errors); "
                           f"re-run --update to retry them")
        logger.info("Update complete!")
    
    def add_papers_from_list(self, paper_list: List[Dict]) -> None:
        """
        Add papers from a list of dictionaries to the tracking index.

        Only adds papers that aren't already being tracked.

        Args:
            paper_list: List of dictionaries with paper information.
                       Each dict should have at minimum 'title' and 'authors' keys.
        """
        added_count = 0
        for paper_data in paper_list:
            title = paper_data['title']
            # Skip if already tracking this paper
            if title not in self.papers:
                self.papers[title] = PaperInfo(**paper_data)
                logger.info(f"Added new paper: {title}")
                added_count += 1

        # Save data to disk if any papers were added
        if added_count > 0:
            self.save_data()
    
    def arxiv_pdf_url(self, urls: List[str]) -> str:
        """
        Find an arXiv PDF URL among a paper's recorded URLs.

        arXiv abstract pages map directly onto the PDF for the same identifier,
        so an /abs/ link is enough to locate the file.

        Args:
            urls: URLs recorded for a paper

        Returns:
            PDF URL, or "" when the paper has no arXiv link.
        """
        for url in urls:
            match = re.search(r'arxiv\.org/(?:abs|pdf)/([^/?#]+)', url)
            if match:
                arxiv_id = match.group(1).removesuffix('.pdf')
                return f"https://arxiv.org/pdf/{arxiv_id}"
        return ""

    def pdf_filename(self, paper: PaperInfo, pdf_url: str) -> str:
        """
        Build a readable, filesystem-safe filename for a paper's PDF.

        Args:
            paper: The paper being downloaded
            pdf_url: The arXiv PDF URL, used for its identifier

        Returns:
            Filename of the form "Paper_Title_2607.28694v1.pdf".
        """
        safe_title = re.sub(r'[^\w\s-]', '', paper.title).strip()
        safe_title = re.sub(r'\s+', '_', safe_title)[:100].rstrip('_')
        arxiv_id = pdf_url.rsplit('/', 1)[-1]
        return f"{safe_title}_{arxiv_id}.pdf"

    def download_pdfs(self, pdf_dir: Optional[str] = None) -> Dict[str, int]:
        """
        Download PDFs for papers that were found on arXiv.

        Only arXiv hits are downloadable: Semantic Scholar links point at
        publisher landing pages, which are often paywalled and have no
        predictable PDF location. Papers whose PDF is already on disk are
        skipped, so the command can be re-run after each --update.

        Args:
            pdf_dir: Destination directory (default: paper_pdfs_<year>)

        Returns:
            Dictionary with downloaded/skipped/unavailable/failed counts.
        """
        pdf_path = Path(pdf_dir or f"paper_pdfs_{self.year}")
        pdf_path.mkdir(exist_ok=True)

        found_papers = [p for p in self.papers.values() if p.status == "found"]
        counts = {'downloaded': 0, 'skipped': 0, 'unavailable': 0, 'failed': 0}

        logger.info(f"Downloading PDFs for {len(found_papers)} found papers into {pdf_path}/")

        for paper in found_papers:
            pdf_url = self.arxiv_pdf_url(paper.urls)
            if not pdf_url:
                # Found on Semantic Scholar only - no reliable PDF to fetch
                counts['unavailable'] += 1
                continue

            destination = pdf_path / self.pdf_filename(paper, pdf_url)
            if destination.exists() and destination.stat().st_size > 0:
                paper.pdf_path = str(destination)
                counts['skipped'] += 1
                continue

            try:
                response = self.throttled_get(pdf_url, params={}, timeout=60)
                if not response.content.startswith(b'%PDF'):
                    logger.warning(f"Not a PDF at {pdf_url} for: {paper.title[:60]}...")
                    counts['failed'] += 1
                    continue

                destination.write_bytes(response.content)
                paper.pdf_path = str(destination)
                counts['downloaded'] += 1
                logger.info(f"Downloaded ({counts['downloaded']}): {destination.name}")

                # Record progress regularly so an interrupted run is not lost
                if counts['downloaded'] % 10 == 0:
                    self.save_data()

            except Exception as e:
                logger.error(f"Failed to download {pdf_url} for '{paper.title[:60]}...': {e}")
                counts['failed'] += 1

        self.save_data()
        logger.info(f"PDF download complete: {counts['downloaded']} downloaded, "
                    f"{counts['skipped']} already present, "
                    f"{counts['unavailable']} without an arXiv link, "
                    f"{counts['failed']} failed")
        return counts

    def get_availability_stats(self) -> Dict:
        """
        Calculate statistics about paper availability.

        Returns:
            Dictionary containing:
            - total_papers: Total number of papers tracked
            - found: Number of papers found online
            - not_found: Number of papers not yet found
            - found_percentage: Percentage of papers found
            - found_by_date: Dict mapping dates to number of papers found on each date
        """
        total = len(self.papers)
        found = sum(1 for p in self.papers.values() if p.status == "found")
        not_found = total - found

        # Aggregate papers by their discovery date
        found_by_date = {}
        for paper in self.papers.values():
            if paper.first_found_date:
                date_str = paper.first_found_date
                found_by_date[date_str] = found_by_date.get(date_str, 0) + 1
        
        # Stats by paper type
        type_stats = {}
        for paper in self.papers.values():
            paper_type = paper.paper_type or "unknown"
            if paper_type not in type_stats:
                type_stats[paper_type] = {"total": 0, "found": 0, "not_found": 0}
            type_stats[paper_type]["total"] += 1
            if paper.status == "found":
                type_stats[paper_type]["found"] += 1
            else:
                type_stats[paper_type]["not_found"] += 1

        # Stats by session
        session_stats = {}
        for paper in self.papers.values():
            session = paper.session or "unknown"
            if session not in session_stats:
                session_stats[session] = {"total": 0, "found": 0, "not_found": 0}
            session_stats[session]["total"] += 1
            if paper.status == "found":
                session_stats[session]["found"] += 1
            else:
                session_stats[session]["not_found"] += 1

        # Source statistics
        source_stats = {}
        for paper in self.papers.values():
            if paper.status == "found" and paper.source_type:
                sources = paper.source_type.split(',')
                for source in sources:
                    source = source.strip()
                    source_stats[source] = source_stats.get(source, 0) + 1

        return {
            'total_papers': total,
            'found': found,
            'not_found': not_found,
            'found_percentage': (found / total * 100) if total > 0 else 0,
            'found_by_date': found_by_date,
            'type_stats': type_stats,
            'session_stats': session_stats,
            'source_stats': source_stats
        }

    def write_status_log(self, action: str, details: str = "") -> None:
        """
        Write a status entry to log file if logging is enabled.

        Args:
            action: Action being performed
            details: Additional details about the action
        """
        if self.log_file:
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            with open(self.log_file, 'a', encoding='utf-8') as f:
                f.write(f"{timestamp} - {action}")
                if details:
                    f.write(f" - {details}")
                f.write("\n")
    
    def generate_report(self) -> str:
        """
        Generate a comprehensive text report of paper availability status.

        Returns:
            Formatted string report with summary statistics,
            discovery timeline, and recent paper details with abstracts.
        """
        stats = self.get_availability_stats()

        report = f"""
IEEE VIS {self.year} Paper Availability Report
Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
========================================

SUMMARY
-------
- Total papers tracked: {stats['total_papers']}
- Papers found online: {stats['found']}
- Papers not yet available: {stats['not_found']}
- Availability rate: {stats['found_percentage']:.1f}%

PAPERS FOUND BY DATE
-------------------
"""

        for date_str, count in sorted(stats['found_by_date'].items()):
            report += f"- {date_str}: {count} papers\n"

        # Add detailed statistics
        report += f"\nPAPER TYPE BREAKDOWN\n" + "="*20 + "\n"
        for paper_type, counts in stats['type_stats'].items():
            report += f"- {paper_type}: {counts['found']}/{counts['total']} found ({counts['found']/counts['total']*100:.1f}%)\n"

        report += f"\nSOURCE BREAKDOWN\n" + "="*16 + "\n"
        for source, count in stats['source_stats'].items():
            report += f"- {source}: {count} papers\n"

        report += "\nRECENTLY FOUND PAPERS (with abstracts)\n" + "="*40 + "\n"
        # Filter for found papers and sort by discovery date (newest first)
        recent_papers = [
            (title, paper) for title, paper in self.papers.items()
            if paper.status == "found"
        ]
        recent_papers.sort(key=lambda x: x[1].first_found_date or "1900-01-01", reverse=True)

        # Display up to 15 most recently found papers with details
        for i, (title, paper) in enumerate(recent_papers[:15], 1):
            report += f"\n{i}. {title}\n"
            # Truncate long author lists for readability
            report += f"   Authors: {paper.authors[:80]}...\n" if len(paper.authors) > 80 else f"   Authors: {paper.authors}\n"
            report += f"   Type: {paper.paper_type or 'unknown'} | Session: {(paper.session or 'unknown')[:40]}...\n"
            report += f"   Found: {paper.first_found_date} on {paper.source_type}\n"
            if paper.abstract:
                # Summarize abstract to approximately 2-3 lines (50 words)
                abstract_words = paper.abstract.split()
                if len(abstract_words) > 50:
                    abstract_summary = ' '.join(abstract_words[:50]) + '...'
                else:
                    abstract_summary = paper.abstract
                report += f"   Abstract: {abstract_summary}\n"
            if paper.urls:
                report += f"   URL: {paper.urls[0]}\n"

        # List papers that haven't been found yet (if not too many)
        not_found = [(title, paper) for title, paper in self.papers.items() if paper.status == "not_found"]
        if not_found and len(not_found) <= 20:
            report += "\nPAPERS NOT YET FOUND\n" + "="*20 + "\n"
            for title, paper in not_found[:20]:
                # Truncate long titles for readability
                title_display = title[:80] + "..." if len(title) > 80 else title
                paper_type = paper.paper_type or "unknown"
                session = (paper.session or "unknown")[:30] + "..." if len(paper.session or "") > 30 else (paper.session or "unknown")
                report += f"- {title_display} [{paper_type}] ({session})\n"

        return report

def main() -> None:
    """
    Main entry point for the IEEE VIS paper tracker.

    Parses command line arguments and executes requested operations:
    - --year: Conference year to track (default: DEFAULT_YEAR)
    - --scrape: Scrape the accepted-papers page for that year
    - --add-papers: Load papers from a file
    - --update: Search for all tracked papers online
    - --report: Generate and display availability report
    - --data-dir: Specify custom data directory
    """
    parser = argparse.ArgumentParser(description='Track IEEE VIS paper availability')
    parser.add_argument('--year', type=int, default=DEFAULT_YEAR,
                        help=f'IEEE VIS conference year to track (default: {DEFAULT_YEAR})')
    parser.add_argument('--update', action='store_true', help='Update all papers')
    parser.add_argument('--report', action='store_true', help='Generate status report')
    parser.add_argument('--add-papers', type=str, help='Add papers from file (JSON or TXT)')
    parser.add_argument('--scrape', action='store_true', help='Scrape papers from the VIS website and save to JSON')
    parser.add_argument('--output', type=str, help='Output filename for scraped papers (default: vis<year>_papers.json)')
    parser.add_argument('--data-dir', type=str, help='Data directory (default: paper_tracking_data_<year>)')
    parser.add_argument('--log-file', type=str, help='Log file for detailed status logging')
    parser.add_argument('--debug', action='store_true', help='Enable debug logging')
    parser.add_argument('--clean-authors', action='store_true', help='Clean author lists in existing data to fix formatting issues')
    parser.add_argument('--sources', type=str, default=','.join(DEFAULT_SOURCES),
                        help=f'Comma-separated search sources in priority order '
                             f'(default: {",".join(DEFAULT_SOURCES)}). Semantic Scholar is opt-in '
                             f'because its unauthenticated API rate-limits heavily: '
                             f'--sources arxiv,semantic_scholar')
    parser.add_argument('--download-pdfs', action='store_true',
                        help='Download PDFs for papers found on arXiv')
    parser.add_argument('--pdf-dir', type=str,
                        help='Directory for downloaded PDFs (default: paper_pdfs_<year>)')

    args = parser.parse_args()

    # Set debug logging if requested
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    # Each year gets its own tracking database. 2025 keeps the original
    # directory name so existing data stays where it is.
    data_dir = args.data_dir or ('paper_tracking_data' if args.year == 2025
                                 else f'paper_tracking_data_{args.year}')
    output_file = args.output or f'vis{args.year}_papers.json'

    sources = [s.strip() for s in args.sources.split(',') if s.strip()]
    unknown = [s for s in sources if s not in ALL_SOURCES]
    if unknown or not sources:
        parser.error(f"--sources must be a comma-separated subset of {','.join(ALL_SOURCES)}")

    searcher = PaperSearcher(data_dir, args.log_file, year=args.year, sources=sources)

    # Execute requested operations
    if args.scrape:
        papers = searcher.scrape_papers()
        if papers:
            searcher.save_scraped_papers_to_json(papers, output_file)
            print(f"Successfully scraped {len(papers)} papers and saved to {output_file}")
        else:
            print(f"Failed to scrape papers from the VIS {args.year} website")

    if args.add_papers:
        papers = searcher.load_papers_from_file(args.add_papers)
        searcher.add_papers_from_list([asdict(p) for p in papers])
        logger.info(f"Added {len(papers)} papers from {args.add_papers}")

    if args.update:
        searcher.update_all_papers()

    if args.clean_authors:
        cleaned_count = searcher.clean_existing_authors()
        print(f"Cleaned author lists for {cleaned_count} papers")

    if args.download_pdfs:
        counts = searcher.download_pdfs(args.pdf_dir)
        print(f"PDFs: {counts['downloaded']} downloaded, {counts['skipped']} already present, "
              f"{counts['unavailable']} without an arXiv link, {counts['failed']} failed")

    if args.report:
        print(searcher.generate_report())

    if not any([args.update, args.report, args.add_papers, args.scrape, args.clean_authors,
                args.download_pdfs]):
        print("Use --help for available options")
        print(f"Currently tracking {len(searcher.papers)} papers for VIS {args.year}")

if __name__ == "__main__":
    main()