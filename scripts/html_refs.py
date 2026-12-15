"""HTML reference scanning, analysis and rewriting (no network).

analyze_html() finds every LOCAL reference (img / source / srcset / audio /
video / poster / CSS url() / style="" url() / link[stylesheet] / script[src] /
a[href] / embed / object ...). apply_rewrites() swaps them for Lexiang URLs.

<video> handling:
  * a <video> element with at least one local source becomes ONE block that is
    replaced as a whole: an <iframe> of the Lexiang video entry page (default,
    plays inline inside the Lexiang HTML preview) or a link card (--video-embed card)
  * a <video> with only external sources is left alone (a local poster is still
    rewritten in place)
"""
from __future__ import annotations

import base64
import hashlib
import html as html_mod
import json
import mimetypes
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

IMAGE_ASSET_EXTS = {".png", ".jpg", ".jpeg", ".gif"}
IMAGE_CONVERT_EXTS = {".webp", ".bmp", ".svg", ".tif", ".tiff", ".ico", ".avif", ".heic"}
AUDIO_ASSET_EXTS = {".mp3", ".wav", ".ogg"}
AUDIO_CONVERT_EXTS = {".m4a", ".aac", ".flac", ".opus", ".wma", ".amr"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v", ".ogv", ".avi", ".mkv", ".wmv", ".flv"}

REWRITE_MARKER = "<!-- rewritten by upload-html-assets-to-lexiang: local references replaced with Lexiang links -->\n"


def extract_title(html_text: str, html_path: Path) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
    if match:
        title = re.sub(r"\s+", " ", html_mod.unescape(match.group(1))).strip()
        if title:
            return title
    match = re.search(r"<h1[^>]*>(.*?)</h1>", html_text, re.IGNORECASE | re.DOTALL)
    if match:
        title = re.sub(r"<[^>]+>", "", match.group(1)).strip()
        if title:
            return html_mod.unescape(title)
    return html_path.stem


@dataclass
class Tag:
    start: int
    end: int
    name: str
    raw: str
    closing: bool
    self_closing: bool


@dataclass
class Content:
    start: int
    end: int
    name: str


RAWTEXT_TAGS = {"script", "style", "textarea", "title"}
TAG_HEAD_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9:-]*)")


def scan_html(html_text: str) -> tuple[list[Tag], list[Content]]:
    tags: list[Tag] = []
    contents: list[Content] = []
    i = 0
    n = len(html_text)
    while i < n:
        j = html_text.find("<", i)
        if j < 0:
            break
        if html_text.startswith("<!--", j):
            k = html_text.find("-->", j + 4)
            i = k + 3 if k >= 0 else n
            continue
        if html_text.startswith("<![CDATA[", j):
            k = html_text.find("]]>", j + 9)
            i = k + 3 if k >= 0 else n
            continue
        if html_text.startswith("<!", j) or html_text.startswith("<?", j):
            k = html_text.find(">", j)
            i = k + 1 if k >= 0 else n
            continue
        m = TAG_HEAD_RE.match(html_text, j)
        if not m:
            i = j + 1
            continue
        closing = m.group(1) == "/"
        name = m.group(2).lower()
        k = m.end()
        quote = ""
        while k < n:
            ch = html_text[k]
            if quote:
                if ch == quote:
                    quote = ""
            else:
                if ch in "\"'":
                    quote = ch
                elif ch == ">":
                    break
            k += 1
        end = k + 1 if k < n else n
        raw = html_text[j:end]
        self_closing = raw.rstrip(">").rstrip().endswith("/")
        tag = Tag(j, end, name, raw, closing, self_closing)
        tags.append(tag)
        i = end
        if not closing and not self_closing and name in RAWTEXT_TAGS:
            close_re = re.compile(r"</" + re.escape(name) + r"\s*>", re.IGNORECASE)
            cm = close_re.search(html_text, i)
            if cm:
                contents.append(Content(i, cm.start(), name))
                i = cm.start()
    return tags, contents


ATTR_RE = re.compile(
    r"""(?P<name>[a-zA-Z_:][-a-zA-Z0-9_:.]*)(?:\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<uq>[^\s"'=<>`]+)))?"""
)


