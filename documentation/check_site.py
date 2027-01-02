"""Check the rendered publication contract, including canonical URLs and search."""

import json
import re
import struct
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import charts
import structured_data


class Metadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.canonical = []
        self.description = []
        self.social = []
        self.social_images = []
        self.icons = []
        self.properties = {}
        self.title = ""
        self.json_ld = []
        self.images_without_alt = []
        self._inside = ""

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        self._inside = "title" if tag == "title" and not self.title else ""
        if tag == "script" and values.get("type") == "application/ld+json":
            self._inside = "json_ld"
        if tag == "meta" and (name := values.get("property") or values.get("name")):
            self.properties[name] = values.get("content", "")
        if tag == "img" and not values.get("alt"):
            self.images_without_alt.append(values.get("src", ""))
        if tag == "link" and values.get("rel") == "canonical":
            self.canonical.append(values.get("href", ""))
        if tag == "meta" and values.get("name") == "description":
            self.description.append(values.get("content", ""))
        if tag == "link" and values.get("rel") == "icon":
            self.icons.append(values.get("href", ""))
        if tag == "meta" and values.get("property") == "og:image":
            self.social_images.append(values.get("content", ""))
        if tag == "meta" and values.get("property") == "og:url":
            self.social.append(values.get("content", ""))

    def handle_data(self, data):
        if self._inside == "title":
            self.title += data
        elif self._inside == "json_ld":
            self.json_ld.append(data)

    def handle_endtag(self, tag):
        self._inside = ""


# A CI-esta reference in instructions or examples names a release (`v1`, `v1.8.0`), a commit SHA or a placeholder;
# a branch such as `main` moves under adopters who copy the example.
CI_ESTA_REF = re.compile(r"gigaverse-app/ci-esta(?:/[\w./-]*)?@([\w.-]+)")
RELEASED_REF = re.compile(r"v\d+(?:\.\d+){0,2}|[0-9a-f]{40}|[A-Z]+")
INSTRUCTION_SOURCES = ("README.md", "CONTRIBUTING.md", "docs/**/*.md", "documentation/*.md", "skills/**/*",
                       "examples/**/*", "actions/README.md")


def unreleased_references(root):
    found = []
    for pattern in INSTRUCTION_SOURCES:
        for path in sorted(root.glob(pattern)):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            found += [f"{path.relative_to(root).as_posix()}: @{ref}" for ref in CI_ESTA_REF.findall(text)
                      if not RELEASED_REF.fullmatch(ref)]
    return found


def check_structured_data(page, metadata, text, site_url):
    """Each JSON-LD block must parse, and say what the page says."""
    documents = {}
    for block in metadata.json_ld:
        document = json.loads(block)
        assert document["@context"] == "https://schema.org", f"{page}: unknown JSON-LD context"
        documents[document["@type"]] = document
    canonical = metadata.canonical[0]
    if canonical == site_url:
        assert documents.keys() == {"SoftwareApplication"}, f"{page}: unexpected JSON-LD {sorted(documents)}"
        assert documents["SoftwareApplication"]["url"] == canonical
        return
    asked = structured_data.questions(text.partition("</article>")[0]) if page.parent.name == "faq" else {}
    assert documents.keys() == {"TechArticle", "BreadcrumbList"} | ({"FAQPage"} if asked else set()), (
        f"{page}: unexpected JSON-LD {sorted(documents)}"
    )
    article, trail = documents["TechArticle"], documents["BreadcrumbList"]["itemListElement"]
    assert article["url"] == canonical and article["description"] == metadata.description[0], f"{page}: stale JSON-LD"
    assert [item["position"] for item in trail] == list(range(1, len(trail) + 1)), f"{page}: breadcrumb order"
    assert trail[0]["item"] == site_url and trail[-1]["item"] == canonical, f"{page}: breadcrumb ends"
    if asked:
        published = {item["name"]: item["acceptedAnswer"]["text"] for item in documents["FAQPage"]["mainEntity"]}
        assert published == asked and all(published.values()), f"{page}: FAQ data differs from the page"


def check_diagrams(page, markdown):
    for diagram in re.findall(r"^```mermaid\n(.*?)^```", markdown, flags=re.M | re.S):
        for label in ("accTitle", "accDescr"):
            assert re.search(rf"^\s*{label}\s*:\s*\S", diagram, flags=re.M), f"{page}: Mermaid diagram without {label}"


# A link target in Markdown, and one in an HTML attribute.
MARKDOWN_TARGET = re.compile(r"(?:\]\(|^\[[^]]+\]:\s*)([^\s)]+)", re.M)
HTML_TARGET = re.compile(r'\b(?:href|src|poster)="([^"]+)"')


