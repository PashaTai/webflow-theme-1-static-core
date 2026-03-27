#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import mimetypes
import re
import shutil
import sys
import tempfile
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

import requests
from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag


DEFAULT_CONFIG = {
    "domain": "example.com",
    "csv_file": "blog-posts.csv",
    "team_csv_file": "",
    "categories_csv_file": "",
    "tags_csv_file": "",
    "export_dir": "webflow-export",
    "export_zip": "",
    "output_dir": "dist",
    "blog_slug_column": "Slug",
    "blog_title_column": "Name",
    "blog_name_column": "Name",
    "blog_intro_column": "Intro Text",
    "blog_body_column": "Post Body",
    "blog_image_column": "Main Image",
    "blog_thumb_column": "Thumbnail Image",
    "blog_meta_title_column": "Meta Title",
    "blog_meta_desc_column": "Meta Description",
    "blog_date_column": "Published On",
    "blog_author_column": "Author",
    "blog_category_column": "Category",
    "blog_tags_column": "Tags",
    "selectors": {},
}

WEBFLOW_IMAGE_HOSTS = {
    "uploads-ssl.webflow.com",
    "cdn.prod.website-files.com",
}

STATIC_ROUTE_OVERRIDES = {
    "index.html": "/",
    "about.html": "/about/",
    "alex.html": "/alex/",
    "latest-posts.html": "/blog/",
    "blog.html": "/blog/",
    "detail_posts.html": None,
    "detail_category.html": None,
    "detail_tags.html": None,
    "detail_team-members.html": None,
}

ARCHIVE_ROUTE_PREFIXES = {
    "author": "authors",
    "category": "categories",
    "tag": "tags",
}

ARCHIVE_TEMPLATE_FILENAMES = {
    "author": "detail_team-members.html",
    "category": "detail_category.html",
    "tag": "detail_tags.html",
}


class BuildError(RuntimeError):
    pass


class DetectionError(BuildError):
    def __init__(self, source_file: Path, role: str, candidates: list[Tag] | None = None):
        self.source_file = source_file
        self.role = role
        self.candidates = candidates or []
        super().__init__(self._build_message())

    def _build_message(self) -> str:
        lines = [
            f"Could not auto-detect role '{self.role}' in {self.source_file.name}.",
            "Add a selector override in config.json under selectors.",
        ]
        if self.candidates:
            lines.append("Candidate nodes:")
            for tag in self.candidates[:5]:
                lines.append(f"  - {describe_tag(tag)}")
                lines.append(f"    {compact_html(tag)}")
        return "\n".join(lines)


@dataclass
class Config:
    data: dict[str, Any]
    path: Path

    @property
    def base_dir(self) -> Path:
        return self.path.parent

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def path_for(self, key: str) -> Path | None:
        raw = self.get(key)
        if not raw:
            return None
        path = Path(raw)
        if not path.is_absolute():
            path = (self.base_dir / path).resolve()
        return path


@dataclass
class TeamMember:
    slug: str
    name: str
    role: str = ""
    avatar_url: str = ""

    @property
    def url(self) -> str:
        return archive_route("author", self.slug)


@dataclass
class Category:
    slug: str
    name: str

    @property
    def url(self) -> str:
        return archive_route("category", self.slug)


@dataclass
class TagEntity:
    slug: str
    name: str

    @property
    def url(self) -> str:
        return archive_route("tag", self.slug)


@dataclass
class Post:
    slug: str
    title: str
    name: str
    intro: str
    excerpt: str
    body_html: str
    main_image_url: str
    thumb_image_url: str
    meta_title: str
    meta_description: str
    published_at: datetime
    author_slug: str
    author_name: str
    author_avatar_url: str
    category_slug: str
    category_name: str
    tags: list[str] = field(default_factory=list)
    tag_names: list[str] = field(default_factory=list)
    main_image_local: str = ""
    thumb_image_local: str = ""
    author_avatar_local: str = ""

    @property
    def url(self) -> str:
        return f"/blog/{self.slug}/"

    @property
    def lastmod(self) -> str:
        return self.published_at.astimezone(timezone.utc).isoformat()

    @property
    def display_date(self) -> str:
        return human_date(self.published_at)


@dataclass
class TemplateTargets:
    source_file: Path
    soup: BeautifulSoup
    post_title: Tag
    post_body: Tag
    post_image: Tag | None
    post_author: Tag | None
    post_category: Tag | None
    post_date_anchor: Tag | None
    post_related_root: Tag | None
    post_related_item: Tag | None


@dataclass
class ListTemplateTargets:
    source_file: Path
    soup: BeautifulSoup
    list_root: Tag
    card_item: Tag


@dataclass
class HomeSectionTargets:
    hero_root: Tag
    hero_item: Tag
    grid_root: Tag
    grid_item: Tag
    latest_root: Tag
    latest_item: Tag
    featured_root: Tag
    featured_item: Tag


@dataclass
class ArchiveTemplateTargets:
    source_file: Path
    soup: BeautifulSoup
    archive_title: Tag
    list_root: Tag
    card_item: Tag


@dataclass
class ArchivePage:
    kind: str
    slug: str
    name: str
    url: str
    posts: list[Post]

    @property
    def lastmod(self) -> str:
        return self.posts[0].lastmod


def load_config(path: Path) -> Config:
    data = json.loads(path.read_text(encoding="utf-8"))
    merged = dict(DEFAULT_CONFIG)
    merged.update(data)
    merged["selectors"] = dict(DEFAULT_CONFIG["selectors"])
    merged["selectors"].update(data.get("selectors", {}))
    return Config(merged, path.resolve())


def read_csv_rows(path: Path | None) -> list[dict[str, str]]:
    if not path or not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes"}


def parse_webflow_datetime(value: str) -> datetime:
    cleaned = re.sub(r" \([^)]*\)$", "", value.strip())
    return datetime.strptime(cleaned, "%a %b %d %Y %H:%M:%S GMT%z")


def human_date(value: datetime) -> str:
    return value.strftime("%B %d, %Y").replace(" 0", " ")


def archive_route(kind: str, slug: str) -> str:
    prefix = ARCHIVE_ROUTE_PREFIXES[kind]
    return f"/{prefix}/{slug}/"