@dataclass
class Attr:
    name: str
    value: str
    value_start: int  # absolute offset in html (or -1 when attr has no value)
    value_end: int
    quote: str


def parse_attrs(tag: Tag) -> list[Attr]:
    raw = tag.raw
    m = TAG_HEAD_RE.match(raw)
    pos = m.end() if m else 1
    attrs: list[Attr] = []
    for am in ATTR_RE.finditer(raw, pos):
        name = am.group("name").lower()
        if am.group("dq") is not None:
            value, vs, ve, quote = am.group("dq"), am.start("dq"), am.end("dq"), '"'
        elif am.group("sq") is not None:
            value, vs, ve, quote = am.group("sq"), am.start("sq"), am.end("sq"), "'"
        elif am.group("uq") is not None:
            value, vs, ve, quote = am.group("uq"), am.start("uq"), am.end("uq"), ""
        else:
            value, vs, ve, quote = "", -1, -1, ""
        attrs.append(Attr(name, value, tag.start + vs if vs >= 0 else -1, tag.start + ve if ve >= 0 else -1, quote))
    return attrs


def is_external_ref(url: str) -> bool:
    lower = url.strip().lower()
    if not lower:
        return True
    if lower.startswith(("http://", "https://", "//", "data:", "#", "mailto:", "tel:", "javascript:", "blob:", "about:")):
        return True
    if lower.startswith("{{") or lower.startswith("${"):
        return True
    if lower.startswith("/"):  # server-absolute path, not a file next to the HTML
        return True
    return False


def clean_ref_path(url: str) -> tuple[str, str]:
    """Split a local URL into (path_without_query_fragment, fragment)."""
    raw = url.strip()
    fragment = ""
    if "#" in raw:
        raw, fragment = raw.split("#", 1)
        fragment = "#" + fragment
    if "?" in raw:
        raw = raw.split("?", 1)[0]
    return raw, fragment


def resolve_local(base_dir: Path, ref_path: str) -> Path | None:
    decoded = urllib.parse.unquote(ref_path).replace("\\", "/")
    candidates = [decoded]
    if decoded.startswith("/"):
        candidates.insert(0, decoded.lstrip("/"))
    for item in candidates:
        try:
            candidate = (base_dir / item).resolve()
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def classify_path(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in IMAGE_ASSET_EXTS or ext in IMAGE_CONVERT_EXTS:
        return "image"
    if ext in AUDIO_ASSET_EXTS or ext in AUDIO_CONVERT_EXTS:
        return "audio"
    if ext in VIDEO_EXTS:
        return "video"
    return "other"


CSS_URL_RE = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)'"\s]+))\s*\)""", re.IGNORECASE)


def _css_url_group(m: re.Match) -> tuple[str, int, int]:
    for gi in (1, 2, 3):
        if m.group(gi) is not None:
            return m.group(gi), m.start(gi), m.end(gi)
    return "", m.start(), m.start()


@dataclass
class Resource:
    key: str  # absolute resolved path, or MISSING::<base>::<ref>
    ref_display: str
    path: Path | None
    kind: str  # image | audio | video | other | missing
    size: int = 0
    sha: str = ""
    missing: bool = False
    roles: list[str] = field(default_factory=list)
    # filled during upload
    asset: dict | None = None
    kb_entry: dict | None = None


@dataclass
class Use:
    """One rewrite location in the original HTML."""

    role: str
    res_key: str
    start: int
    end: int
    attr_quote: str = '"'
    fragment: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class VideoBlock:
    start: int
    end: int
    sources: list[str]  # resource keys (local only)
    poster: str = ""  # resource key
    title_hint: str = ""
    width: int = 0
    height: int = 0


@dataclass
class Analysis:
    resources: dict[str, Resource]
    uses: list[Use]
    video_blocks: list[VideoBlock]
    css_files: dict[str, dict]  # key -> {path, text, uses: [(start, end, res_key, fragment)]}
    js_files: dict[str, str]  # key -> js text

    @property
    def has_local_refs(self) -> bool:
        return bool(self.resources or self.css_files or self.js_files)


