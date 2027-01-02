"""Publish curated repository Markdown without maintaining a second copy."""

import html
import posixpath
import re
import shutil
from hashlib import sha256
from pathlib import Path
from textwrap import shorten
from urllib.parse import unquote, urljoin, urlsplit

import charts
import structured_data
from mkdocs.exceptions import PluginError
from mkdocs.structure.files import File

ROOT = Path(__file__).resolve().parents[1]
# The address llms.txt is written against; each Read the Docs version substitutes its own.
CANONICAL_SITE = "https://ci-esta.readthedocs.io/en/latest/"
SOURCE_URIS: dict[str, str] = {}
ASSET_VERSIONS: dict[str, str] = {}
# Each page's Markdown with its links rewritten for the site, published beside the page as `<page>.md`.
RAW_PAGES: dict[str, str] = {}
PAGES: list = []
CHART = re.compile(r'<!-- chart:[\w-]+ -->\n<picture><source [^>]*srcset="([^"]+)">'
                   r'<img alt="([^"]*)" src="([^"]+)"[^>]*></picture>\n<!-- /chart -->')
DARK_IMAGE = re.compile(r"\n!\[[^\]]*\]\([^)]*#only-dark\)(?:\{[^}]*\})?")
FENCE = re.compile(r"(^```[^\n]*\n.*?^```[^\n]*$)", re.M | re.S)
PAGE_ART = re.compile(r"<(style|svg|script)\b.*?</\1>\n?", re.S)


def on_pre_build(config):
    try:
        outdated = charts.stale()
    except ValueError as error:
        raise PluginError(f"Charts: {error}") from error
    if outdated:
        raise PluginError("Run python documentation/charts.py to update: " + ", ".join(outdated))


def on_files(files, config):
    SOURCE_URIS.clear()
    ASSET_VERSIONS.clear()
    RAW_PAGES.clear()
    for file in files:
        if file.abs_src_path and Path(file.abs_src_path).is_relative_to(ROOT):
            SOURCE_URIS[Path(file.abs_src_path).relative_to(ROOT).as_posix()] = file.src_uri
    for entry in config.extra["published_sources"]:
        # A source publishes at its repository path, or at `as` when that path would make a poor URL.
        source, uri = (entry["source"], entry["as"]) if isinstance(entry, dict) else (entry, entry)
        path = ROOT / source
        if not path.is_file():
            raise ValueError(f"Missing published source: {source}")
        files.append(File.generated(config, uri, abs_src_path=str(path)))
        SOURCE_URIS[source] = uri
    for name in ("logo.svg", "icon.png", "banner.svg", "social-preview.png", "rust-ci-promo-poster.jpg"):
        files.append(File.generated(config, f"assets/{name}", abs_src_path=str(ROOT / "docs/assets" / name)))
        SOURCE_URIS[f"docs/assets/{name}"] = f"assets/{name}"
        ASSET_VERSIONS[f"docs/assets/{name}"] = sha256((ROOT / "docs/assets" / name).read_bytes()).hexdigest()[:12]
    for chart in sorted((ROOT / charts.CHARTS).glob("*.svg")):
        source, uri = f"{charts.CHARTS}/{chart.name}", f"assets/charts/{chart.name}"
        files.append(File.generated(config, uri, abs_src_path=str(chart)))
        SOURCE_URIS[source] = uri
        ASSET_VERSIONS[source] = sha256(chart.read_bytes()).hexdigest()[:12]
    config.theme["logo"] = f"assets/logo.svg?v={ASSET_VERSIONS['docs/assets/logo.svg']}"
    config.theme["favicon"] = f"assets/icon.png?v={ASSET_VERSIONS['docs/assets/icon.png']}"
    config.extra["brand_social_image"] = (
        config.site_url + f"assets/social-preview.png?v={ASSET_VERSIONS['docs/assets/social-preview.png']}"
    )
    return files


