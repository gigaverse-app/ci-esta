# Build and publish these docs

The repository Markdown is the source. `mkdocs.yml` explicitly lists published
guides; `documentation/hooks.py` adds them to the build without copying prose.
Internal plans and audits are not added to the site. Links to unpublished source
files remain GitHub links. Broken local links fail the build.

```bash
uv venv .venv-docs --python 3.13
uv pip install --python .venv-docs -r documentation/requirements.txt
uv run --no-project --python .venv-docs mkdocs build --strict
uv run --no-project --python .venv-docs python documentation/check_site.py
uv run --no-project --python .venv-docs mkdocs serve
```

The **Documentation** workflow builds every PR and main revision with the same
pinned documentation dependencies as Read the Docs. Review its site artifact
before merging. Documentation changes do not alter runtime selection policy.

## Read the Docs setup

Import `https://github.com/gigaverse-app/ci-esta` into Read the Docs Community,
using project slug `ci-esta`, English, `main`, and `.readthedocs.yaml`.
Connect the GitHub integration so pushes rebuild automatically, and enable
pull request previews. Keep `latest` as the default until a published release
contains this configuration; then activate that release and choose `stable`.
Older tags without the configuration cannot build this site.

Verify a successful build, the homepage, search, a guide, a cross-project link,
`sitemap.xml`, and the page's canonical URL after publishing. The canonical base
comes from `READTHEDOCS_CANONICAL_URL`; local builds fall back to the public site.
Material generates descriptions, canonical links and a sitemap. The override in
`documentation/overrides/main.html` adds page titles and Open Graph and Twitter
metadata without analytics. `documentation/structured_data.py` adds JSON-LD built
from the page itself: `SoftwareApplication` on the homepage, `TechArticle` and
`BreadcrumbList` on other pages, and `FAQPage` on a page with `faq: true`.
Headings on that page that end in "?" become its questions.

## One public address

Read the Docs is the only public copy of this site:
`https://ci-esta.readthedocs.io/en/latest/`. Do not also publish it to GitHub
Pages. A second copy would compete with this one in search results. The
Documentation workflow builds the site to check it and does not deploy it.

`documentation/robots.txt` replaces the file that Read the Docs would generate at
the root of the domain. Keep its `Disallow: /en/stable/` line while that version is
active but hidden, because it holds another copy of every page. When `stable`
becomes the default version, change this file, `CANONICAL_SITE` in
`documentation/hooks.py` and the Search Console property together.

## Files for AI assistants

- `llms.txt` is a curated index, edited in `documentation/llms.txt`. Add a page
  there when it answers a question that people ask an assistant.
- `llms-full.txt` holds every page. The build writes it, so it is not in Git.
- Each page is also published as Markdown: `docs/quickstart/` has `docs/quickstart.md`.

`check_site.py` fails if a link in `llms.txt` is broken, or if the text or any link
target in `llms-full.txt` differs from the pages.

## Search measurement

The maintainer's Google Search Console URL-prefix property is
`https://ci-esta.readthedocs.io/en/latest/`. Its public ownership verification tag
is in `documentation/overrides/main.html`; keep it present after verification.
This tag is intended to be public and does not authenticate application requests.

After deploying the tag, verify ownership in Search Console. Then open
**Indexing > Sitemaps**, enter `sitemap.xml` and select **Submit**. That submits
`https://ci-esta.readthedocs.io/en/latest/sitemap.xml`, which `robots.txt` also
lists. To ask for a new page to be indexed sooner, paste its address into **URL
Inspection** and select **Request indexing**. Inspect indexing,
impressions, clicks, and tutorial landing pages over time. Property verification
and sitemap submission do not guarantee that Google indexes or ranks a page.
No search ranking or traffic improvement has been measured by this publishing change.
If the canonical domain changes, verify the new property and submit its sitemap.

## Keep the site useful

Publish instructions, API or safety boundaries, and comparisons that help a
reader make a decision. Use descriptive navigation labels and group pages by
the reader's task. Getting started comes before advanced reference; contributor
maintenance belongs in its own section. Avoid filename-derived titles and
expanded lists of every library or report.

Do not publish completed implementation checklists, extraction or migration
status ledgers, PR-by-PR progress, or generated run reports as guides. Extract
any lasting instruction into its existing guide and delete superseded notes.
Benchmark case studies may retain methods, immutable source identities and
limitations; link the raw evidence instead of giving each artifact a sidebar
entry. Keep the explicit `published_sources` list curated, and check incoming
links when removing a page.

## Maintain the visual examples

`documentation/assets/` contains the site's SVG identity and teaching images.
Keep logos vector-based and provide meaningful alternative text for every image.
Diagrams describe behavior; charts must link the source case study, name units,
start quantitative bars at zero and preserve measurement limitations.

Refresh product screenshots when the demonstrated interface changes. Run the
linked example or reporter, capture its real output, and keep the caption clear
about local rendering and simulated data. Do not manufacture passing results or
turn a sample screenshot into a current coverage/performance claim. Keep raw run
logs and JSON outside the source tree; PR validation records own that evidence.

### Charts

`documentation/charts.py` draws each chart from a Markdown table that publishes its
numbers, in a light and a dark version. To change a number, edit the table, then run:

```bash
python documentation/charts.py
```

This rewrites the SVG files, their alt text and every embedded copy, including the
ones in `README.md`. The site build and `check_site.py` both fail when any of them
differs from its table.

They do not read prose. When a number changes, also search the README, homepage and
FAQ for sentences that repeat it, such as "24× faster". Nor do they notice a chart
that was removed from one page while another page still shows it.

To show a chart on another page, add
`<!-- chart:NAME -->` and `<!-- /chart -->` on two lines and run the script.

### Mermaid diagrams

Give every diagram an `accTitle` and an `accDescr` that describes the same flow in
words, because screen readers cannot follow the arrows. `check_site.py` fails if
either is missing.

## Canonical branding

Edit `docs/assets/logo.svg` for the project mark and `docs/assets/brand.json` for
its name, color and tagline. Render the banner, square icon and social card:

```bash
uv run --no-project --with resvg-py==0.2.6 python scripts/render_brand.py --png
python scripts/render_brand.py --check
```

Commit the rendered assets with their sources. The renderer also refreshes any
legacy plugin icons and sticky-report artwork, so existing public URLs keep working.
MkDocs reads the canonical assets directly at build time; do not keep another logo
in `documentation/assets`. Its header, favicon, homepage and social previews use
these files. Content hashes in image URLs refresh cached artwork after an update.
The README and package README use an absolute PNG URL, which also
renders on PyPI. PyPI updates that description on the next package release;
`pyproject.toml` has no standard logo or icon field.

For GitHub, upload `docs/assets/social-preview.png` in repository **Settings >
General > Social preview**. It is 1280 × 640 pixels with an opaque background.
GitHub repositories use their owner's avatar; there is no independent repository
avatar to set. The social card supplies the project's identity when sharing links.
See [GitHub's social preview instructions](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/customizing-your-repositorys-social-media-preview)
and [PyPI project metadata](https://docs.pypi.org/project_metadata/).

The renderer also updates the README banner URL with the PNG content hash, so
GitHub and package-index image caches pick up an artwork change. Keep the banner
layout specific to the project when editing `scripts/render_brand.py`; canonical
assets do not require a shared visual template.
The social-card layout lives in `docs/assets/social-preview.template.svg`; its
logo and tagline are inserted from the canonical sources during rendering.