def _add_resource(analysis: Analysis, base_dir: Path, raw_url: str, role: str) -> tuple[str, str]:
    ref_path, fragment = clean_ref_path(raw_url)
    resolved = resolve_local(base_dir, ref_path) if ref_path else None
    if resolved is not None:
        key = str(resolved)
        res = analysis.resources.setdefault(
            key, Resource(key=key, ref_display=ref_path, path=resolved, kind=classify_path(resolved)))
    else:
        key = f"MISSING::{base_dir}::{ref_path}"
        res = analysis.resources.setdefault(
            key, Resource(key=key, ref_display=ref_path, path=None, kind="missing", missing=True))
    if role not in res.roles:
        res.roles.append(role)
    return key, fragment


def _local_value(attr: Attr | None) -> str:
    if attr and attr.value and not is_external_ref(attr.value):
        return attr.value
    return ""


def _collect_css_urls(analysis: Analysis, css_text: str, base_dir: Path, offset: int) -> list[tuple[int, int, str, str]]:
    found = []
    for m in CSS_URL_RE.finditer(css_text):
        raw_url, gs, ge = _css_url_group(m)
        if is_external_ref(raw_url):
            continue
        key, fragment = _add_resource(analysis, base_dir, raw_url, "css_url")
        found.append((offset + gs, offset + ge, key, fragment))
    return found