def on_page_markdown(markdown, page, config, files):
    source = Path(page.file.abs_src_path).relative_to(ROOT).as_posix()
    repo = config.repo_url.rstrip("/")
    page.edit_url = f"{repo}/edit/main/{source}"
    if not page.meta.get("description"):
        for paragraph in markdown.split("\n\n"):
            paragraph = paragraph.strip()
            if paragraph and paragraph[0].isalpha():
                summary = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", paragraph)
                # Material writes this into an HTML attribute unescaped, where a double quote would end it.
                summary = re.sub(r"[`*_]", "", summary).replace('"', "'")
                page.meta["description"] = shorten(summary, 180, placeholder="…")
                break

    def rewrite(target):
        url = urlsplit(target)
        if url.scheme or url.netloc or not url.path or target.startswith("{"):
            return target
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source), unquote(url.path)))
        path = ROOT / resolved
        if not path.exists() or not path.resolve().is_relative_to(ROOT):
            raise ValueError(f"{source}: broken local link {target}")
        query = url.query
        if resolved in ASSET_VERSIONS:
            query = (query + "&" if query else "") + "v=" + ASSET_VERSIONS[resolved]
        suffix = ("?" + query if query else "") + ("#" + url.fragment if url.fragment else "")
        if resolved in SOURCE_URIS:
            return posixpath.relpath(SOURCE_URIS[resolved], posixpath.dirname(page.file.src_uri) or ".") + suffix
        # Source, downloads and internal audit records stay at their existing repository URL.
        kind = "tree" if path.is_dir() else "blob"
        return f"{repo}/{kind}/main/{resolved}{suffix}"

    # GitHub picks a chart from the reader's system theme. This site has its own theme toggle, which needs both images.
    def themed(chart):
        dark, alt, light = chart.groups()
        alt = html.unescape(alt)
        return "\n".join(f"![{alt}]({source}#only-{theme}){{ .chart loading=lazy width={charts.WIDTH} }}"
                         for theme, source in (("light", light), ("dark", dark)))

    markdown = CHART.sub(themed, markdown)
    # Preserve executable examples verbatim. Rewrite inline and reference Markdown links.
    parts = FENCE.split(markdown)
    for index in range(0, len(parts), 2):
        parts[index] = re.sub(r"(\]\()([^\s)]+)([^)]*\))", lambda m: m[1] + rewrite(m[2]) + m[3], parts[index])
        parts[index] = re.sub(r"^(\[[^]]+\]:\s*)(\S+)", lambda m: m[1] + rewrite(m[2]), parts[index], flags=re.M)
    RAW_PAGES[page.file.src_uri] = DARK_IMAGE.sub("", "".join(parts))
    return "".join(parts)


def on_page_context(context, page, config, nav):
    context["structured_data"] = structured_data.documents(page, config, nav)
    return context


def llms_full(config):
    """Every page, in navigation order, as one Markdown file with absolute links."""
    parts = [f"# {config.site_name}: full documentation\n\n> {config.site_description}\n"]
    for page in PAGES:
        # Markdown links are written for the page's `.md` file, HTML attributes for the rendered page.
        markdown_base, html_base = config.site_url + page.file.src_uri, page.canonical_url
        blocks = FENCE.split(PAGE_ART.sub("", RAW_PAGES[page.file.src_uri]))
        for index in range(0, len(blocks), 2):
            for pattern, base in ((r"(\]\()([^\s)]+)", markdown_base), (r"^(\[[^]]+\]:\s*)(\S+)", markdown_base),
                                  (r'(\b(?:href|src|poster)=")([^"]+)', html_base)):
                blocks[index] = re.sub(pattern, lambda link, base=base: link[1] + urljoin(base, link[2]),
                                       blocks[index], flags=re.M)
        parts.append(f"\n---\n\nSource: {page.canonical_url}\n\n{''.join(blocks).strip()}\n")
    return "".join(parts)


def on_nav(nav, config, files):
    listed = nav.pages
    PAGES[:] = listed + [file.page for file in files.documentation_pages() if file.page not in listed]
    return nav


def on_post_build(config):
    """
    Raw files for agents and crawlers, from the same sources as the pages: every page's Markdown beside it, the agent
    setup procedure verbatim, so the page a person reads and the file an agent fetches never differ, llms.txt pointed
    at this build's own URL, llms-full.txt with every page in one file, and robots.txt.
    """
    site = Path(config.site_dir)
    # Agents that read one raw file follow its links as `.md` too: publish every page's Markdown at its source URI.
    # Links in it were rewritten to other pages' `.md` URIs or to the repository, so they resolve for the raw copy.
    for uri, markdown in RAW_PAGES.items():
        if uri not in config.extra["raw_files"].values():
            (site / uri).parent.mkdir(parents=True, exist_ok=True)
            (site / uri).write_bytes(markdown.encode("utf-8"))
    for source, target in config.extra["raw_files"].items():
        shutil.copyfile(ROOT / source, site / target)
    llms = (ROOT / config.extra["llms_txt"]).read_text(encoding="utf-8")
    (site / "llms.txt").write_bytes(llms.replace(CANONICAL_SITE, config.site_url).encode("utf-8"))
    (site / "llms-full.txt").write_bytes(llms_full(config).encode("utf-8"))
    shutil.copyfile(ROOT / "documentation/robots.txt", site / "robots.txt")
