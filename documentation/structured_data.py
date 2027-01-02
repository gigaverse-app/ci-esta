"""Describe each page to search engines and assistants, from the same text that readers see."""

import html
import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "https://github.com/gigaverse-app/ci-esta"
PUBLISHER = {"@type": "Organization", "name": "Gigaverse", "url": "https://github.com/gigaverse-app"}

HEADING = re.compile(r"<h([1-4])[^>]*>(.*?)</h\1>", re.S)
NOT_TEXT = re.compile(r'<a class="headerlink".*?</a>|<table.*?</table>', re.S)
BLOCK_END = re.compile(r"</(?:p|li|pre|div|ul|ol)>|<br\s*/?>")


def plain_text(fragment: str) -> str:
    spaced = BLOCK_END.sub(" ", NOT_TEXT.sub("", fragment))
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", spaced)).split())


def questions(content: str) -> dict[str, str]:
    """Return the answer under every heading of rendered `content` that ends with a question mark."""
    headings = list(HEADING.finditer(content))
    found = {}
    for index, heading in enumerate(headings):
        question = plain_text(heading[2])
        if question.endswith("?"):
            end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
            found[question] = plain_text(content[heading.end() : end])
    return found


def software(config) -> dict:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return {
        "@type": "SoftwareApplication",
        "name": config.site_name,
        "description": config.site_description,
        "url": config.site_url,
        "image": config.extra["brand_social_image"],
        "applicationCategory": "DeveloperApplication",
        "operatingSystem": "GitHub Actions, Linux, macOS, Windows",
        "softwareVersion": project["version"],
        "license": "https://www.apache.org/licenses/LICENSE-2.0",
        "isAccessibleForFree": True,
        "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
        "author": PUBLISHER,
        "sameAs": [REPOSITORY, "https://pypi.org/project/ci-esta/"],
    }


def first_page(item):
    """Return the page a navigation section opens, as its tab does."""
    while not item.is_page:
        item = item.children[0]
    return item


def breadcrumbs(page, home) -> dict:
    trail = [(home.canonical_url, "CI-esta")]
    for section in reversed(page.ancestors):
        opens = first_page(section)
        if opens is not page:
            trail.append((opens.canonical_url, section.title))
    trail.append((page.canonical_url, page.title))
    return {
        "@type": "BreadcrumbList",
        "itemListElement": [{"@type": "ListItem", "position": position, "name": name, "item": url}
                            for position, (url, name) in enumerate(trail, 1)],
    }


def documents(page, config, nav) -> list[str]:
    """Return the JSON-LD documents for `page`, safe to place inside a <script> element."""
    if page.is_homepage:
        found = [software(config)]
    else:
        found = [
            {
                "@type": "TechArticle",
                "headline": page.meta.get("title") or page.title,
                "description": page.meta.get("description") or config.site_description,
                "url": page.canonical_url,
                "image": config.extra["brand_social_image"],
                "inLanguage": "en",
                "author": PUBLISHER,
                "publisher": PUBLISHER,
                "isPartOf": {"@type": "WebSite", "name": config.site_name, "url": config.site_url},
            },
            breadcrumbs(page, nav.homepage),
        ]
    if page.meta.get("faq"):
        found.append({
            "@type": "FAQPage",
            "mainEntity": [{"@type": "Question", "name": question,
                            "acceptedAnswer": {"@type": "Answer", "text": answer}}
                           for question, answer in questions(page.content).items()],
        })
    # "<" is escaped so that no page text can close the surrounding element.
    return [json.dumps({"@context": "https://schema.org", **item}, ensure_ascii=False).replace("<", "\\u003c")
            for item in found]