def analyze_html(html_text: str, html_dir: Path) -> Analysis:
    tags, contents = scan_html(html_text)
    analysis = Analysis(resources={}, uses=[], video_blocks=[], css_files={}, js_files={})

    # <style> blocks
    for content in contents:
        if content.name == "style":
            css_text = html_text[content.start:content.end]
            for gs, ge, key, frag in _collect_css_urls(analysis, css_text, html_dir, content.start):
                analysis.uses.append(Use("css_url", key, gs, ge, '"', frag))

    # <video> blocks that have at least one LOCAL source -> replaced as a whole
    video_ranges: list[tuple[int, int]] = []
    for idx, tag in enumerate(tags):
        if tag.name != "video" or tag.closing:
            continue
        close_tag = None
        if not tag.self_closing:
            for other in tags[idx + 1:]:
                if other.name == "video" and other.closing:
                    close_tag = other
                    break
        attrs = {a.name: a for a in parse_attrs(tag)}
        local_sources = [v for v in [_local_value(attrs.get("src"))] if v]
        if close_tag:
            for other in tags[idx + 1:]:
                if other.start >= close_tag.start:
                    break
                if other.name == "source" and not other.closing:
                    value = _local_value({a.name: a for a in parse_attrs(other)}.get("src"))
                    if value:
                        local_sources.append(value)
        if not local_sources:
            continue  # external video: keep it, poster handled as a normal attribute below
        block = VideoBlock(start=tag.start, end=close_tag.end if close_tag else tag.end, sources=[])
        for value in local_sources:
            block.sources.append(_add_resource(analysis, html_dir, value, "video")[0])
        poster = _local_value(attrs.get("poster"))
        if poster:
            block.poster = _add_resource(analysis, html_dir, poster, "poster")[0]
        block.title_hint = (
            (attrs.get("title").value if attrs.get("title") else "")
            or (attrs.get("aria-label").value if attrs.get("aria-label") else "")
            or ""
        ).strip()
        for dim in ("width", "height"):
            attr = attrs.get(dim)
            if attr and attr.value.strip().isdigit():
                setattr(block, dim, int(attr.value.strip()))
        analysis.video_blocks.append(block)
        video_ranges.append((block.start, block.end))

    def inside_video_block(pos: int) -> bool:
        return any(s <= pos < e for s, e in video_ranges)

    single_attrs = {
        "img": ("src",),
        "source": ("src",),
        "audio": ("src",),
        "video": ("poster",),
        "track": ("src",),
        "embed": ("src",),
        "input": ("src",),
        "object": ("data",),
    }

    for tag in tags:
        if tag.closing or inside_video_block(tag.start):
            continue
        attrs = parse_attrs(tag)
        by_name = {a.name: a for a in attrs}

        style_attr = by_name.get("style")
        if style_attr and style_attr.value and "url(" in style_attr.value.lower() and style_attr.value_start >= 0:
            for gs, ge, key, frag in _collect_css_urls(analysis, style_attr.value, html_dir, style_attr.value_start):
                analysis.uses.append(Use("css_url", key, gs, ge, '"', frag))

        if tag.name == "link":
            rel = (by_name["rel"].value if by_name.get("rel") else "").lower()
            href = by_name.get("href")
            value = _local_value(href)
            if not value:
                continue
            if "stylesheet" in rel:
                resolved = resolve_local(html_dir, clean_ref_path(value)[0])
                if resolved is not None:
                    try:
                        css_text = resolved.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        css_text = ""
                    key = str(resolved)
                    entry = analysis.css_files.setdefault(key, {"path": resolved, "text": css_text, "uses": []})
                    if not entry["uses"]:
                        entry["uses"] = _collect_css_urls(analysis, css_text, resolved.parent, 0)
                    analysis.uses.append(Use("link_css", key, tag.start, tag.end))
                else:
                    key = _add_resource(analysis, html_dir, value, "link_css_missing")[0]
                    analysis.uses.append(Use("link_css", key, tag.start, tag.end))
            elif href.value_start >= 0:  # icon / preload etc. pointing at a local image
                resolved = resolve_local(html_dir, clean_ref_path(value)[0])
                if resolved is not None and classify_path(resolved) in ("image", "audio"):
                    key, frag = _add_resource(analysis, html_dir, value, "link_href")
                    analysis.uses.append(Use("link_href", key, href.value_start, href.value_end, href.quote, frag,
                                             {"tag_start": tag.start, "tag_end": tag.end, "tag_name": "link"}))
            continue

        if tag.name == "script":
            value = _local_value(by_name.get("src"))
            if not value:
                continue
            resolved = resolve_local(html_dir, clean_ref_path(value)[0])
            if resolved is not None:
                try:
                    analysis.js_files[str(resolved)] = resolved.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    analysis.js_files[str(resolved)] = ""
                end = tag.end
                for other in tags:
                    if other.start >= tag.end and other.name == "script" and other.closing:
                        if html_text[tag.end:other.start].strip() == "":
                            end = other.end
                        break
                analysis.uses.append(Use("script_src", str(resolved), tag.start, end))
            else:
                key = _add_resource(analysis, html_dir, value, "script_missing")[0]
                analysis.uses.append(Use("script_src", key, tag.start, tag.end))
            continue

        if tag.name == "a":
            href = by_name.get("href")
            value = _local_value(href)
            if value and href.value_start >= 0:
                key, frag = _add_resource(analysis, html_dir, value, "a_href")
                analysis.uses.append(Use("a_href", key, href.value_start, href.value_end, href.quote, frag))
            continue

        for attr_name in single_attrs.get(tag.name, ()):
            a = by_name.get(attr_name)
            if not _local_value(a) or a.value_start < 0:
                continue
            role = f"{tag.name}_{attr_name}"
            key, frag = _add_resource(analysis, html_dir, a.value, role)
            analysis.uses.append(Use(role, key, a.value_start, a.value_end, a.quote, frag,
                                     {"tag_start": tag.start, "tag_end": tag.end, "tag_name": tag.name}))

        if tag.name in ("img", "source"):
            srcset = by_name.get("srcset")
            if srcset and srcset.value and srcset.value_start >= 0:
                items = []
                for chunk in srcset.value.split(","):
                    parts = chunk.strip().split()
                    if not parts:
                        continue
                    url, desc = parts[0], " ".join(parts[1:])
                    if is_external_ref(url):
                        items.append(("external", url, desc))
                    else:
                        items.append((_add_resource(analysis, html_dir, url, "srcset")[0], url, desc))
                analysis.uses.append(Use("srcset", "", srcset.value_start, srcset.value_end, srcset.quote, "",
                                         {"items": items}))

    for res in analysis.resources.values():
        if res.path is None:
            continue
        try:
            data = res.path.read_bytes()
        except OSError:
            res.missing, res.path, res.kind = True, None, "missing"
            continue
        res.size = len(data)
        res.sha = hashlib.sha256(data).hexdigest()
    return analysis


# --------------------------------------------------------------------------- #
# Snippets
# --------------------------------------------------------------------------- #
def _esc(value: str) -> str:
    return html_mod.escape(value, quote=True)


def escape_attr_value(value: str, quote: str) -> str:
    escaped = _esc(value)
    return escaped.replace("&#x27;", "'") if quote == "'" else escaped