def check_llms_full(site, canonical_urls):
    """llms-full.txt must hold every page, word for word, with each link leading where the page's own link leads."""
    def readable(markdown):
        markdown = re.sub(r"\A---\n.*?\n---\n", "", markdown, flags=re.S)
        return re.sub(r"<(style|svg|script)\b.*?</\1>\n?", "", markdown, flags=re.S).strip()

    def split_targets(markdown):
        """Return the text without its link targets, then the Markdown targets and the HTML targets outside examples."""
        prose = re.sub(r"^```.*?^```", "", markdown, flags=re.M | re.S)
        words = markdown
        for pattern in (MARKDOWN_TARGET, HTML_TARGET):
            words = pattern.sub(lambda link: link[0].replace(link[1], ""), words)
        return words, MARKDOWN_TARGET.findall(prose), HTML_TARGET.findall(prose)

    text = (site / "llms-full.txt").read_text(encoding="utf-8")
    sections = dict(re.findall(r"\n---\n\nSource: (\S+)\n\n(.*?)(?=\n---\n\nSource: |\Z)", text, flags=re.S))
    assert sections.keys() == canonical_urls, f"llms-full.txt pages differ: {sorted(sections.keys() ^ canonical_urls)}"
    base = min(canonical_urls, key=len)
    for url, body in sections.items():
        source = f"{url[len(base):].strip('/') or 'index'}.md"
        words, links, attributes = split_targets(readable((site / source).read_text(encoding="utf-8")))
        found_words, found_links, found_attributes = split_targets(body.strip())
        assert found_words == words, f"llms-full.txt differs from {url}"
        expected = [urljoin(base + source, link) for link in links] + [urljoin(url, link) for link in attributes]
        for found, target in zip(found_links + found_attributes, expected, strict=True):
            assert found == target, f"llms-full.txt links to {found} instead of {target} in {url}"
            if target.startswith(base):
                path = site / urlsplit(target[len(base):]).path
                assert path.is_file() or (path / "index.html").is_file(), f"{url} links to missing {target}"


def check_robots(site, base):
    robots = (site / "robots.txt").read_text(encoding="utf-8").splitlines()
    assert "Disallow: /en/stable/" in robots, "robots.txt exposes the hidden copy of the site"
    assert not any(line in ("Disallow: /", "Disallow: /en/latest/") for line in robots), "robots.txt hides the site"
    # The file names the public site, whatever address this build is for.
    assert "Sitemap: https://ci-esta.readthedocs.io/en/latest/sitemap.xml" in robots, "robots.txt has no sitemap"


