"""Build a self-contained, read-only copy of the selected local reports."""
import hashlib
import html
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

from ..resources import PACKAGE_ROOT
from .render import REPORT_STYLE, clean_report_html, report_content

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif"}
Entries = dict[str, dict[str, str]]


def _page(title: str, body: str, assets: str, *, math: bool = False, mermaid: bool = False) -> str:
    math_tags = ""
    if math:
        math_tags = (f'<link rel="stylesheet" href="{assets}/katex/katex.min.css">'
                     f'<script defer src="{assets}/katex/katex.min.js"></script>'
                     f'<script defer src="{assets}/math.js"></script>')
    mermaid_tags = ""
    if mermaid:
        mermaid_tags = (f'<script defer src="{assets}/mermaid/mermaid.min.js"></script>'
                        f'<script defer src="{assets}/mermaid-init.js"></script>')
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{html.escape(title)}</title><link rel="stylesheet" href="{assets}/reader.css">'
            f'{math_tags}{mermaid_tags}</head><body>{body}</body></html>')


def _content(source: Path) -> tuple[str, str]:
    markdown = source.with_suffix(".md")
    if markdown.is_file():
        try:
            return report_content(markdown.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            pass  # An older source may be unreadable while its published HTML is intact.
    tree = BeautifulSoup(source.read_text(encoding="utf-8"), "html.parser")
    article = tree.select_one(".report-content, .report-article, article, main") or tree.body or tree
    toc = tree.select_one(".report-toc")
    return clean_report_html(article.decode_contents()), clean_report_html(toc.decode_contents()) if toc else ""


def _copy_report(item: dict[str, Any], page: Path) -> None:
    source = item["report_path"]
    root = source.parent.resolve()
    library = source.parents[3].resolve()
    expected = library.joinpath(*source.parent.parts[-3:])
    if root != expected or not all(path.resolve().parent == root for path in (source, source.with_suffix(".md"))):
        raise ValueError("报告源文件位于报告目录之外")
    body, toc = _content(source)
    tree = BeautifulSoup(body, "html.parser")
    page.parent.mkdir(parents=True, exist_ok=True)
    for placeholder in tree.select("img:not([src])"):
        placeholder.replace_with(str(placeholder.get("alt") or ""))
    for image in tree.select("img[src]"):
        url = urlsplit(str(image["src"]))
        if url.scheme in {"https", "http"} and url.netloc:
            continue
        relative = Path(unquote(url.path))
        if url.scheme or url.netloc or relative.anchor or relative.suffix.lower() not in IMAGE_TYPES:
            image.replace_with(str(image.get("alt") or ""))
            continue
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() not in IMAGE_TYPES or not path.is_file():
            image.replace_with(str(image.get("alt") or ""))
            continue
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            image.replace_with(str(image.get("alt") or "图片缺失"))
            continue
        filename = hashlib.sha256(data).hexdigest() + path.suffix.lower()
        (page.parent / filename).write_bytes(data)
        image["src"] = filename

    public_pdf = item.get("public_pdf_url")
    for link in tree.select("a[href]"):
        href = str(link["href"])
        url = urlsplit(href)
        if url.path in {"paper.pdf", "./paper.pdf"} and not url.netloc and not url.scheme and public_pdf:
            pinned = re.search(r"v[1-9][0-9]*$", public_pdf)
            link["href"] = public_pdf + ("#" + url.fragment if pinned and url.fragment else "")
        elif not (href.startswith("#") or (url.scheme in {"https", "http"} and url.netloc) or url.scheme == "mailto"):
            link.attrs.pop("href", None)
            continue
        if not href.startswith("#"):
            link["target"], link["rel"] = "_blank", "noopener noreferrer"
    has_mermaid = bool(tree.select(".report-mermaid"))
    navigation = f'<details><summary>报告目录</summary><nav>{toc}</nav></details>' if toc else ""
    body = (f'<header><a href="../../">‹ 返回报告库</a>{navigation}</header>'
            f'<article class="report-article"><div class="report-content">{tree}</div></article>')
    page.write_text(_page(item["title"], body, "../../assets", math=True, mermaid=has_mermaid), encoding="utf-8")


def export_catalog(items: list[dict[str, Any]], output: Path, previous: Entries) -> Entries:
    assets = output / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    static = PACKAGE_ROOT / "static"
    shutil.copytree(static / "vendor/katex", assets / "katex", dirs_exist_ok=True)
    shutil.copyfile(static / "math.js", assets / "math.js")
    mermaid_vendor = static / "vendor/mermaid/mermaid.min.js"
    if mermaid_vendor.is_file():
        (assets / "mermaid").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(mermaid_vendor, assets / "mermaid/mermaid.min.js")
        shutil.copyfile(static / "mermaid-init.js", assets / "mermaid-init.js")
    (assets / "reader.css").write_text(REPORT_STYLE + (static / "mobile-reports.css").read_text(encoding="utf-8"),
                                       encoding="utf-8")
    entries = previous.copy()
    for item in items:
        key = hashlib.sha256((item["arxiv_id"] or item["report_id"]).encode()).hexdigest()[:32]
        _copy_report(item, output / "papers" / key / "index.html")
        entries[key] = {"title": item["title"], "date": item["date"], "id": item["arxiv_id"]}
    rows = []
    for key, entry in sorted(entries.items(), key=lambda pair: (pair[1]["date"], pair[0]), reverse=True):
        rows.append(f'<li><a href="papers/{key}/index.html">{html.escape(entry["title"])}</a>'
                    f'<small>{html.escape(entry["id"])} · {html.escape(entry["date"])}</small></li>')
    body = f'<main><h1>报告库</h1><p>{len(rows)} 篇论文</p><ul>{"".join(rows)}</ul></main>'
    (output / "index.html").write_text(_page("报告库 · PaperLoom", body, "assets"), encoding="utf-8")
    return entries