def missing_placeholder(ref: str) -> str:
    return (
        '<span style="display:inline-block;padding:3px 8px;border:1px dashed #d1242f;border-radius:4px;'
        f'color:#d1242f;font-size:12px;">{html_mod.escape(f"[资源缺失：{ref} — 源文件不存在，已跳过]")}</span>'
    )


def video_iframe_html(embed_url: str, label: str, width: int = 0, height: int = 0) -> str:
    """Embed the Lexiang video entry via its player-only page
    /pages/<id>/iframe?ui_page_topbar=0&ui_ai_panel=0&ui_page_footer=0&ui_space_sidebar=0.
    The HTML preview runs on *.html-sandbox.lexiang-app.com; a lexiangla.com
    iframe there carries the viewer's login and plays inline."""
    max_width = f"{max(width, 480)}px" if width else "800px"
    ratio = width / height if width and height and 0.4 <= width / height <= 2.6 else 16 / 10
    aspect = f"{ratio:.4f}".rstrip("0").rstrip(".")
    return (
        # NB: no loading="lazy" — inside a CSS transform:scale() deck Chromium may never load a lazy iframe
        f'<iframe class="lx-video-embed" src="{_esc(embed_url)}" title="{_esc(label)}" '
        'allow="autoplay; fullscreen; picture-in-picture" allowfullscreen '
        f'style="display:block;width:100%;max-width:{max_width};aspect-ratio:{aspect};'
        'border:1px solid #e5e8ec;border-radius:8px;background:#fff;"></iframe>'
    )


def video_card_html(label: str, page_url: str, poster_url: str = "") -> str:
    """Link card fallback (--video-embed card), e.g. when the HTML is viewed outside Lexiang."""
    if page_url:
        link = f'href="{_esc(page_url)}" target="_blank" rel="noopener"'
        sub, cursor = "视频已上传到乐享知识库，点击在乐享中播放", "pointer"
    else:
        link, sub, cursor = "", "视频未上传，请在本地查看", "default"
    if poster_url:
        thumb = (f'<img src="{_esc(poster_url)}" alt="" '
                 'style="width:96px;height:54px;object-fit:cover;border-radius:4px;flex:none;">')
    else:
        thumb = ('<span style="width:48px;height:48px;border-radius:50%;background:#0969da;color:#fff;'
                 'display:flex;align-items:center;justify-content:center;font-size:20px;flex:none;">▶</span>')
    return (
        f'<a class="lx-video-ref" {link} style="display:flex;align-items:center;gap:12px;max-width:560px;'
        'padding:12px 14px;margin:12px 0;border:1px solid #d0d7de;border-left:4px solid #1a73ff;border-radius:8px;'
        f'background:#f6f8fa;color:#1f2328;text-decoration:none;cursor:{cursor};'
        "font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;\">"
        f"{thumb}"
        '<span style="display:flex;flex-direction:column;gap:2px;min-width:0;">'
        f'<span style="font-size:14px;font-weight:600;color:#0969da;word-break:break-all;">{html_mod.escape(label)}</span>'
        f'<span style="font-size:12px;color:#59636e;">{sub}</span>'
        "</span></a>"
    )


# --------------------------------------------------------------------------- #
# Rewriting
# --------------------------------------------------------------------------- #
# mapping[res_key] = {missing, ref_display, path, embed_url, kb_url}
_EMBED_ROLES = {"img_src", "srcset", "audio_src", "source_src", "video_poster", "css_url", "link_href"}
_LINK_ROLES = {"a_href", "object_data", "embed_src", "track_src", "input_src"}
_TAG_ROLES = {"img", "source", "audio", "video", "embed", "track", "input", "object"}


def rewrite_css(css_text: str, uses: list[tuple[int, int, str, str]], mapping: dict) -> str:
    out = css_text
    for start, end, res_key, fragment in sorted(uses, key=lambda x: x[0], reverse=True):
        info = mapping.get(res_key, {})
        if info.get("embed_url"):
            out = out[:start] + info["embed_url"] + fragment + out[end:]
        elif info.get("missing"):
            out = out[:start] + out[end:]
    return out


