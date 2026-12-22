#!/usr/bin/env python3
"""
Asopori Category MCQ Scraper
Crawls all pagination pages for a given Asopori category URL (e.g.
https://asopori.com/?selectedCategory=45&page=1), collects every free exam's
/read link, extracts all MCQ questions (options, answer, explanation) using
mcq_scraper.parse_asopori, and saves the combined result to a JSON file.
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

# Ensure UTF-8 output on Windows terminals
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import mcq_scraper


def build_page_url(base_url: str, page: int) -> str:
    """Return base_url with its page query parameter set to `page`."""
    parsed = urlparse(base_url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    params["page"] = [str(page)]
    new_query = urlencode(params, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def get_selected_category(url: str) -> str:
    """Extract selectedCategory query parameter if present."""
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    values = params.get("selectedCategory") or params.get("category")
    return values[0] if values else ""


def fetch_with_retry(session: requests.Session, url: str, retries: int = 3, timeout: int = 25) -> str:
    """Fetch URL text with simple exponential backoff retry."""
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, timeout=timeout)
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or "utf-8"
            return resp.text
        except requests.RequestException as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise last_err


def extract_read_links_and_pagination(html: str) -> tuple[list[str], bool, int]:
    """
    Parse an Asopori category listing page.
    Returns (read_links, has_next_page, max_page_button).
    """
    soup = BeautifulSoup(html, "html.parser")

    read_links = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "/exam/" in href and href.rstrip("/").endswith("/read"):
            norm = href.rstrip("/")
            if norm not in seen:
                seen.add(norm)
                read_links.append(norm)

    has_next = any("nextPage" in b.get("wire:click", "") for b in soup.find_all("button"))
    page_nums = []
    for b in soup.find_all("button"):
        wc = b.get("wire:click", "")
        m = re.search(r"gotoPage\((\d+)", wc)
        if m:
            page_nums.append(int(m.group(1)))

    max_page = max(page_nums) if page_nums else 1
    return read_links, has_next, max_page


def export_txt(result: dict, txt_path: str) -> int:
    """Write all collected MCQs in sequential plain-text format."""
    out_dir = os.path.dirname(txt_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    q_num = 0
    with open(txt_path, "w", encoding="utf-8") as f:
        for exam in result.get("exams", []):
            for q in exam.get("questions", []):
                q_num += 1
                if q_num > 1:
                    f.write("\n")
                f.write(f"{q_num}. {q['question']}\n")
                for opt in q.get("options", []):
                    f.write(f"{opt}\n")
                if q.get("answer"):
                    f.write(f"Ans: {q['answer']}\n")
                if q.get("explanation"):
                    f.write(f"Exp: {q['explanation']}\n")
    return q_num


def scrape_category(
    start_url: str,
    output_path: str,
    delay: float = 0.25,
    max_pages: int | None = None,
) -> dict:
    session = requests.Session()
    session.headers.update(mcq_scraper.HEADERS)

    parsed_start = urlparse(start_url)
    start_page = int(parse_qs(parsed_start.query).get("page", ["1"])[0])
    category_id = get_selected_category(start_url)

    print(f"Starting Asopori category scrape: {start_url}")
    if category_id:
        print(f"Selected Category: {category_id}")

    # Phase 1: Collect all unique /read links across all pagination pages
    all_exam_refs: list[tuple[int, str]] = []
    seen_urls: set[str] = set()
    pages_scraped = 0
    page = start_page

    while True:
        if max_pages is not None and pages_scraped >= max_pages:
            break

        page_url = build_page_url(start_url, page)
        print(f"[Page {page}] Fetching listing: {page_url}")
        try:
            html = fetch_with_retry(session, page_url)
        except Exception as exc:
            print(f"[Page {page}] Failed to fetch listing: {exc}")
            break

        read_links, has_next, max_btn = extract_read_links_and_pagination(html)
        new_count = 0
        for link in read_links:
            if link not in seen_urls:
                seen_urls.add(link)
                all_exam_refs.append((page, link))
                new_count += 1

        pages_scraped += 1
        print(f"[Page {page}] Found {len(read_links)} read link(s), {new_count} new (has_next={has_next}, max_btn={max_btn})")

        if not read_links or (not has_next and page >= max_btn):
            break

        page += 1
        if delay > 0:
            time.sleep(delay)

    print(f"\nTotal pages crawled: {pages_scraped}")
    print(f"Total unique free /read exams found: {len(all_exam_refs)}\n")

    # Phase 2: Visit each /read URL and extract all MCQ questions
    exams: list[dict] = []
    failed_exams: list[dict] = []
    total_questions = 0

    for idx, (exam_page, exam_url) in enumerate(all_exam_refs, start=1):
        print(f"[{idx}/{len(all_exam_refs)}] (Page {exam_page}) Fetching: {exam_url}")
        try:
            html = fetch_with_retry(session, exam_url)
            soup = BeautifulSoup(html, "html.parser")
            exam_data = mcq_scraper.parse_asopori(soup, exam_url)
            q_count = exam_data.get("total_questions", 0)
            if q_count > 0:
                exams.append({
                    "page": exam_page,
                    "title": exam_data["title"],
                    "url": exam_url,
                    "total_questions": q_count,
                    "questions": exam_data["questions"],
                })
                total_questions += q_count
                print(f"    -> Extracted {q_count} questions | Title: {exam_data['title']}")
            else:
                failed_exams.append({
                    "page": exam_page,
                    "url": exam_url,
                    "reason": "No questions extracted (may be empty or locked)",
                })
                print("    -> [WARN] 0 questions extracted")
        except Exception as exc:
            failed_exams.append({
                "page": exam_page,
                "url": exam_url,
                "reason": str(exc),
            })
            print(f"    -> [ERROR] {exc}")

        if delay > 0 and idx < len(all_exam_refs):
            time.sleep(delay)

    result = {
        "category_url": start_url,
        "selected_category": category_id,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "total_pages": pages_scraped,
        "total_exams": len(exams),
        "total_questions": total_questions,
        "failed_exams": failed_exams,
        "exams": exams,
    }

    out_dir = os.path.dirname(output_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    txt_path = os.path.splitext(output_path)[0] + ".txt"
    export_txt(result, txt_path)

    print("\n" + "=" * 70)
    print(f"DONE! JSON saved to: {os.path.abspath(output_path)}")
    print(f"      TXT  saved to: {os.path.abspath(txt_path)}")
    print(f"Pages scraped:   {pages_scraped}")
    print(f"Exams extracted: {len(exams)} (failed/empty: {len(failed_exams)})")
    print(f"Total MCQs:      {total_questions}")
    print("=" * 70)

    return result


def run_interactive(delay: float, max_pages: int | None):
    print("=" * 70)
    print("  ASOPORI CATEGORY MCQ SCRAPER (INTERACTIVE MODE)")
    print("  Paste any category URL (e.g. https://asopori.com/?selectedCategory=45)")
    print("=" * 70)

    while True:
        try:
            raw = input("\nEnter Asopori Category URL (or 'q' to quit): ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nExiting.")
            break

        if not raw:
            continue
        if raw.lower() in ("q", "quit", "exit"):
            print("Exiting.")
            break

        url = mcq_scraper.clean_url(raw)
        if not url.startswith(("http://", "https://")):
            print("[!] Please enter a valid http/https URL.")
            continue

        cat_id = get_selected_category(url) or "all"
        output = os.path.join("exports", f"asopori_category_{cat_id}.json")
        scrape_category(
            start_url=url,
            output_path=output,
            delay=delay,
            max_pages=max_pages,
        )


def main():
    parser = argparse.ArgumentParser(description="Scrape all free MCQ exams across all pages of an Asopori category.")
    parser.add_argument(
        "--url",
        default="",
        help="Starting Asopori category URL (e.g. https://asopori.com/?selectedCategory=45&page=1)",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Output JSON file path (default: exports/asopori_category_<id>.json)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="Delay in seconds between HTTP requests (default: 0.2)",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Optional limit on number of listing pages to scrape",
    )
    args = parser.parse_args()

    if not args.url:
        run_interactive(delay=args.delay, max_pages=args.max_pages)
        return

    clean_start_url = mcq_scraper.clean_url(args.url)
    output = args.output
    if not output:
        cat_id = get_selected_category(clean_start_url) or "all"
        output = os.path.join("exports", f"asopori_category_{cat_id}.json")

    scrape_category(
        start_url=clean_start_url,
        output_path=output,
        delay=args.delay,
        max_pages=args.max_pages,
    )


if __name__ == "__main__":
    main()