def slugify_filename(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._")
    return value or "asset"


def collapse_ws(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def strip_html(value: str) -> str:
    soup = BeautifulSoup(value or "", "html.parser")
    return collapse_ws(soup.get_text(" ", strip=True))


def first_paragraph_text(body_html: str) -> str:
    soup = BeautifulSoup(body_html or "", "html.parser")
    for node in soup.find_all(["p", "li"]):
        text = collapse_ws(node.get_text(" ", strip=True))
        if text and text != "\u200d":
            return text
    return collapse_ws(soup.get_text(" ", strip=True))


def truncate_text(text: str, limit: int = 180) -> str:
    text = collapse_ws(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"


def choose_excerpt(title: str, intro: str, body_html: str) -> str:
    intro_clean = collapse_ws(intro)
    if intro_clean and intro_clean.lower() != collapse_ws(title).lower():
        return intro_clean
    body_text = first_paragraph_text(body_html)
    return body_text or intro_clean or collapse_ws(title)


def resolve_column(row: dict[str, str], configured: str, fallbacks: Iterable[str] = ()) -> str:
    keys = [configured, *fallbacks]
    for key in keys:
        if key and key in row:
            return row.get(key, "") or ""
    return ""


def is_external_url(value: str) -> bool:
    parsed = urlparse(value)
    return bool(parsed.scheme and parsed.netloc)


def is_remote_webflow_image(value: str) -> bool:
    if not is_external_url(value):
        return False
    host = urlparse(value).netloc.lower()
    return any(host.endswith(domain) for domain in WEBFLOW_IMAGE_HOSTS)


def clone_tag(tag: Tag) -> Tag:
    clone_soup = BeautifulSoup(str(tag), "html.parser")
    clone = clone_soup.find()
    if clone is None:
        raise BuildError("Failed to clone HTML node")
    return clone


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def describe_tag(tag: Tag) -> str:
    parts = [tag.name]
    if tag.get("id"):
        parts.append(f"#{tag['id']}")
    classes = tag.get("class", [])
    if classes:
        parts.append("." + ".".join(classes[:4]))
    return "".join(parts)


def compact_html(tag: Tag, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", str(tag))
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def site_label_from_domain(domain: str) -> str:
    raw = domain.strip().replace("www.", "")
    if not raw:
        return "the site"
    host = raw.split("/", 1)[0].split(".", 1)[0].replace("-", " ")
    return " ".join(part.capitalize() for part in host.split())


def remove_class(tag: Tag | None, *classes: str) -> None:
    if tag is None:
        return
    current = [cls for cls in tag.get("class", []) if cls not in classes]
    if current:
        tag["class"] = current
    elif "class" in tag.attrs:
        del tag.attrs["class"]


def tag_has_class_fragment(tag: Tag, fragment: str) -> bool:
    return any(fragment in cls for cls in tag.get("class", []))


def find_all_html_files(source_root: Path) -> list[Path]:
    return sorted(source_root.glob("*.html"))


def detect_post_template_file(source_root: Path, selectors: dict[str, Any]) -> Path:
    override = selectors.get("post_template_file")
    if override:
        path = source_root / override
        if path.exists():
            return path
        raise BuildError(f"Configured post_template_file not found: {override}")

    best: tuple[int, Path | None] = (-1, None)
    for path in find_all_html_files(source_root):
        html = path.read_text(encoding="utf-8")
        score = 0
        if "detail_posts" in path.name:
            score += 10
        if "w-richtext" in html:
            score += 4
        if re.search(r"<h1[^>]*w-dyn-bind-empty", html):
            score += 3
        if "<title>|</title>" in html or "<title></title>" in html:
            score += 2
        if "w-dyn-item" in html:
            score += 1
        if score > best[0]:
            best = (score, path)
    if best[1] is None:
        raise BuildError("Could not detect the post template file.")
    return best[1]


def detect_blog_list_file(source_root: Path, selectors: dict[str, Any]) -> Path:
    override = selectors.get("post_list_file")
    if override:
        path = source_root / override
        if path.exists():
            return path
        raise BuildError(f"Configured post_list_file not found: {override}")

    best: tuple[int, Path | None] = (-1, None)
    for path in find_all_html_files(source_root):
        html = path.read_text(encoding="utf-8")
        score = 0
        if path.name in {"latest-posts.html", "blog.html"}:
            score += 8
        if "Latest Posts" in html:
            score += 4
        if "posts-collection-list-wrapper" in html:
            score += 2
        if "w-dyn-item" in html:
            score += 1
        if score > best[0]:
            best = (score, path)
    if best[1] is None:
        raise BuildError("Could not detect the blog list file.")
    return best[1]


def select_required(
    soup: BeautifulSoup | Tag,
    selector: str | None,
    role: str,
    source_file: Path,
    candidates: list[Tag] | None = None,
) -> Tag:
    if selector:
        node = soup.select_one(selector)
        if node is None:
            raise DetectionError(source_file, role, candidates)
        return node
    raise DetectionError(source_file, role, candidates)


def detect_post_template_targets(source_file: Path, selectors: dict[str, Any]) -> TemplateTargets:
    soup = BeautifulSoup(source_file.read_text(encoding="utf-8"), "html.parser")
    title_section = soup.select_one(".title-section") or soup.body
    post_title = soup.select_one(selectors.get("post_title") or "h1.w-dyn-bind-empty, h1")
    if post_title is None:
        raise DetectionError(source_file, "post_title", soup.select("h1,h2,h3"))

    post_body = soup.select_one(selectors.get("post_body") or ".w-richtext")
    if post_body is None:
        raise DetectionError(source_file, "post_body", soup.select(".w-richtext, div, article"))

    image_selector = selectors.get("post_image") or ".post-image img, .container.cc-post-image img, img.w-dyn-bind-empty"
    post_image = soup.select_one(image_selector)

    author_selector = selectors.get("post_author") or ".title-section .post-author, .post-author"
    author_candidates = [
        tag
        for tag in soup.select(author_selector)
        if tag.name in {"a", "span", "div"} and not tag_has_class_fragment(tag, "cc-top-margin")
    ]
    post_author = author_candidates[0] if author_candidates else None

    category_selector = selectors.get("post_category") or ".title-section .post-category-text, .title-section .category-link, .post-category-text"
    category_candidates = [tag for tag in soup.select(category_selector) if tag.name in {"a", "div", "span"}]
    post_category = category_candidates[0] if category_candidates else None

    related_root = None
    related_item = None
    if selectors.get("post_related_list"):
        related_root = soup.select_one(selectors["post_related_list"])
    if related_root is None:
        for candidate in soup.select(".posts-collection-list-wrapper, .w-dyn-list"):
            if candidate.find_parent(class_="footer"):
                continue
            if candidate.find_parent(class_="latest-posts"):
                related_root = candidate
                break
    if related_root is not None:
        related_item = related_root.find(attrs={"role": "listitem"})

    date_anchor = None
    if selectors.get("post_date_anchor"):
        date_anchor = soup.select_one(selectors["post_date_anchor"])
    if date_anchor is None and post_author is not None:
        date_anchor = post_author.parent if isinstance(post_author.parent, Tag) else post_author

    return TemplateTargets(
        source_file=source_file,
        soup=soup,
        post_title=post_title,
        post_body=post_body,
        post_image=post_image,
        post_author=post_author,
        post_category=post_category,
        post_date_anchor=date_anchor,
        post_related_root=related_root,
        post_related_item=related_item,
    )


def detect_blog_list_targets(source_file: Path, selectors: dict[str, Any]) -> ListTemplateTargets:
    soup = BeautifulSoup(source_file.read_text(encoding="utf-8"), "html.parser")
    list_root = None
    if selectors.get("blog_list_root"):
        list_root = soup.select_one(selectors["blog_list_root"])
    if list_root is None:
        for candidate in soup.select(".posts-collection-list-wrapper, .w-dyn-list"):
            if candidate.find_parent(class_="footer"):
                continue
            if candidate.find("a", class_="post-title") and candidate.find("img"):
                list_root = candidate
                break
    if list_root is None:
        raise DetectionError(source_file, "blog_list_root", soup.select(".w-dyn-list, .posts-collection-list-wrapper"))

    card_item = None
    if selectors.get("blog_card_item"):
        card_item = soup.select_one(selectors["blog_card_item"])
    if card_item is None:
        card_item = list_root.find(attrs={"role": "listitem"})
    if card_item is None:
        raise DetectionError(source_file, "blog_card_item", list_root.select("[role='listitem'], .w-dyn-item"))

    return ListTemplateTargets(source_file=source_file, soup=soup, list_root=list_root, card_item=card_item)


def detect_archive_template_file(source_root: Path, selectors: dict[str, Any], kind: str) -> Path:
    override = selectors.get(f"{kind}_template_file")
    if override:
        path = source_root / override
        if path.exists():
            return path
        raise BuildError(f"Configured {kind}_template_file not found: {override}")

    expected = ARCHIVE_TEMPLATE_FILENAMES[kind]
    best: tuple[int, Path | None] = (-1, None)
    for path in find_all_html_files(source_root):
        html = path.read_text(encoding="utf-8")
        score = 0
        if path.name == expected:
            score += 12
        if "posts-collection-list-wrapper" in html:
            score += 3
        if "w-dyn-item" in html:
            score += 2
        if "w-dyn-bind-empty" in html:
            score += 1
        if kind == "author" and "Posts By" in html:
            score += 4
        if kind == "category" and "Best articles in section" in html:
            score += 2
        if kind == "tag" and "Best articles in section" in html:
            score += 2
        if score > best[0]:
            best = (score, path)
    if best[1] is None:
        raise BuildError(f"Could not detect the {kind} archive template file.")
    return best[1]


def detect_archive_targets(source_file: Path, selectors: dict[str, Any], kind: str) -> ArchiveTemplateTargets:
    soup = BeautifulSoup(source_file.read_text(encoding="utf-8"), "html.parser")
    override = selectors.get(f"{kind}_archive") or {}

    title_selector = override.get("title")
    archive_title = soup.select_one(title_selector) if title_selector else None
    if archive_title is None:
        archive_title = soup.select_one("h1.w-dyn-bind-empty, h2.w-dyn-bind-empty, h3.w-dyn-bind-empty")
    if archive_title is None:
        raise DetectionError(source_file, f"{kind}_archive.title", soup.select("h1,h2,h3"))

    list_root = soup.select_one(override.get("list_root", "")) if override.get("list_root") else None
    if list_root is None:
        for candidate in soup.select(".posts-collection-list-wrapper, .w-dyn-list"):
            if candidate.find_parent(class_="footer"):
                continue
            item = candidate.find(attrs={"role": "listitem"})
            if item and item.find("img") and item.find(["h1", "h2", "h3", "h4"]):
                list_root = candidate
                break
    if list_root is None:
        raise DetectionError(source_file, f"{kind}_archive.list_root", soup.select(".w-dyn-list, .posts-collection-list-wrapper"))

    card_item = soup.select_one(override.get("card_item", "")) if override.get("card_item") else None
    if card_item is None:
        card_item = list_root.find(attrs={"role": "listitem"})
    if card_item is None:
        raise DetectionError(source_file, f"{kind}_archive.card_item", list_root.select("[role='listitem'], .w-dyn-item"))

    return ArchiveTemplateTargets(
        source_file=source_file,
        soup=soup,
        archive_title=archive_title,
        list_root=list_root,
        card_item=card_item,
    )


def detect_home_sections(soup: BeautifulSoup, source_file: Path, selectors: dict[str, Any]) -> HomeSectionTargets:
    override = selectors.get("home_sections") or {}
    if override:
        sections: dict[str, tuple[Tag, Tag]] = {}
        for name in ("hero", "grid", "latest", "featured"):
            config = override.get(name)
            if not config:
                raise BuildError(f"selectors.home_sections.{name} is required when home_sections override is used.")
            if isinstance(config, str):
                root = soup.select_one(config)
                item = root.find(attrs={"role": "listitem"}) if root else None
            else:
                root = soup.select_one(config.get("root", ""))
                item = soup.select_one(config.get("card_item", "")) if config.get("card_item") else None
                if item is None and root is not None:
                    item = root.find(attrs={"role": "listitem"})
            if root is None or item is None:
                raise DetectionError(source_file, f"home_sections.{name}", soup.select(".w-dyn-list"))
            sections[name] = (root, item)
        return HomeSectionTargets(
            hero_root=sections["hero"][0],
            hero_item=sections["hero"][1],
            grid_root=sections["grid"][0],
            grid_item=sections["grid"][1],
            latest_root=sections["latest"][0],
            latest_item=sections["latest"][1],
            featured_root=sections["featured"][0],
            featured_item=sections["featured"][1],
        )

    roots: list[tuple[Tag, Tag]] = []
    for root in soup.select(".w-dyn-list"):
        if root.find_parent(class_="footer"):
            continue
        item = root.find(attrs={"role": "listitem"})
        if item is None:
            continue
        if not item.find(["h1", "h2", "h3"]) or not item.find("img"):
            continue
        roots.append((root, item))
    if len(roots) < 4:
        raise DetectionError(source_file, "home_sections", [root for root, _ in roots])
    hero, grid, latest, featured = roots[:4]
    return HomeSectionTargets(
        hero_root=hero[0],
        hero_item=hero[1],
        grid_root=grid[0],
        grid_item=grid[1],
        latest_root=latest[0],
        latest_item=latest[1],
        featured_root=featured[0],
        featured_item=featured[1],
    )


def detect_team_section(soup: BeautifulSoup, source_file: Path, selectors: dict[str, Any]) -> tuple[Tag, Tag]:
    list_root = None
    if selectors.get("team_list_root"):
        list_root = soup.select_one(selectors["team_list_root"])
    if list_root is None:
        for candidate in soup.select(".w-dyn-list"):
            if candidate.find_parent(class_="footer"):
                continue
            if candidate.find(class_=re.compile("team-member-name")):
                list_root = candidate
                break
    if list_root is None:
        raise DetectionError(source_file, "team_list_root", soup.select(".w-dyn-list"))

    card_item = None
    if selectors.get("team_card_item"):
        card_item = soup.select_one(selectors["team_card_item"])
    if card_item is None:
        card_item = list_root.find(attrs={"role": "listitem"})
    if card_item is None:
        raise DetectionError(source_file, "team_card_item", list_root.select("[role='listitem'], .w-dyn-item"))
    return list_root, card_item


def detect_footer_category_roots(soup: BeautifulSoup, selectors: dict[str, Any]) -> list[tuple[Tag, Tag]]:
    roots: list[tuple[Tag, Tag]] = []
    footer = soup.select_one(".footer")
    if footer is None:
        return roots

    override = selectors.get("footer_category_roots")
    candidates: list[Tag] = []
    if override:
        if isinstance(override, str):
            candidates = footer.select(override)
        else:
            for selector in override:
                candidates.extend(footer.select(selector))
    else:
        for candidate in footer.select(".w-dyn-list"):
            if candidate.find(class_="dropdown-link-text") or candidate.find(class_="link-footer"):
                candidates.append(candidate)

    for root in candidates:
        item = root.find(attrs={"role": "listitem"})
        if item is None:
            continue
        roots.append((root, item))
    return roots


def set_text(tag: Tag | None, text: str) -> None:
    if tag is None:
        return
    tag.clear()
    tag.append(NavigableString(text))


def replace_with_text_node(soup: BeautifulSoup, tag: Tag | None, text: str, new_name: str = "span") -> Tag | None:
    if tag is None:
        return None
    replacement = soup.new_tag(new_name)
    for attr, value in tag.attrs.items():
        if attr == "href":
            continue
        replacement[attr] = value
    replacement.string = text
    tag.replace_with(replacement)
    return replacement


def copy_tag_attrs(source: Tag, target: Tag, drop: set[str] | None = None) -> None:
    blocked = drop or set()
    for attr, value in source.attrs.items():
        if attr in blocked:
            continue
        target[attr] = value


def set_link_or_text(
    soup: BeautifulSoup,
    tag: Tag | None,
    text: str,
    href: str | None,
    fallback_name: str = "span",
) -> Tag | None:
    if tag is None:
        return None
    if href:
        if tag.name != "a":
            replacement = soup.new_tag("a")
            copy_tag_attrs(tag, replacement)
            replacement["href"] = href
            replacement.string = text
            tag.replace_with(replacement)
            return replacement
        set_text(tag, text)
        tag["href"] = href
        return tag
    if tag.name == "a":
        return replace_with_text_node(soup, tag, text, fallback_name)
    set_text(tag, text)
    return tag


def set_nested_link_or_text(
    soup: BeautifulSoup,
    tag: Tag | None,
    text: str,
    href: str | None,
    fallback_name: str = "span",
) -> Tag | None:
    if tag is None:
        return None
    parent = tag.parent if isinstance(tag.parent, Tag) else None
    if parent is not None and parent.name == "a":
        set_text(tag, text)
        if href:
            parent["href"] = href
            return parent
        return replace_with_text_node(soup, parent, text, fallback_name)
    return set_link_or_text(soup, tag, text, href, fallback_name)


def wrap_with_link(soup: BeautifulSoup, tag: Tag | None, href: str | None) -> Tag | None:
    if tag is None or not href:
        return tag
    parent = tag.parent if isinstance(tag.parent, Tag) else None
    if parent is not None and parent.name == "a":
        parent["href"] = href
        return parent
    wrapper = soup.new_tag("a")
    wrapper["href"] = href
    tag.wrap(wrapper)
    return wrapper


def local_asset_path(raw_path: str) -> str | None:
    if not raw_path:
        return None
    if raw_path.startswith(("#", "mailto:", "tel:", "javascript:")):
        return None
    parsed = urlparse(raw_path)
    if parsed.scheme and parsed.netloc:
        return None
    path = parsed.path or ""
    if not path:
        return None
    if path.startswith("/"):
        return path
    if path.startswith("./"):
        path = path[2:]
    return "/" + path.lstrip("/")


class AssetManager:
    def __init__(self, dist_dir: Path, domain: str):
        self.dist_dir = dist_dir
        self.domain = domain.strip()
        self.session = requests.Session()
        self.download_cache: dict[str, str] = {}

    def close(self) -> None:
        self.session.close()

    def download_remote_image(self, url: str) -> str:
        cached = self.download_cache.get(url)
        if cached:
            return cached

        ensure_dir(self.dist_dir / "images" / "blog")
        parsed = urlparse(url)
        base_name = slugify_filename(Path(unquote(parsed.path)).name)
        stem = Path(base_name).stem or "image"
        suffix = Path(base_name).suffix
        if not suffix:
            suffix = ".jpg"
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
        filename = f"{stem}-{digest}{suffix}"
        out_path = self.dist_dir / "images" / "blog" / filename
        response = self.session.get(url, timeout=45)
        response.raise_for_status()
        if not suffix and response.headers.get("content-type"):
            suffix = mimetypes.guess_extension(response.headers["content-type"].split(";")[0].strip()) or ".bin"
        out_path.write_bytes(response.content)
        local = f"/images/blog/{filename}"
        self.download_cache[url] = local
        return local

    def fetch_missing_site_asset(self, local_path: str) -> bool:
        if not self.domain:
            return False
        parsed = urlparse(local_path)
        path = parsed.path if parsed.scheme else local_path
        path = "/" + path.lstrip("/")
        destination = self.dist_dir / path.lstrip("/")
        if destination.exists():
            return True
        ensure_dir(destination.parent)
        url = f"https://{self.domain}{path}"
        response = self.session.get(url, timeout=45)
        if response.status_code != 200:
            return False
        destination.write_bytes(response.content)
        return True


def build_lookups(config: Config) -> tuple[dict[str, TeamMember], dict[str, Category], dict[str, TagEntity]]:
    teams: dict[str, TeamMember] = {}
    for row in read_csv_rows(config.path_for("team_csv_file")):
        slug = resolve_column(row, "Slug", [])
        if not slug:
            continue
        teams[slug] = TeamMember(
            slug=slug,
            name=resolve_column(row, "Name", []),
            role=resolve_column(row, "Role", []),
            avatar_url=resolve_column(row, "Avatar", []),
        )

    categories: dict[str, Category] = {}
    for row in read_csv_rows(config.path_for("categories_csv_file")):
        slug = resolve_column(row, "Slug", [])
        if not slug:
            continue
        categories[slug] = Category(slug=slug, name=resolve_column(row, "Name", []))

    tags: dict[str, TagEntity] = {}
    for row in read_csv_rows(config.path_for("tags_csv_file")):
        slug = resolve_column(row, "Slug", [])
        if not slug:
            continue
        tags[slug] = TagEntity(slug=slug, name=resolve_column(row, "Name", []))

    return teams, categories, tags


def load_posts(config: Config, teams: dict[str, TeamMember], categories: dict[str, Category], tags: dict[str, TagEntity]) -> list[Post]:
    csv_path = config.path_for("csv_file")
    if csv_path is None or not csv_path.exists():
        raise BuildError(f"Posts CSV not found: {config.get('csv_file')}")
    rows = read_csv_rows(csv_path)
    posts: list[Post] = []

    for row in rows:
        if truthy(row.get("Archived")) or truthy(row.get("Draft")):
            continue

        slug = resolve_column(row, config.get("blog_slug_column"), ["Slug"])
        if not slug:
            continue
        title = resolve_column(row, config.get("blog_title_column"), [config.get("blog_name_column"), "Title", "Name"]).strip()
        name = resolve_column(row, config.get("blog_name_column"), ["Name", "Title"]).strip() or title
        body_html = resolve_column(row, config.get("blog_body_column"), ["Post Body", "Post Content"])
        intro = resolve_column(row, config.get("blog_intro_column"), ["Intro Text"]).strip()
        author_slug = resolve_column(row, config.get("blog_author_column"), ["Author"]).strip()
        category_slug = resolve_column(row, config.get("blog_category_column"), ["Category"]).strip()
        tag_values = [
            value.strip()
            for value in resolve_column(row, config.get("blog_tags_column"), ["Tags"]).split(",")
            if value.strip()
        ]

        team = teams.get(author_slug)
        category = categories.get(category_slug)
        excerpt = choose_excerpt(title, intro, body_html)
        meta_title = resolve_column(row, config.get("blog_meta_title_column"), []).strip() or title
        meta_description = resolve_column(row, config.get("blog_meta_desc_column"), []).strip() or truncate_text(excerpt, 170)
        published_raw = resolve_column(row, config.get("blog_date_column"), ["Published On", "Created On"])
        published_at = parse_webflow_datetime(published_raw)

        posts.append(
            Post(
                slug=slug,
                title=title or name,
                name=name or title,
                intro=intro,
                excerpt=excerpt,
                body_html=body_html,
                main_image_url=resolve_column(row, config.get("blog_image_column"), ["Main Image", "Article Header Image"]).strip(),
                thumb_image_url=resolve_column(row, config.get("blog_thumb_column"), ["Thumbnail Image", "Article Thumbnail"]).strip(),
                meta_title=meta_title,
                meta_description=meta_description,
                published_at=published_at,
                author_slug=author_slug,
                author_name=team.name if team and team.name else author_slug,
                author_avatar_url=team.avatar_url if team else "",
                category_slug=category_slug,
                category_name=category.name if category and category.name else category_slug,
                tags=tag_values,
                tag_names=[tags[tag].name if tag in tags and tags[tag].name else tag for tag in tag_values],
            )
        )

    posts.sort(key=lambda post: (post.published_at, post.slug), reverse=True)
    return posts


def ensure_entity_lookups(
    posts: list[Post],
    teams: dict[str, TeamMember],
    categories: dict[str, Category],
    tags: dict[str, TagEntity],
) -> tuple[dict[str, TeamMember], dict[str, Category], dict[str, TagEntity]]:
    merged_teams = dict(teams)
    merged_categories = dict(categories)
    merged_tags = dict(tags)

    for post in posts:
        if post.author_slug and post.author_slug not in merged_teams:
            merged_teams[post.author_slug] = TeamMember(slug=post.author_slug, name=post.author_name)
        if post.category_slug and post.category_slug not in merged_categories:
            merged_categories[post.category_slug] = Category(slug=post.category_slug, name=post.category_name)
        for slug, name in zip(post.tags, post.tag_names):
            if slug and slug not in merged_tags:
                merged_tags[slug] = TagEntity(slug=slug, name=name or slug)

    return merged_teams, merged_categories, merged_tags


def group_posts_by_entity(posts: list[Post]) -> tuple[dict[str, list[Post]], dict[str, list[Post]], dict[str, list[Post]]]:
    authors: dict[str, list[Post]] = {}
    categories: dict[str, list[Post]] = {}
    tags: dict[str, list[Post]] = {}

    for post in posts:
        if post.author_slug:
            authors.setdefault(post.author_slug, []).append(post)
        if post.category_slug:
            categories.setdefault(post.category_slug, []).append(post)
        for slug in post.tags:
            if slug:
                tags.setdefault(slug, []).append(post)

    return authors, categories, tags


def strip_dynamic_markup(node: Tag) -> None:
    nodes = [node, *list(node.find_all(True))]
    for tag in nodes:
        classes = [
            cls
            for cls in tag.get("class", [])
            if cls not in {"w-dyn-bind-empty", "w-dyn-list", "w-dyn-items", "w-dyn-item"}
        ]
        if classes:
            tag["class"] = classes
        elif "class" in tag.attrs:
            del tag.attrs["class"]


def fill_standard_card(
    soup: BeautifulSoup,
    card: Tag,
    post: Post,
    include_excerpt: bool = False,
    include_date: bool = False,
) -> None:
    category_href = archive_route("category", post.category_slug) if post.category_slug else None
    author_href = archive_route("author", post.author_slug) if post.author_slug else None

    image_link = card.select_one("a.posts-image") or next((a for a in card.find_all("a") if a.find("img")), None)
    if image_link is not None:
        image_link["href"] = post.url

    img = card.find("img")
    if img is not None:
        img["src"] = post.thumb_image_local or post.main_image_local
        img["alt"] = post.title

    title_link = card.select_one("a.post-title") or next(
        (a for a in card.find_all("a") if a.find(["h1", "h2", "h3", "h4"])),
        None,
    )
    if title_link is not None:
        title_link["href"] = post.url
    title_node = card.find(["h1", "h2", "h3", "h4"])
    set_text(title_node, post.title)

    category_tag = card.select_one(".category-link")
    if category_tag is not None:
        set_link_or_text(soup, category_tag, post.category_name, category_href)

    author_tag = next(
        (
            tag
            for tag in card.select(".post-author")
            if tag.name in {"a", "span", "div"} and not tag_has_class_fragment(tag, "cc-top-margin")
        ),
        None,
    )
    if author_tag is not None:
        set_link_or_text(soup, author_tag, post.author_name, author_href)

    if include_excerpt:
        existing = card.select_one(".post-excerpt")
        if existing is None:
            insert_after = title_link or title_node
            if insert_after is not None:
                excerpt = soup.new_tag("p")
                excerpt["class"] = ["post-excerpt"]
                excerpt.string = truncate_text(post.excerpt, 170)
                insert_after.insert_after(excerpt)
        else:
            set_text(existing, truncate_text(post.excerpt, 170))

    if include_date:
        date_tag = card.select_one(".post-date")
        if date_tag is None:
            author_block = card.select_one(".post-author-text") or card
            date_tag = soup.new_tag("div")
            date_tag["class"] = ["post-date"]
            author_block.append(date_tag)
        set_text(date_tag, post.display_date)

    strip_dynamic_markup(card)


def fill_hero_card(soup: BeautifulSoup, card: Tag, post: Post) -> None:
    category_href = archive_route("category", post.category_slug) if post.category_slug else None
    author_href = archive_route("author", post.author_slug) if post.author_slug else None

    image_link = card.select_one("a.top-post-image") or next((a for a in card.find_all("a") if a.find("img")), None)
    if image_link is not None:
        image_link["href"] = post.url
    img = card.find("img")
    if img is not None:
        img["src"] = post.main_image_local or post.thumb_image_local
        img["alt"] = post.title

    title_link = card.select_one("a.top-post-link-block") or next(
        (a for a in card.find_all("a") if a.find(["h1", "h2", "h3", "h4"])),
        None,
    )
    if title_link is not None:
        title_link["href"] = post.url
    title_node = card.find(["h1", "h2", "h3", "h4"])
    set_text(title_node, post.title)

    paragraph = card.find("p")
    if paragraph is not None:
        set_text(paragraph, truncate_text(post.excerpt, 260))

    category_tag = card.select_one(".category-link")
    if category_tag is not None:
        set_link_or_text(soup, category_tag, post.category_name, category_href)

    author_tag = next(
        (
            tag
            for tag in card.select(".post-author")
            if tag.name in {"a", "span", "div"} and not tag_has_class_fragment(tag, "cc-top-margin")
        ),
        None,
    )
    if author_tag is not None:
        set_link_or_text(soup, author_tag, post.author_name, author_href)

    strip_dynamic_markup(card)


def populate_repeated_list(
    soup: BeautifulSoup,
    list_root: Tag,
    item_template: Tag,
    items: list[Any],
    renderer,
) -> None:
    container = list_root.find(attrs={"role": "list"}) or list_root
    template_html = str(item_template)
    for existing in list(container.find_all(attrs={"role": "listitem"}, recursive=False)):
        existing.decompose()
    for item in items:
        clone = BeautifulSoup(template_html, "html.parser").find()
        if clone is None:
            raise BuildError("Failed to clone repeated list item template")
        renderer(soup, clone, item)
        container.append(clone)
    strip_dynamic_markup(list_root)


def fill_footer_categories(
    soup: BeautifulSoup,
    roots: list[tuple[Tag, Tag]],
    categories: list[Category],
    linkable_slugs: set[str],
) -> None:
    for root, template in roots:
        container = root.find(attrs={"role": "list"}) or root
        template_html = str(template)
        for existing in list(container.find_all(attrs={"role": "listitem"}, recursive=False)):
            existing.decompose()
        for category in categories:
            item = BeautifulSoup(template_html, "html.parser").find()
            if item is None:
                raise BuildError("Failed to clone footer category item template")
            link = item.find(["a", "span", "div"])
            if link is not None:
                href = category.url if category.slug in linkable_slugs else None
                set_link_or_text(soup, link, category.name, href)
            strip_dynamic_markup(item)
            container.append(item)
        strip_dynamic_markup(root)


def fill_team_section(
    soup: BeautifulSoup,
    list_root: Tag,
    item_template: Tag,
    teams: list[TeamMember],
    asset_manager: AssetManager,
    linkable_slugs: set[str],
) -> None:
    container = list_root.find(attrs={"role": "list"}) or list_root
    template_html = str(item_template)
    for existing in list(container.find_all(attrs={"role": "listitem"}, recursive=False)):
        existing.decompose()
    for member in teams:
        item = BeautifulSoup(template_html, "html.parser").find()
        if item is None:
            raise BuildError("Failed to clone team item template")
        img = item.find("img")
        if img is not None:
            local_avatar = ""
            if member.avatar_url:
                local_avatar = asset_manager.download_remote_image(member.avatar_url)
            if local_avatar:
                img["src"] = local_avatar
                img["alt"] = member.name
            else:
                img.decompose()
        name_node = item.select_one(".team-member-name")
        role_node = item.select_one(".team-member-role")
        image_node = item.select_one(".team-image")
        href = member.url if member.slug in linkable_slugs else None
        set_text(name_node, member.name)
        set_text(role_node, member.role)
        wrap_with_link(soup, image_node, href)
        wrap_with_link(soup, name_node, href)
        strip_dynamic_markup(item)
        container.append(item)
    strip_dynamic_markup(list_root)


def assign_post_assets(posts: list[Post], asset_manager: AssetManager) -> None:
    for post in posts:
        if post.main_image_url:
            post.main_image_local = asset_manager.download_remote_image(post.main_image_url)
        if post.thumb_image_url:
            post.thumb_image_local = asset_manager.download_remote_image(post.thumb_image_url)
        if not post.thumb_image_local:
            post.thumb_image_local = post.main_image_local
        if not post.main_image_local:
            post.main_image_local = post.thumb_image_local
        if post.author_avatar_url:
            post.author_avatar_local = asset_manager.download_remote_image(post.author_avatar_url)


def update_meta(soup: BeautifulSoup, name: str, value: str, attr: str = "name") -> None:
    tag = soup.find("meta", attrs={attr: name})
    if tag is None:
        tag = soup.new_tag("meta")
        tag[attr] = name
        if soup.head is None:
            raise BuildError("HTML page has no <head> element")
        soup.head.append(tag)
    tag["content"] = value


def set_page_title(soup: BeautifulSoup, value: str) -> None:
    if soup.title is None:
        if soup.head is None:
            raise BuildError("HTML page has no <head> element")
        title = soup.new_tag("title")
        title.string = value
        soup.head.append(title)
    else:
        soup.title.string = value


def detect_site_name(domain: str, soups: Iterable[BeautifulSoup]) -> str:
    for soup in soups:
        title = collapse_ws(soup.title.get_text(" ", strip=True) if soup.title else "")
        if "|" in title:
            suffix = collapse_ws(title.split("|", 1)[1])
            if suffix:
                return suffix
        if title:
            return title
    return site_label_from_domain(domain)


def archive_meta(kind: str, name: str, site_name: str) -> tuple[str, str]:
    title = f"{name} | {site_name}"
    if kind == "author":
        description = f"Posts by {name} at {site_name}."
    elif kind == "category":
        description = f"Best articles in {name} at {site_name}."
    else:
        description = f"Posts tagged {name} at {site_name}."
    return title, description


def populate_archive_page(
    archive: ArchivePage,
    targets: ArchiveTemplateTargets,
    site_name: str,
) -> BeautifulSoup:
    soup = BeautifulSoup(str(targets.soup), "html.parser")
    title_node = soup.select_one(css_path_from_original(targets.archive_title))
    list_root = soup.select_one(css_path_from_original(targets.list_root))
    card_item = soup.select_one(css_path_from_original(targets.card_item))
    if title_node is None or list_root is None or card_item is None:
        raise BuildError(f"{archive.kind} archive targets could not be re-selected after cloning.")

    page_title, description = archive_meta(archive.kind, archive.name, site_name)
    set_page_title(soup, page_title)
    update_meta(soup, "description", description)
    update_meta(soup, "og:title", page_title, "property")
    update_meta(soup, "og:description", description, "property")
    update_meta(soup, "twitter:title", page_title, "property")
    update_meta(soup, "twitter:description", description, "property")
    set_text(title_node, archive.name)

    populate_repeated_list(
        soup,
        list_root,
        card_item,
        archive.posts,
        lambda page_soup, card, item: fill_standard_card(page_soup, card, item, include_excerpt=False, include_date=False),
    )
    return soup


def populate_post_page(
    post: Post,
    targets: TemplateTargets,
    related_posts: list[Post],
) -> BeautifulSoup:
    soup = BeautifulSoup(str(targets.soup), "html.parser")

    title_node = soup.select_one(css_path_from_original(targets.post_title))
    body_node = soup.select_one(css_path_from_original(targets.post_body))
    image_node = soup.select_one(css_path_from_original(targets.post_image)) if targets.post_image else None
    author_node = soup.select_one(css_path_from_original(targets.post_author)) if targets.post_author else None
    category_node = soup.select_one(css_path_from_original(targets.post_category)) if targets.post_category else None
    date_anchor = soup.select_one(css_path_from_original(targets.post_date_anchor)) if targets.post_date_anchor else None
    related_root = soup.select_one(css_path_from_original(targets.post_related_root)) if targets.post_related_root else None
    related_item = soup.select_one(css_path_from_original(targets.post_related_item)) if targets.post_related_item else None

    set_page_title(soup, post.meta_title)
    update_meta(soup, "description", post.meta_description)
    update_meta(soup, "og:title", post.meta_title, "property")
    update_meta(soup, "og:description", post.meta_description, "property")
    update_meta(soup, "twitter:title", post.meta_title, "property")
    update_meta(soup, "twitter:description", post.meta_description, "property")
    if post.main_image_local:
        update_meta(soup, "og:image", post.main_image_local, "property")
        update_meta(soup, "twitter:image", post.main_image_local, "property")

    set_text(title_node, post.title)

    if body_node is None:
        raise BuildError("Post body target disappeared after cloning the template.")
    body_node.clear()
    fragment = BeautifulSoup(post.body_html or "", "html.parser")
    for child in list(fragment.contents):
        body_node.append(child)
    strip_dynamic_markup(body_node)

    if image_node is not None:
        if post.main_image_local:
            image_node["src"] = post.main_image_local
            image_node["alt"] = post.title
        else:
            image_wrapper = image_node.parent if isinstance(image_node.parent, Tag) else image_node
            image_wrapper.decompose()

    category_href = archive_route("category", post.category_slug) if post.category_slug else None
    author_href = archive_route("author", post.author_slug) if post.author_slug else None

    if category_node is not None:
        set_nested_link_or_text(soup, category_node, post.category_name, category_href)

    if author_node is not None:
        set_link_or_text(soup, author_node, post.author_name, author_href)

    author_image_wrapper = soup.select_one(".author-image-wrapper")
    if author_image_wrapper is not None:
        author_image_wrapper.clear()
        if post.author_avatar_local:
            avatar_parent = author_image_wrapper
            if author_href:
                avatar_parent = soup.new_tag("a")
                avatar_parent["href"] = author_href
                author_image_wrapper.append(avatar_parent)
            avatar = soup.new_tag("img")
            avatar["src"] = post.author_avatar_local
            avatar["alt"] = post.author_name
            avatar_parent.append(avatar)

    if date_anchor is not None:
        date_tag = date_anchor.select_one(".post-date") if isinstance(date_anchor, Tag) else None
        if date_tag is None:
            date_tag = soup.new_tag("div")
            date_tag["class"] = ["post-date"]
            if isinstance(date_anchor, Tag):
                date_anchor.append(date_tag)
        set_text(date_tag, post.display_date)

    if related_root is not None and related_item is not None:
        populate_repeated_list(
            soup,
            related_root,
            related_item,
            related_posts,
            lambda page_soup, card, related: fill_standard_card(page_soup, card, related, include_excerpt=False, include_date=False),
        )
    elif related_root is not None:
        related_root.decompose()

    return soup


def css_path_from_original(tag: Tag | None) -> str | None:
    if tag is None:
        return None
    path: list[str] = []
    current: Tag | None = tag
    while current is not None and current.name not in {"[document]", "html"}:
        selector = current.name
        if current.get("id"):
            selector += f"#{current['id']}"
            path.append(selector)
            break
        classes = current.get("class", [])
        if classes:
            selector += "." + ".".join(classes[:3])
        siblings = []
        if current.parent is not None:
            siblings = [child for child in current.parent.find_all(current.name, recursive=False)]
        if len(siblings) > 1:
            index = siblings.index(current) + 1
            selector += f":nth-of-type({index})"
        path.append(selector)
        parent = current.parent
        current = parent if isinstance(parent, Tag) else None
    return " > ".join(reversed(path))


def populate_blog_index(soup: BeautifulSoup, targets: ListTemplateTargets, posts: list[Post]) -> BeautifulSoup:
    page = BeautifulSoup(str(soup), "html.parser")
    list_root = page.select_one(css_path_from_original(targets.list_root))
    card_item = page.select_one(css_path_from_original(targets.card_item))
    if list_root is None or card_item is None:
        raise BuildError("Blog list targets could not be re-selected after cloning.")
    populate_repeated_list(
        page,
        list_root,
        card_item,
        posts,
        lambda page_soup, card, post: fill_standard_card(page_soup, card, post, include_excerpt=True, include_date=True),
    )
    return page


def populate_homepage(
    soup: BeautifulSoup,
    sections: HomeSectionTargets,
    posts: list[Post],
) -> BeautifulSoup:
    page = BeautifulSoup(str(soup), "html.parser")

    hero_root = page.select_one(css_path_from_original(sections.hero_root))
    hero_item = page.select_one(css_path_from_original(sections.hero_item))
    grid_root = page.select_one(css_path_from_original(sections.grid_root))
    grid_item = page.select_one(css_path_from_original(sections.grid_item))
    latest_root = page.select_one(css_path_from_original(sections.latest_root))
    latest_item = page.select_one(css_path_from_original(sections.latest_item))
    featured_root = page.select_one(css_path_from_original(sections.featured_root))
    featured_item = page.select_one(css_path_from_original(sections.featured_item))
    if not all([hero_root, hero_item, grid_root, grid_item, latest_root, latest_item, featured_root, featured_item]):
        raise BuildError("Home section targets could not be re-selected after cloning.")

    used: set[str] = set()

    hero_post = posts[0]
    used.add(hero_post.slug)
    populate_repeated_list(page, hero_root, hero_item, [hero_post], fill_hero_card)

    next_three = [post for post in posts if post.slug not in used][:3]
    used.update(post.slug for post in next_three)
    populate_repeated_list(page, grid_root, grid_item, next_three, lambda page_soup, card, post: fill_standard_card(page_soup, card, post))

    next_four = [post for post in posts if post.slug not in used][:4]
    used.update(post.slug for post in next_four)
    populate_repeated_list(page, latest_root, latest_item, next_four, lambda page_soup, card, post: fill_standard_card(page_soup, card, post))

    featured_candidates = [post for post in posts if post.slug not in used and "featured" in post.tags]
    featured_posts = featured_candidates[:2]
    if len(featured_posts) < 2:
        fallback = [post for post in posts if post.slug not in used and post.slug not in {item.slug for item in featured_posts}]
        featured_posts.extend(fallback[: 2 - len(featured_posts)])
    populate_repeated_list(page, featured_root, featured_item, featured_posts, lambda page_soup, card, post: fill_standard_card(page_soup, card, post))

    return page


def remove_webflow_badges(soup: BeautifulSoup) -> None:
    for badge in soup.select(".w-webflow-badge"):
        badge.decompose()


def remove_dyn_empty_blocks(soup: BeautifulSoup) -> None:
    for block in soup.select(".w-dyn-empty"):
        block.decompose()


def normalize_logo_links(soup: BeautifulSoup) -> None:
    for anchor in soup.select("a.logo"):
        anchor["href"] = "/"


def rewrite_srcset(value: str) -> str:
    parts = []
    for raw in value.split(","):
        piece = raw.strip()
        if not piece:
            continue
        if " " in piece:
            url, descriptor = piece.rsplit(" ", 1)
            rewritten = rewrite_local_url(url)
            parts.append(f"{rewritten} {descriptor}")
        else:
            parts.append(rewrite_local_url(piece))
    return ", ".join(parts)


def rewrite_local_url(value: str) -> str:
    if not value:
        return value
    if value.startswith(("#", "mailto:", "tel:", "javascript:")):
        return value
    parsed = urlparse(value)
    if parsed.scheme and parsed.netloc:
        return value
    path = parsed.path
    if not path:
        return value

    clean_path = path.lstrip("./")
    if clean_path in {"index", "index/"}:
        return "/"
    if clean_path in STATIC_ROUTE_OVERRIDES:
        route = STATIC_ROUTE_OVERRIDES[clean_path]
        if route is None:
            return "#"
        return route

    if clean_path.endswith(".html"):
        stem = Path(clean_path).stem
        return "/" if stem == "index" else f"/{stem}/"

    if clean_path.startswith("/"):
        return clean_path
    return "/" + clean_path.lstrip("/")


def rewrite_internal_links(soup: BeautifulSoup) -> None:
    for tag in soup.find_all(True):
        if tag.has_attr("href"):
            tag["href"] = rewrite_local_url(tag["href"])
        if tag.has_attr("src"):
            src = tag["src"]
            if not is_external_url(src):
                tag["src"] = rewrite_local_url(src)
        if tag.has_attr("srcset"):
            tag["srcset"] = rewrite_srcset(tag["srcset"])


def localize_webflow_images(soup: BeautifulSoup, asset_manager: AssetManager) -> None:
    for tag in soup.find_all(["img", "source"]):
        src = tag.get("src")
        if src and is_remote_webflow_image(src):
            tag["src"] = asset_manager.download_remote_image(src)
        srcset = tag.get("srcset")
        if srcset:
            parts = []
            changed = False
            for raw in srcset.split(","):
                piece = raw.strip()
                if not piece:
                    continue
                if " " in piece:
                    url, descriptor = piece.rsplit(" ", 1)
                else:
                    url, descriptor = piece, ""
                if is_remote_webflow_image(url):
                    url = asset_manager.download_remote_image(url)
                    changed = True
                parts.append(" ".join([url, descriptor]).strip())
            if changed:
                tag["srcset"] = ", ".join(parts)


def convert_non_generated_links(soup: BeautifulSoup) -> None:
    for anchor in list(soup.find_all("a")):
        href = anchor.get("href", "")
        if href in {"#", "/detail_category/", "/detail_tags/", "/detail_team-members/"}:
            if "logo" in anchor.get("class", []):
                anchor["href"] = "/"
                continue
            replace_with_text_node(soup, anchor, collapse_ws(anchor.get_text(" ", strip=True)), "span")
            continue
        if href in {"/detail_category.html", "/detail_tags.html", "/detail_team-members.html"}:
            replace_with_text_node(soup, anchor, collapse_ws(anchor.get_text(" ", strip=True)), "span")
            continue


def repair_missing_local_assets(soup: BeautifulSoup, dist_dir: Path, asset_manager: AssetManager) -> None:
    def exists_or_fetch(local: str) -> bool:
        target = dist_dir / local.lstrip("/")
        if target.exists():
            return True
        return asset_manager.fetch_missing_site_asset(local)

    for img in list(soup.find_all("img")):
        local = local_asset_path(img.get("src", ""))
        if not local or not Path(local).suffix:
            continue
        if not exists_or_fetch(local):
            img.decompose()

    for source in list(soup.find_all("source")):
        src = source.get("src", "")
        local = local_asset_path(src) if src else None
        if local and Path(local).suffix and not exists_or_fetch(local):
            source.decompose()
            continue
        srcset = source.get("srcset")
        if not srcset:
            continue
        entries = [piece.strip() for piece in srcset.split(",") if piece.strip()]
        keep_entries: list[str] = []
        for entry in entries:
            if " " in entry:
                url, descriptor = entry.rsplit(" ", 1)
            else:
                url, descriptor = entry, ""
            local_url = local_asset_path(url)
            if not local_url or not Path(local_url).suffix or exists_or_fetch(local_url):
                keep_entries.append(" ".join([url, descriptor]).strip())
        if keep_entries:
            source["srcset"] = ", ".join(keep_entries)
        else:
            source.decompose()

    for anchor in list(soup.find_all("a")):
        local = local_asset_path(anchor.get("href", ""))
        if not local or not Path(local).suffix:
            continue
        if exists_or_fetch(local):
            continue
        text = collapse_ws(anchor.get_text(" ", strip=True)) or Path(local).name
        replace_with_text_node(soup, anchor, text, "span")


def strip_dynamic_classes_globally(soup: BeautifulSoup) -> None:
    for tag in soup.find_all(True):
        classes = [
            cls
            for cls in tag.get("class", [])
            if cls not in {"w-dyn-bind-empty", "w-dyn-list", "w-dyn-items", "w-dyn-item"}
        ]
        if classes:
            tag["class"] = classes
        elif "class" in tag.attrs:
            del tag.attrs["class"]


def serialize_html(soup: BeautifulSoup) -> str:
    strip_dynamic_classes_globally(soup)
    html = str(soup)
    if not html.lower().startswith("<!doctype"):
        html = "<!DOCTYPE html>\n" + html
    return html


def write_route(dist_dir: Path, route: str, html: str) -> Path:
    if route == "/":
        output_path = dist_dir / "index.html"
    else:
        output_path = dist_dir / route.strip("/") / "index.html"
    ensure_dir(output_path.parent)
    output_path.write_text(html, encoding="utf-8")
    return output_path


def copy_source_assets(source_root: Path, dist_dir: Path) -> None:
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)
    for entry in source_root.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.suffix.lower() == ".html":
            continue
        target = dist_dir / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target)
        else:
            shutil.copy2(entry, target)


def collect_static_pages(source_root: Path, post_template: Path, blog_list: Path) -> list[Path]:
    pages = []
    for path in find_all_html_files(source_root):
        if path == post_template or path == blog_list:
            continue
        route = STATIC_ROUTE_OVERRIDES.get(path.name)
        if route is None and path.name.startswith("detail_"):
            continue
        pages.append(path)
    return pages


def route_for_source_file(path: Path) -> str | None:
    if path.name in STATIC_ROUTE_OVERRIDES:
        return STATIC_ROUTE_OVERRIDES[path.name]
    if path.suffix.lower() == ".html":
        return f"/{path.stem}/"
    return None


def build_archive_pages(
    teams: dict[str, TeamMember],
    categories: dict[str, Category],
    tags: dict[str, TagEntity],
    author_posts: dict[str, list[Post]],
    category_posts: dict[str, list[Post]],
    tag_posts: dict[str, list[Post]],
) -> tuple[list[ArchivePage], list[ArchivePage], list[ArchivePage]]:
    author_pages = [
        ArchivePage(kind="author", slug=slug, name=teams[slug].name or slug, url=teams[slug].url, posts=items)
        for slug, items in author_posts.items()
        if slug in teams and items
    ]
    category_pages = [
        ArchivePage(kind="category", slug=slug, name=categories[slug].name or slug, url=categories[slug].url, posts=items)
        for slug, items in category_posts.items()
        if slug in categories and items
    ]
    tag_pages = [
        ArchivePage(kind="tag", slug=slug, name=tags[slug].name or slug, url=tags[slug].url, posts=items)
        for slug, items in tag_posts.items()
        if slug in tags and items
    ]
    return author_pages, category_pages, tag_pages


def build_sitemap(dist_dir: Path, domain: str, static_lastmods: dict[str, str], posts: list[Post]) -> None:
    urlset = ET.Element("urlset", attrib={"xmlns": "http://www.sitemaps.org/schemas/sitemap/0.9"})

    def add_url(path: str, lastmod: str) -> None:
        url = ET.SubElement(urlset, "url")
        loc = ET.SubElement(url, "loc")
        loc.text = f"https://{domain.rstrip('/')}{path}"
        last = ET.SubElement(url, "lastmod")
        last.text = lastmod

    for path, lastmod in static_lastmods.items():
        add_url(path, lastmod)
    for post in posts:
        add_url(post.url, post.lastmod)

    tree = ET.ElementTree(urlset)
    ET.indent(tree, space="  ")
    tree.write(dist_dir / "sitemap.xml", encoding="utf-8", xml_declaration=True)


def build_robots_txt(dist_dir: Path, domain: str) -> None:
    content = f"User-agent: *\nAllow: /\n\nSitemap: https://{domain.rstrip('/')}/sitemap.xml\n"
    (dist_dir / "robots.txt").write_text(content, encoding="utf-8")


def apply_css_overrides(dist_dir: Path) -> None:
    css_dir = dist_dir / "css"
    if not css_dir.exists():
        return

    preferred = [path for path in sorted(css_dir.glob("*.css")) if path.name not in {"normalize.css", "webflow.css", "components.css"}]
    targets = preferred or [path for path in sorted(css_dir.glob("*.css")) if path.name != "normalize.css"]
    if not targets:
        return

    override = (
        "\n/* Generated static-site overrides */\n"
        ".post-author-text .post-date {\n"
        "  margin-left: 10px;\n"
        "}\n"
    )
    for path in targets:
        content = path.read_text(encoding="utf-8")
        if "Generated static-site overrides" in content:
            continue
        path.write_text(content.rstrip() + override, encoding="utf-8")


def build_caddyfile(dist_dir: Path, domain: str) -> None:
    content = f"""{domain} {{
    root * /var/www/{domain}
    file_server
    try_files {{path}}/index.html {{path}}.html {{path}}
    encode gzip

    @trailing_slash path_regexp ^(.+)/$
    redir @trailing_slash {{re.1}} permanent
}}
"""
    (dist_dir / "Caddyfile").write_text(content, encoding="utf-8")


def resolve_source_root(config: Config, stack: ExitStack) -> tuple[Path, dict[str, str]]:
    export_dir = config.path_for("export_dir")
    if export_dir and export_dir.exists() and export_dir.is_dir():
        timestamps = {
            path.name: datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
            for path in find_all_html_files(export_dir)
        }
        return export_dir, timestamps

    export_zip = config.path_for("export_zip")
    if export_zip is None or not export_zip.exists():
        zip_candidates = sorted(config.base_dir.glob("*.zip"))
        if len(zip_candidates) == 1:
            export_zip = zip_candidates[0]
        else:
            raise BuildError("Could not find export_dir or a single Webflow ZIP to build from.")

    tmpdir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    with zipfile.ZipFile(export_zip) as archive:
        archive.extractall(tmpdir)
        timestamps = {}
        for member in archive.infolist():
            if member.filename.endswith(".html"):
                dt = datetime(*member.date_time, tzinfo=timezone.utc)
                timestamps[Path(member.filename).name] = dt.isoformat()
    return tmpdir, timestamps


def audit_generated_output(dist_dir: Path, domain: str, asset_manager: AssetManager) -> None:
    missing_assets: set[str] = set()
    errors: list[str] = []

    robots_path = dist_dir / "robots.txt"
    if not robots_path.exists():
        errors.append(f"{robots_path}: missing robots.txt")
    else:
        robots_text = robots_path.read_text(encoding="utf-8")
        if "Disallow:" in robots_text:
            errors.append(f"{robots_path}: robots.txt unexpectedly contains Disallow")
        expected_sitemap = f"Sitemap: https://{domain.rstrip('/')}/sitemap.xml"
        if expected_sitemap not in robots_text:
            errors.append(f"{robots_path}: robots.txt is missing sitemap declaration")

    for html_path in sorted(dist_dir.rglob("*.html")):
        html = html_path.read_text(encoding="utf-8")
        if "w-dyn-bind-empty" in html:
            errors.append(f"{html_path}: still contains w-dyn-bind-empty")
        if 'href="#"' in html:
            errors.append(f"{html_path}: still contains href=\"#\"")
        if 'src=""' in html:
            errors.append(f"{html_path}: still contains src=\"\"")
        if any(host in html for host in WEBFLOW_IMAGE_HOSTS):
            errors.append(f"{html_path}: still references remote Webflow image URLs")
        if re.search(r'href="/?detail_[^"]+\.html"', html):
            errors.append(f"{html_path}: still links to detail_*.html")
        if 'href="/latest-posts/' in html or 'href="latest-posts.html"' in html:
            errors.append(f"{html_path}: still links to latest-posts.html")

        soup = BeautifulSoup(html, "html.parser")
        for tag in soup.find_all(True):
            for attr in ("href", "src"):
                value = tag.get(attr)
                local = local_asset_path(value) if value else None
                if not local:
                    continue
                if attr == "href" and local.endswith("/"):
                    target = dist_dir / local.strip("/") / "index.html"
                    if local == "/":
                        target = dist_dir / "index.html"
                    if not target.exists():
                        errors.append(f"{html_path}: missing route target {local}")
                    continue
                if attr == "href" and not Path(local).suffix:
                    target = dist_dir / local.strip("/")
                    if not target.exists():
                        errors.append(f"{html_path}: missing local target {local}")
                    continue
                target = dist_dir / local.lstrip("/")
                if not target.exists():
                    missing_assets.add(local)

    for local in sorted(missing_assets):
        if not asset_manager.fetch_missing_site_asset(local):
            errors.append(f"Missing asset in export and live site: {local}")

    if errors:
        raise BuildError("Build audit failed:\n" + "\n".join(f"- {line}" for line in errors))


def render_static_page(
    source_file: Path,
    posts: list[Post],
    categories: list[Category],
    teams: list[TeamMember],
    selectors: dict[str, Any],
    asset_manager: AssetManager,
    linkable_author_slugs: set[str],
    linkable_category_slugs: set[str],
) -> BeautifulSoup:
    soup = BeautifulSoup(source_file.read_text(encoding="utf-8"), "html.parser")
    if source_file.name == "index.html":
        sections = detect_home_sections(soup, source_file, selectors)
        soup = populate_homepage(soup, sections, posts)
    elif source_file.name == "about.html":
        list_root, item_template = detect_team_section(soup, source_file, selectors)
        fill_team_section(soup, list_root, item_template, teams, asset_manager, linkable_author_slugs)

    footer_roots = detect_footer_category_roots(soup, selectors)
    if footer_roots and categories:
        fill_footer_categories(soup, footer_roots, categories, linkable_category_slugs)

    return soup


def build_site(config: Config, domain_override: str | None = None) -> None:
    selectors = config.get("selectors", {})
    domain = (domain_override or config.get("domain") or "").strip()
    if not domain:
        raise BuildError("Config must define a domain or you must pass --domain.")

    dist_dir = config.path_for("output_dir")
    if dist_dir is None:
        raise BuildError("Config must define output_dir.")

    teams_lookup, categories_lookup, tags_lookup = build_lookups(config)
    posts = load_posts(config, teams_lookup, categories_lookup, tags_lookup)
    if not posts:
        raise BuildError("No published posts found in the CSV.")
    teams_lookup, categories_lookup, tags_lookup = ensure_entity_lookups(posts, teams_lookup, categories_lookup, tags_lookup)
    author_posts, category_posts, tag_posts = group_posts_by_entity(posts)
    author_pages, category_pages, tag_pages = build_archive_pages(
        teams_lookup,
        categories_lookup,
        tags_lookup,
        author_posts,
        category_posts,
        tag_posts,
    )
    linkable_author_slugs = set(author_posts)
    linkable_category_slugs = set(category_posts)

    with ExitStack() as stack:
        source_root, source_timestamps = resolve_source_root(config, stack)
        asset_manager = AssetManager(dist_dir, domain)
        stack.callback(asset_manager.close)

        post_template_file = detect_post_template_file(source_root, selectors)
        blog_list_file = detect_blog_list_file(source_root, selectors)
        post_targets = detect_post_template_targets(post_template_file, selectors)
        blog_targets = detect_blog_list_targets(blog_list_file, selectors)
        author_targets = detect_archive_targets(detect_archive_template_file(source_root, selectors, "author"), selectors, "author") if author_pages else None
        category_targets = detect_archive_targets(detect_archive_template_file(source_root, selectors, "category"), selectors, "category") if category_pages else None
        tag_targets = detect_archive_targets(detect_archive_template_file(source_root, selectors, "tag"), selectors, "tag") if tag_pages else None
        site_name = detect_site_name(
            domain,
            [
                post_targets.soup,
                blog_targets.soup,
                *( [author_targets.soup] if author_targets else [] ),
                *( [category_targets.soup] if category_targets else [] ),
                *( [tag_targets.soup] if tag_targets else [] ),
            ],
        )

        copy_source_assets(source_root, dist_dir)
        apply_css_overrides(dist_dir)
        assign_post_assets(posts, asset_manager)

        static_lastmods: dict[str, str] = {}

        blog_index_soup = populate_blog_index(blog_targets.soup, blog_targets, posts)
        footer_roots = detect_footer_category_roots(blog_index_soup, selectors)
        if footer_roots and categories_lookup:
            fill_footer_categories(blog_index_soup, footer_roots, list(categories_lookup.values()), linkable_category_slugs)
        remove_webflow_badges(blog_index_soup)
        remove_dyn_empty_blocks(blog_index_soup)
        localize_webflow_images(blog_index_soup, asset_manager)
        rewrite_internal_links(blog_index_soup)
        normalize_logo_links(blog_index_soup)
        convert_non_generated_links(blog_index_soup)
        repair_missing_local_assets(blog_index_soup, dist_dir, asset_manager)
        write_route(dist_dir, "/blog/", serialize_html(blog_index_soup))
        static_lastmods["/blog/"] = source_timestamps.get(blog_list_file.name, datetime.now(timezone.utc).isoformat())

        for post in posts:
            related = [item for item in posts if item.slug != post.slug][:2]
            post_soup = populate_post_page(post, post_targets, related)
            footer_roots = detect_footer_category_roots(post_soup, selectors)
            if footer_roots and categories_lookup:
                fill_footer_categories(post_soup, footer_roots, list(categories_lookup.values()), linkable_category_slugs)
            remove_webflow_badges(post_soup)
            remove_dyn_empty_blocks(post_soup)
            localize_webflow_images(post_soup, asset_manager)
            rewrite_internal_links(post_soup)
            normalize_logo_links(post_soup)
            convert_non_generated_links(post_soup)
            repair_missing_local_assets(post_soup, dist_dir, asset_manager)
            write_route(dist_dir, post.url, serialize_html(post_soup))

        for archives, targets in ((author_pages, author_targets), (category_pages, category_targets), (tag_pages, tag_targets)):
            if not archives or targets is None:
                continue
            for archive in archives:
                archive_soup = populate_archive_page(archive, targets, site_name)
                footer_roots = detect_footer_category_roots(archive_soup, selectors)
                if footer_roots and categories_lookup:
                    fill_footer_categories(archive_soup, footer_roots, list(categories_lookup.values()), linkable_category_slugs)
                remove_webflow_badges(archive_soup)
                remove_dyn_empty_blocks(archive_soup)
                localize_webflow_images(archive_soup, asset_manager)
                rewrite_internal_links(archive_soup)
                normalize_logo_links(archive_soup)
                convert_non_generated_links(archive_soup)
                repair_missing_local_assets(archive_soup, dist_dir, asset_manager)
                write_route(dist_dir, archive.url, serialize_html(archive_soup))
                static_lastmods[archive.url] = archive.lastmod

        for source_file in collect_static_pages(source_root, post_template_file, blog_list_file):
            route = route_for_source_file(source_file)
            if route is None:
                continue
            page = render_static_page(
                source_file=source_file,
                posts=posts,
                categories=list(categories_lookup.values()),
                teams=list(teams_lookup.values()),
                selectors=selectors,
                asset_manager=asset_manager,
                linkable_author_slugs=linkable_author_slugs,
                linkable_category_slugs=linkable_category_slugs,
            )
            remove_webflow_badges(page)
            remove_dyn_empty_blocks(page)
            localize_webflow_images(page, asset_manager)
            rewrite_internal_links(page)
            normalize_logo_links(page)
            convert_non_generated_links(page)
            repair_missing_local_assets(page, dist_dir, asset_manager)
            write_route(dist_dir, route, serialize_html(page))
            static_lastmods[route] = source_timestamps.get(source_file.name, datetime.now(timezone.utc).isoformat())

        if "/" not in static_lastmods:
            static_lastmods["/"] = source_timestamps.get("index.html", datetime.now(timezone.utc).isoformat())

        build_sitemap(dist_dir, domain, static_lastmods, posts)
        build_robots_txt(dist_dir, domain)
        build_caddyfile(dist_dir, domain)
        audit_generated_output(dist_dir, domain, asset_manager)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a static site from a Webflow export and CMS CSVs.")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--domain", default="", help="Override domain for sitemap.xml and Caddyfile")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    config_path = Path(args.config).resolve()
    if not config_path.exists():
        print(f"Config not found: {config_path}", file=sys.stderr)
        return 1
    try:
        config = load_config(config_path)
        build_site(config, domain_override=args.domain or None)
    except BuildError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except requests.RequestException as exc:
        print(f"Network error while downloading assets: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