def apply_rewrites(html_text: str, analysis: Analysis, mapping: dict, video_embed: str = "iframe") -> str:
    edits: list[tuple[int, int, str]] = []
    for use in analysis.uses:
        info = mapping.get(use.res_key, {})
        quote = use.attr_quote or '"'
        if use.role == "srcset":
            items = []
            for key, url, desc in use.extra.get("items", []):
                new_url = url if key == "external" else mapping.get(key, {}).get("embed_url", "")
                if new_url:
                    items.append(f"{new_url} {desc}".strip())
            edits.append((use.start, use.end, escape_attr_value(", ".join(items), quote)))
        elif use.role == "link_css":
            css = analysis.css_files.get(use.res_key)
            if css is None:
                edits.append((use.start, use.end, f"<!-- 资源缺失：{info.get('ref_display', '')} -->"))
            else:
                text = rewrite_css(css["text"], css["uses"], mapping).replace("</style", "<\\/style")
                edits.append((use.start, use.end, "<style>\n" + text + "\n</style>"))
        elif use.role == "script_src":
            if use.res_key in analysis.js_files:
                js = analysis.js_files[use.res_key].replace("</script", "<\\/script")
                edits.append((use.start, use.end, "<script>\n" + js + "\n</script>"))
            else:
                edits.append((use.start, use.end, "<!-- 资源缺失：本地脚本不存在，已跳过 -->"))
        elif info.get("missing"):
            if use.role == "a_href":
                edits.append((use.start, use.end, "#"))
            elif use.role == "css_url":
                edits.append((use.start, use.end, ""))
            elif use.extra.get("tag_name") in _TAG_ROLES:
                edits.append((use.extra["tag_start"], use.extra["tag_end"], missing_placeholder(info.get("ref_display", ""))))
        else:
            if use.role in _LINK_ROLES:
                url = info.get("kb_url") or info.get("embed_url") or ""
            elif use.role in _EMBED_ROLES:
                url = info.get("embed_url") or ""
            else:
                url = ""
            if url:
                value = url + (use.fragment or "")
                edits.append((use.start, use.end, value if use.role == "css_url" else escape_attr_value(value, quote)))

    for block in analysis.video_blocks:
        info = mapping.get(block.sources[0], {}) if block.sources else {}
        if info.get("missing"):
            edits.append((block.start, block.end, missing_placeholder(info.get("ref_display", ""))))
            continue
        label = block.title_hint or (Path(info["path"]).name if info.get("path") else "") or "视频"
        page_url = info.get("kb_url", "")
        if video_embed == "iframe" and page_url:
            snippet = video_iframe_html(info.get("video_embed_url") or page_url, html_mod.unescape(label),
                                        block.width, block.height)
        else:
            poster = mapping.get(block.poster, {}).get("embed_url", "") if block.poster else ""
            snippet = video_card_html(html_mod.unescape(label), page_url, poster)
        edits.append((block.start, block.end, snippet))

    edits.sort(key=lambda e: (e[0], e[1]), reverse=True)
    out = html_text
    last_start = None
    for start, end, replacement in edits:
        if last_start is not None and end > last_start:
            continue  # overlapping (inner) edit
        out = out[:start] + replacement + out[end:]
        last_start = start
    if edits and REWRITE_MARKER not in out:
        out = REWRITE_MARKER + out
    return out

# --------------------------------------------------------------------------- #
# Inline (base64) media -> real files
# --------------------------------------------------------------------------- #
INLINE_DATA_RE = re.compile(
    r"data:(?P<mime>[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+)(?P<params>(?:;[A-Za-z0-9=.+-]+)*);base64,(?P<payload>[A-Za-z0-9+/=\s]+)"
)
MIME_EXT = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/gif": ".gif",
    "image/webp": ".webp", "image/svg+xml": ".svg", "image/bmp": ".bmp", "image/avif": ".avif",
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/flac": ".flac",
    "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov", "video/x-m4v": ".m4v",
}
INLINE_KINDS = {"image": "image", "audio": "audio", "video": "video"}
ASSETS_SCRIPT_RE = re.compile(r"""<script[^>]*\bid=["']assets["'][^>]*>(.*?)</script>""", re.IGNORECASE | re.DOTALL)


