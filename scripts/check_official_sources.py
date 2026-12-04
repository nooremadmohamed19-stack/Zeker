#!/usr/bin/env python3
"""Daily monitor for official Egyptian Ministry education pages.

This deliberately discovers source changes and official PDF links only.
It does not invent lessons or publish unverified educational content.
"""
import hashlib
import json
import re
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

SOURCES = [
    {
        "id": "ministry-books",
        "name": "مكتبة الكتب الإلكترونية لوزارة التربية والتعليم",
        "url": "https://studentbooks.moe.gov.eg/Books",
        "allowed_host": "studentbooks.moe.gov.eg",
    },
    {
        "id": "ministry-elearning",
        "name": "منصة التعليم الإلكتروني لوزارة التربية والتعليم",
        "url": "https://moe.gov.eg/elearningenterypage/e-learning/",
        "allowed_host": "moe.gov.eg",
    },
    {
        "id": "ministry-assessments",
        "name": "التقييمات والأداءات الرسمية",
        "url": "https://studentbooks.moe.gov.eg/Performance_Assessments/",
        "allowed_host": "studentbooks.moe.gov.eg",
    },
]
OUT = Path("source-monitor.json")
MAX_BYTES = 8 * 1024 * 1024

class PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = False
        self.title_parts = []
        self.pdf_links = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag.lower() == "title":
            self.title = True
        if tag.lower() == "a" and attrs.get("href"):
            href = attrs["href"].strip()
            if re.search(r"\.pdf(?:$|[?#])", href, re.I):
                self.pdf_links.add(href)

    def handle_endtag(self, tag):
        if tag.lower() == "title":
            self.title = False

    def handle_data(self, data):
        if self.title:
            self.title_parts.append(data.strip())

def fetch_source(source):
    req = urllib.request.Request(
        source["url"],
        headers={"User-Agent": "ZakkerCurriculumMonitor/1.0 (+https://github.com/nooremadmohamed19-stack/Zeker)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=35) as response:
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise ValueError("Page exceeded the 8 MiB safety limit")
            final_url = response.geturl()
            host = (urlparse(final_url).hostname or "").lower()
            allowed = source["allowed_host"]
            if host != allowed and not host.endswith("." + allowed):
                raise ValueError("Redirected outside the official source domain")
            content_type = response.headers.get("Content-Type", "")
            if "html" not in content_type.lower():
                raise ValueError("Expected an HTML source page")
            text = body.decode("utf-8", errors="replace")
            parser = PageParser()
            parser.feed(text)
            digest = hashlib.sha256(body).hexdigest()
            pdfs = []
            for link in sorted(parser.pdf_links):
                absolute = urljoin(final_url, link)
                link_host = (urlparse(absolute).hostname or "").lower()
                if link_host == allowed or link_host.endswith("." + allowed):
                    pdfs.append(absolute)
            return {
                "id": source["id"],
                "name": source["name"],
                "url": source["url"],
                "finalUrl": final_url,
                "status": "ok",
                "httpStatus": getattr(response, "status", 200),
                "title": " ".join(parser.title_parts)[:300],
                "sha256": digest,
                "officialPdfLinks": pdfs[:200],
            }
    except Exception as exc:
        return {
            "id": source["id"],
            "name": source["name"],
            "url": source["url"],
            "status": "error",
            "error": str(exc)[:500],
        }

def main():
    previous = {}
    if OUT.exists():
        try:
            previous_data = json.loads(OUT.read_text(encoding="utf-8"))
            previous = {item["id"]: item for item in previous_data.get("sources", [])}
        except Exception:
            previous = {}

    results = []
    for source in SOURCES:
        current = fetch_source(source)
        old = previous.get(source["id"], {})
        current["changedSinceLastCheck"] = bool(
            current.get("sha256") and old.get("sha256")
            and current["sha256"] != old["sha256"]
        )
        results.append(current)

    report = {
        "schemaVersion": 1,
        "lastCheckedUtc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "purpose": "Official-source change monitoring; not a claim that curriculum lessons were automatically verified or published.",
        "sources": results,
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "checked": len(results),
        "successful": sum(x["status"] == "ok" for x in results),
        "changed": sum(x["changedSinceLastCheck"] for x in results),
        "errors": [x for x in results if x["status"] == "error"],
    }, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