def main():
    outdated = charts.stale()
    assert not outdated, "Run python documentation/charts.py to update: " + ", ".join(outdated)
    root = Path(__file__).resolve().parents[1]
    site = root / "site"
    canonical_urls = set()
    titles = {}
    home = Metadata()
    home.feed((site / "index.html").read_text(encoding="utf-8"))
    base = home.canonical[0]
    pages = list(site.rglob("index.html"))
    assert pages, "Build the site before validating it"
    for page in pages:
        metadata = Metadata()
        text = page.read_text(encoding="utf-8")
        metadata.feed(text)
        assert len(metadata.canonical) == 1, f"{page}: expected one canonical URL"
        canonical = metadata.canonical[0]
        parsed = urlsplit(canonical)
        assert parsed.scheme == "https" and parsed.netloc, f"{page}: invalid canonical"
        assert canonical not in canonical_urls, f"{page}: duplicate canonical"
        canonical_urls.add(canonical)
        assert metadata.description and metadata.description[0].strip(), f"{page}: missing description"
        assert metadata.social == [canonical], f"{page}: inconsistent social URL"
        check_structured_data(page, metadata, text, base)
        assert metadata.title not in titles, f"{page}: same title as {titles.get(metadata.title)}"
        titles[metadata.title] = page
        for name in ("title", "description", "image"):
            shared = metadata.properties.get(f"og:{name}")
            assert shared and shared == metadata.properties.get(f"twitter:{name}"), f"{page}: og:{name} and twitter:{name}"
        assert metadata.properties["og:description"] == metadata.description[0], f"{page}: inconsistent description"
        assert not metadata.images_without_alt, f"{page}: images without alt text {metadata.images_without_alt}"
        assert len(metadata.social_images) == 1, f"{page}: missing social image"
        image_url = urlsplit(metadata.social_images[0])
        assert image_url.scheme == "https" and image_url.netloc == parsed.netloc
        assert image_url.path.endswith("/assets/social-preview.png")
        expected_social_version = sha256((site / "assets/social-preview.png").read_bytes()).hexdigest()[:12]
        assert image_url.query == f"v={expected_social_version}", f"{page}: stale social card"
        assert len(metadata.icons) == 1, f"{page}: missing favicon"
        expected_icon_version = sha256((site / "assets/icon.png").read_bytes()).hexdigest()[:12]
        assert urlsplit(metadata.icons[0]).query == f"v={expected_icon_version}", f"{page}: stale favicon"
        assert (page.parent / urlsplit(metadata.icons[0]).path).resolve() == (site / "assets/icon.png").resolve()
    for name, size in (("icon.png", (256, 256)), ("social-preview.png", (1280, 640))):
        image = (site / "assets" / name).read_bytes()
        assert image[:8] == b"\x89PNG\r\n\x1a\n", f"{name}: invalid PNG"
        assert struct.unpack(">II", image[16:24]) == size, f"{name}: wrong dimensions"
        assert len(image) < 1_000_000, f"{name}: exceeds GitHub social image limit"
    sitemap = ElementTree.parse(site / "sitemap.xml")
    locations = {node.text for node in sitemap.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")}
    assert canonical_urls <= locations, "Published pages missing from sitemap"
    search = json.loads((site / "search/search_index.json").read_text(encoding="utf-8"))
    assert len(search["docs"]) >= len(pages), "Search index does not cover the published pages"
    assert not any("/work-in-progress/" in url or "/plans/" in url for url in locations)
    # The one-prompt setup fetches this raw file: it must be the skill itself, byte for byte, beside its page.
    raw = site / "agent-setup.md"
    assert raw.is_file(), "agent-setup.md missing from the site root"
    assert raw.read_bytes() == (root / "skills/ci-esta/SKILL.md").read_bytes(), "agent-setup.md differs from SKILL.md"
    assert (site / "agent-setup/index.html").is_file(), "agent setup page missing"
    links = re.findall(r"\]\((\S+?)\)", raw.read_text(encoding="utf-8"))
    assert links and all(urlsplit(link).scheme == "https" or link.startswith("#") for link in links), (
        "agent-setup.md needs absolute links"
    )
    # llms.txt (https://llmstxt.org/): an H1, a blockquote summary, and the agent setup file.
    llms = (site / "llms.txt").read_text(encoding="utf-8")
    assert llms.startswith("# CI-esta\n") and "\n> " in llms and "\n## Optional\n" in llms, "malformed llms.txt"
    assert "agent-setup.md" in llms, "llms.txt does not point at the agent setup"
    check_llms_full(site, canonical_urls)
    check_robots(site, base)
    # Links into this site must resolve in this build; the home page's canonical URL is the site's base.
    # Agents fetch these links as written, so a `.md` path that only exists in the repository is a 404 for them.
    for source, text in (("llms.txt", llms), ("agent-setup.md", raw.read_text(encoding="utf-8"))):
        for link in re.findall(r"\]\((https://\S+?)\)", text):
            if link.startswith(base):
                target = site / urlsplit(link[len(base):]).path
                assert target.is_file() or (target / "index.html").is_file(), f"{source} links to missing {link}"
            repository = re.fullmatch(r"https://github\.com/gigaverse-app/ci-esta/(?:blob|tree)/[^/]+/([^#?]+)", link)
            if repository:
                assert (root / repository[1]).exists(), f"{source} links to missing repository file {link}"
    # Every page also publishes its Markdown beside it (docs/quickstart/ and docs/quickstart.md), and that Markdown's
    # relative links must resolve in the site: agents fetch the `.md` form and follow its links as written.
    for page in pages:
        raw_page = site / "index.md" if page.parent == site else page.parent.parent / f"{page.parent.name}.md"
        if page.parent.name in ("404", "search"):
            continue
        assert raw_page.is_file(), f"{page.relative_to(site)}: missing raw Markdown {raw_page.relative_to(site)}"
        markdown = raw_page.read_text(encoding="utf-8")
        check_diagrams(raw_page.relative_to(site), markdown)
        prose = re.sub(r"^```.*?^```", "", markdown, flags=re.M | re.S)
        for link in re.findall(r"\]\(([^)\s]+)", prose):
            parsed_link = urlsplit(link)
            if parsed_link.scheme or parsed_link.netloc or not parsed_link.path:
                continue
            target = (raw_page.parent / parsed_link.path).resolve()
            assert target.is_relative_to(site.resolve()) and target.exists(), (
                f"{raw_page.relative_to(site)} links to missing {link}"
            )
    unreleased = unreleased_references(root)
    assert not unreleased, "Use a released CI-esta ref (@v1), not a branch:\n" + "\n".join(unreleased)
    print(f"Validated {len(pages)} pages: canonical, descriptions, social metadata, structured data, "
          "charts, diagrams, sitemap, robots, search, agent files, refs")


if __name__ == "__main__":
    main()