def _decode_payload(payload: str) -> bytes:
    cleaned = re.sub(r"\s+", "", payload)
    cleaned += "=" * (-len(cleaned) % 4)
    return base64.b64decode(cleaned)


def asset_key_map(text: str) -> dict[str, str]:
    """<script id="assets">{key: url-or-dataURI}</script> — decks hydrate src from it."""
    mapping: dict[str, str] = {}
    for match in ASSETS_SCRIPT_RE.finditer(text):
        try:
            data = json.loads(match.group(1))
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            mapping.update({str(k): v for k, v in data.items() if isinstance(v, str)})
    return mapping


def extract_inline_media(
    text: str,
    out_dir: Path,
    min_bytes: int = 4096,
    asset_keys: dict[str, str] | None = None,
) -> tuple[str, list[dict]]:
    """Write every embedded base64 image/audio/video to out_dir and point the HTML at the file.

    Returns (new_text, extracted) where extracted items are
    {name, path, kind, mime, size, sha, occurrences}.
    Small payloads (< min_bytes) stay inline: extracting a 1 KB icon is not worth a round trip.
    """
    by_sha: dict[str, dict] = {}
    edits: list[tuple[int, int, str]] = []
    counters = {"image": 0, "audio": 0, "video": 0}
    for match in INLINE_DATA_RE.finditer(text):
        mime = match.group("mime").lower()
        kind = INLINE_KINDS.get(mime.split("/", 1)[0], "")
        if not kind:
            continue  # fonts / svg+xml fonts ... keep inline
        payload = match.group("payload")
        approx = len(re.sub(r"\s+", "", payload)) * 3 // 4
        if approx < min_bytes:
            continue
        try:
            data = _decode_payload(payload)
        except (ValueError, TypeError):
            continue
        if not data:
            continue
        sha = hashlib.sha256(data).hexdigest()
        item = by_sha.get(sha)
        if item is None:
            counters[kind] += 1
            ext = MIME_EXT.get(mime) or (mimetypes.guess_extension(mime) or ".bin")
            path = out_dir / f"{kind}-{counters[kind]:02d}{ext}"
            out_dir.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            item = {"name": path.name, "path": str(path), "kind": kind, "mime": mime,
                    "size": len(data), "sha": sha, "occurrences": 0}
            by_sha[sha] = item
        item["occurrences"] += 1
        edits.append((match.start(), match.end(), item["name"]))
    if not edits:
        return text, []

    new_text = text
    for start, end, name in sorted(edits, key=lambda e: e[0], reverse=True):
        new_text = new_text[:start] + name + new_text[end:]

    # elements that only carry an assets-map key (src filled in at runtime) need a real src
    new_text = _inject_asset_refs(new_text, asset_keys if asset_keys is not None else asset_key_map(new_text))
    return new_text, sorted(by_sha.values(), key=lambda i: i["name"])


def _inject_asset_refs(text: str, keys: dict[str, str], base_dir: Path | None = None) -> str:
    """<img data-asset="k"> / <video data-asset="k" data-poster="p"> -> add src / poster."""
    if not keys:
        return text
    tags, _ = scan_html(text)
    edits: list[tuple[int, int, str]] = []
    for tag in tags:
        if tag.closing or tag.name not in ("img", "video", "source", "audio"):
            continue
        attrs = {a.name: a for a in parse_attrs(tag)}
        key = attrs.get("data-asset")
        ref = keys.get(key.value.strip(), "") if key and key.value else ""
        inserts = ""
        if ref and "src" not in attrs and not is_external_ref(ref):
            inserts += f' src="{html_mod.escape(ref, quote=True)}"'
        poster_key = attrs.get("data-poster")
        poster_ref = keys.get(poster_key.value.strip(), "") if poster_key and poster_key.value else ""
        if poster_ref and "poster" not in attrs and not is_external_ref(poster_ref):
            inserts += f' poster="{html_mod.escape(poster_ref, quote=True)}"'
        if inserts:
            m = TAG_HEAD_RE.match(text, tag.start)
            if m:
                edits.append((m.end(), m.end(), inserts))
    for start, end, insert in sorted(edits, key=lambda e: e[0], reverse=True):
        text = text[:start] + insert + text[end:]
    return text

