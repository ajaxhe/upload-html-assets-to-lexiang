"""HTML reference scanning, analysis and rewriting (no network).

analyze_html() finds every LOCAL reference (img / source / srcset / audio /
video / poster / CSS url() / style="" url() / link[stylesheet] / script[src] /
a[href] / embed / object ...). apply_rewrites() swaps them for Lexiang URLs.

<video> handling:
  * a <video> element with at least one local source becomes ONE block that is
    replaced as a whole: an <iframe> of the Lexiang video entry page (default,
    plays inline inside the Lexiang HTML preview; a transparent hit layer over
    the player's fullscreen button toggles an in-page "fill preview viewport"
    fullscreen because the sandboxed preview blocks the native Fullscreen API)
    or a link card (--video-embed card)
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
# 附件类：体积大且不适合内联在 HTML / ZIP 里的 PDF、Office 文档
ATTACHMENT_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                   ".wps", ".et", ".dps", ".rtf", ".odt", ".ods", ".odp"}
ATTACHMENT_MIMES = {
    "application/pdf", "application/msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint",
    "application/rtf", "application/vnd.ms-works",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.presentation",
}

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
    style: str = ""  # 原 <video> 的 style：绝对定位/尺寸盒模型要靠它还原，否则 iframe 会跑出幻灯片
    css_class: str = ""
    tag_id: str = ""
    box_width: float = 0.0  # 像素盒子（自身 style 或直接父容器 style 里的 px 宽高）
    box_height: float = 0.0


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


_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
              "meta", "param", "source", "track", "wbr"}


def _parent_map(tags: list[Tag]) -> dict[int, Tag]:
    """Map opening tag start offset -> enclosing opening Tag (for wrapper box lookup)."""
    stack: list[Tag] = []
    parents: dict[int, Tag] = {}
    for tag in tags:
        if tag.closing:
            for i in range(len(stack) - 1, -1, -1):
                if stack[i].name == tag.name:
                    del stack[i:]
                    break
            continue
        if stack:
            parents[tag.start] = stack[-1]
        if not tag.self_closing and tag.name not in _VOID_TAGS:
            stack.append(tag)
    return parents


def analyze_html(html_text: str, html_dir: Path) -> Analysis:
    tags, contents = scan_html(html_text)
    analysis = Analysis(resources={}, uses=[], video_blocks=[], css_files={}, js_files={})
    parents = _parent_map(tags)
    tag_by_start = {t.start: t for t in tags}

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
        style_attr = attrs.get("style")
        block.style = (style_attr.value if style_attr and style_attr.value else "").strip()
        class_attr = attrs.get("class")
        block.css_class = (class_attr.value if class_attr and class_attr.value else "").strip()
        id_attr = attrs.get("id")
        block.tag_id = (id_attr.value if id_attr and id_attr.value else "").strip()
        block.box_width = _style_px(block.style, "width")
        block.box_height = _style_px(block.style, "height")
        if not (block.box_width and block.box_height):
            # 规则：自身 style 的 px 宽高 -> 直接父容器 style 的 px 宽高 -> width/height 属性
            parent_tag = parents.get(tag.start)
            if parent_tag is not None:
                parent_style = {a.name: a for a in parse_attrs(parent_tag)}.get("style")
                pstyle = parent_style.value if parent_style and parent_style.value else ""
                block.box_width = block.box_width or _style_px(pstyle, "width")
                block.box_height = block.box_height or _style_px(pstyle, "height")
            if not (block.box_width and block.box_height) and block.width and block.height:
                block.box_width, block.box_height = float(block.width), float(block.height)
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


# 乐享播放器 .video-container 有 min-height:500px（padding 0 25px 30px）：iframe 高度小于 500px 时
# 内容不会自适应，播放器 / 进度条 / 播放控制条会被裁掉（小尺寸嵌入的典型症状）。
# 因此小于该尺寸时，iframe 内部按 >=500px 高、比例与原盒子一致的安全尺寸渲染，再用 CSS 等比缩进原盒子。
# 这些数值都是可调阈值，权威配置在 config/default/limits.json 的 "layout" 节；
# 启动时由 html_media_upload.main() 调 configure_layout(limits.layout) 注入。
_LAYOUT_DEFAULTS = {
    "iframe_min_height": 500.0,        # 播放器 .video-container min-height
    "iframe_ideal_min_width": 480.0,   # 盒子 >= 该宽且高 >= min_height 时 iframe 直接 100% 铺满
    "iframe_max_base_width": 900.0,    # 再宽右侧会出现「知识点 / 文稿」面板
    "iframe_min_base_width": 320.0,
    "iframe_pad_x": 25.0,              # .video-container padding 左右（padding:0 25px 30px）
    "iframe_pad_bottom": 30.0,         # .video-container padding 底部
    "iframe_content_min_w": 200.0,     # 内容区过窄时退回不裁剪的整体缩放
    "fullscreen_hit_width": 44.0,      # 全屏透明点击层尺寸（盖住播放器自带全屏按钮）
    "fullscreen_hit_height": 48.0,
    "fullscreen_hit_min_size": 20.0,   # 小盒子按比例缩小后的最小边长
    "fullscreen_hit_right": 25.0,      # 点击层距右 / 下（= 播放器内边距，全屏按钮原位）
    "fullscreen_hit_bottom": 30.0,
}
_LAYOUT: dict[str, float] = dict(_LAYOUT_DEFAULTS)


def configure_layout(layout: dict | None = None) -> None:
    """从 limits.json 的 layout 注入 / 重置布局阈值（未知键忽略，缺省回退内置默认）。"""
    _LAYOUT.clear()
    _LAYOUT.update(_LAYOUT_DEFAULTS)
    for key, value in (layout or {}).items():
        if key in _LAYOUT and isinstance(value, (int, float)) and not isinstance(value, bool):
            _LAYOUT[key] = float(value)


def _style_px(style: str | None, prop: str) -> float:
    if not style:
        return 0.0
    m = re.search(r"(?:^|;)\s*" + prop + r"\s*:\s*([0-9]*\.?[0-9]+)px", style, re.IGNORECASE)
    return float(m.group(1)) if m else 0.0


def _embed_inner_style(box_width: float, box_height: float) -> tuple[str, bool, float]:
    """按原视频盒子的像素尺寸算 iframe 内部渲染规则。

    乐享播放器 .video-container 固定 min-height:500px、padding:0 25px 30px：
    - 盒子足够大（高 >= 500 且宽 >= 480）：iframe 直接 100% 铺满；
    - 盒子偏小：iframe 内部按播放器要求的安全尺寸渲染（内容区高 470、宽按盒子比例），
      再 scale 缩进盒子，并用负向 translate 把左右 25px / 底部 30px 的内边距裁到盒子外；
    - 盒子特别宽/窄（内容区超出 850px 宽，会触发右侧面板，或过窄）：只整体等比缩进，不裁边。
    返回 (iframe 的 style, 是否需要 wrapper overflow:hidden, 内容缩放比例；0 表示未缩放/铺满)。
    """
    lay = _LAYOUT
    min_height = lay["iframe_min_height"]
    ideal_min_width = lay["iframe_ideal_min_width"]
    pad_x = lay["iframe_pad_x"]
    pad_bottom = lay["iframe_pad_bottom"]
    max_base_width = lay["iframe_max_base_width"]
    min_base_width = lay["iframe_min_base_width"]
    content_min_h = min_height - pad_bottom  # 470
    content_max_w = max_base_width - 2 * pad_x  # 850
    content_min_w = lay["iframe_content_min_w"]
    if not (box_width and box_height) or (box_height >= min_height and box_width >= ideal_min_width):
        return "display:block;width:100%;height:100%;border:0;", False, 0.0
    aspect = box_width / box_height
    content_h = content_min_h
    content_w = content_h * aspect
    if content_min_w <= content_w <= content_max_w:
        base_w = content_w + 2 * pad_x
        base_h = content_h + pad_bottom
        scale = box_width / content_w
        tx = -pad_x * scale
        return (f"display:block;width:{base_w:.2f}px;height:{base_h:.2f}px;border:0;"
                f"transform:translate({tx:.3f}px,0) scale({scale:.5f});transform-origin:0 0;"), True, scale
    base_h = min_height
    base_w = base_h * aspect
    if base_w > max_base_width:
        base_w = max_base_width
        base_h = base_w / aspect
    elif base_w < min_base_width:
        base_w = min_base_width
        base_h = base_w / aspect
    scale = box_width / base_w
    return (f"display:block;width:{base_w:.2f}px;height:{base_h:.2f}px;border:0;"
            f"transform:scale({scale:.5f});transform-origin:0 0;"), True, scale


# 乐享预览在沙箱 iframe（*.html-sandbox.lexiang-app.com）里运行，播放器内置的全屏按钮
# 调用浏览器 Fullscreen API 会被上层沙箱拒绝（点了没反应）。外层无法跨域改播放器 DOM，
# 所以在原全屏按钮位置盖一个透明点击层：
#   - 有 JS 时：点击把视频容器切到“页面内全屏”（position:fixed 铺满预览视口），
#     展开后点击层挪到播放器右下角全屏箭头原位，再点一次收起（Esc 也可）；播放不中断（不重载 iframe）。
#   - 无 JS 时：点击层本身就是视频条目页链接，会新窗口打开视频单独播放（降级）。
_VIDEO_FS_STYLE_TEMPLATE = """<style id="lx-video-fs-style">
.lx-video-embed-wrap{position:relative;}
.lx-video-fs-hit{position:absolute;z-index:2;display:block;background:transparent;border-radius:6px;cursor:pointer;text-decoration:none;-webkit-tap-highlight-color:transparent;transition:background .15s ease,box-shadow .15s ease;}
.lx-video-fs-hit:hover{background:rgba(255,255,255,.16);box-shadow:inset 0 0 0 2px rgba(255,255,255,.55);}
.lx-video-embed-wrap.lx-video-expanded{position:fixed!important;left:0!important;top:0!important;right:0!important;bottom:0!important;width:100vw!important;height:100vh!important;max-width:none!important;max-height:none!important;min-width:0!important;min-height:0!important;margin:0!important;padding:0!important;transform:none!important;background:#000!important;overflow:hidden!important;z-index:2147483647!important;border-radius:0!important;}
.lx-video-embed-wrap.lx-video-expanded > iframe.lx-video-embed{position:static!important;display:block!important;width:100%!important;height:100%!important;max-width:none!important;max-height:none!important;min-width:0!important;min-height:0!important;transform:none!important;border:0!important;border-radius:0!important;background:#000!important;}
/* 展开后 iframe 铺满视口，播放器 .video-container 有 padding:0 25px 30px：把点击层挪到右下角全屏箭头原位，点它收起 */
.lx-video-embed-wrap.lx-video-expanded > .lx-video-fs-hit{display:block!important;right:__HIT_R__px!important;bottom:__HIT_B__px!important;width:__HIT_W__px!important;height:__HIT_H__px!important;}
</style>"""

_VIDEO_FS_SCRIPT = """<script id="lx-video-fs-js">
(function(){
  var CLS='lx-video-expanded';
  function expanded(){ return Array.prototype.slice.call(document.querySelectorAll('.lx-video-embed-wrap.'+CLS)); }
  function closeAll(except){ expanded().forEach(function(w){ if(w!==except) w.classList.remove(CLS); }); }
  document.addEventListener('click', function(e){
    var t=e.target;
    if(!t || !t.closest) return;
    var hit=t.closest('.lx-video-fs-hit');
    if(hit){
      e.preventDefault();
      var w=hit.closest('.lx-video-embed-wrap');
      if(!w) return;
      var was=w.classList.contains(CLS);
      closeAll();
      if(!was) w.classList.add(CLS);
      return;
    }
  });
  document.addEventListener('keydown', function(e){
    if(e.key==='Escape' || e.keyCode===27) closeAll();
  });
})();
</script>"""


def _video_fs_style() -> str:
    return (_VIDEO_FS_STYLE_TEMPLATE
            .replace("__HIT_R__", f"{_LAYOUT['fullscreen_hit_right']:g}")
            .replace("__HIT_B__", f"{_LAYOUT['fullscreen_hit_bottom']:g}")
            .replace("__HIT_W__", f"{_LAYOUT['fullscreen_hit_width']:g}")
            .replace("__HIT_H__", f"{_LAYOUT['fullscreen_hit_height']:g}"))


def _inject_video_fs_assets(out: str) -> str:
    add = ""
    if 'id="lx-video-fs-style"' not in out:
        add += _video_fs_style()
    if 'id="lx-video-fs-js"' not in out:
        add += _VIDEO_FS_SCRIPT
    if not add:
        return out
    bodies = list(re.finditer(r"</body\s*>", out, re.IGNORECASE))
    if bodies:
        pos = bodies[-1].start()
        return out[:pos] + add + out[pos:]
    return out + add


def _fs_hit_geometry(box_width: float, box_height: float, scale: float) -> str:
    """透明点击层的位置：盖住播放器自带的全屏按钮（不能跨域改播放器，只能盖）。
    小盒子模式内容铺满 wrapper（内边距已被裁掉）→ 贴 wrapper 右下角并按缩放比例缩小；
    大盒子模式 iframe 铺满，播放器 .video-container 有 padding:0 25px 30px → 留出这圈边。"""
    if scale and scale > 0:
        w = max(_LAYOUT["fullscreen_hit_min_size"], _LAYOUT["fullscreen_hit_width"] * scale)
        h = max(_LAYOUT["fullscreen_hit_min_size"], _LAYOUT["fullscreen_hit_height"] * scale)
        return f"right:0;bottom:0;width:{w:.2f}px;height:{h:.2f}px;"
    return (f"right:{_LAYOUT['fullscreen_hit_right']:g}px;bottom:{_LAYOUT['fullscreen_hit_bottom']:g}px;"
            f"width:{_LAYOUT['fullscreen_hit_width']:g}px;height:{_LAYOUT['fullscreen_hit_height']:g}px;")


def _video_fs_controls_html(page_url: str, geometry: str) -> str:
    title = "全屏播放（再点一次退出）"
    if page_url:
        return (f'<a class="lx-video-fs-hit" href="{_esc(page_url)}" target="_blank" rel="noopener" '
                f'aria-label="全屏播放" title="{_esc(title)}" style="{_esc(geometry)}"></a>')
    return (f'<button type="button" class="lx-video-fs-hit" aria-label="全屏播放" '
            f'title="{_esc(title)}" style="{_esc(geometry)}"></button>')


def video_iframe_html(embed_url: str, label: str, width: int = 0, height: int = 0,
                       style: str = "", css_class: str = "", tag_id: str = "",
                       box_width: float = 0.0, box_height: float = 0.0,
                       page_url: str = "") -> str:
    """Embed the Lexiang video entry via its player-only page
    /pages/<id>/iframe?ui_page_topbar=0&ui_ai_panel=0&ui_page_footer=0&ui_space_sidebar=0.
    The HTML preview runs on *.html-sandbox.lexiang-app.com; a lexiangla.com
    iframe there carries the viewer's login and plays inline.

    原 <video> 带 style 时：外层 wrapper 原样沿用该 style（不追加边框/背景），iframe 尺寸规则见
    _embed_inner_style()；不带 style 但有 width/height 像素盒子时：wrapper 用该像素盒子；
    都没有时按 width/height 属性兜底一个自适应 iframe。
    wrapper 右下角额外放了一个透明点击层 + 退出按钮（页面内全屏，见 _VIDEO_FS_STYLE 注释）。
    """
    start_attrs = (
        f'class="lx-video-embed" src="{_esc(embed_url)}" title="{_esc(label)}" '
        'allow="autoplay; fullscreen; picture-in-picture" allowfullscreen '
    )
    inner_style, clip, scale = _embed_inner_style(box_width, box_height)
    hit = _video_fs_controls_html(page_url, _fs_hit_geometry(box_width, box_height, scale))
    if style:
        classes = f"lx-video-embed-wrap {css_class}".strip()
        id_attr = f' id="{_esc(tag_id)}"' if tag_id else ""
        wrapper_style = style
        if not re.search(r"(?:^|;)\s*position\s*:", wrapper_style, re.IGNORECASE):
            wrapper_style = f"{wrapper_style.rstrip().rstrip(';')};position:relative;"
        if clip and "overflow" not in wrapper_style:
            wrapper_style = f"{wrapper_style.rstrip().rstrip(';')};overflow:hidden;"
        return (
            f'<div class="{_esc(classes)}"{id_attr} style="{_esc(wrapper_style)}">'
            f'<iframe {start_attrs}style="{inner_style}"></iframe>{hit}</div>'
        )
    if box_width and box_height:
        wrapper_style = f"position:relative;display:block;width:{box_width:.2f}px;height:{box_height:.2f}px;" + (
            "overflow:hidden;" if clip else "")
        return (
            f'<div class="lx-video-embed-wrap" style="{wrapper_style}">'
            f'<iframe {start_attrs}style="{inner_style}"></iframe>{hit}</div>'
        )
    max_width = f"{max(width, _LAYOUT['iframe_ideal_min_width']):g}px" if width else "800px"
    ratio = width / height if width and height and 0.4 <= width / height <= 2.6 else 16 / 10
    aspect = f"{ratio:.4f}".rstrip("0").rstrip(".")
    # NB: no loading="lazy" — inside a CSS transform:scale() deck Chromium may never load a lazy iframe
    return (
        f'<div class="lx-video-embed-wrap" style="position:relative;width:100%;max-width:{max_width};">'
        f'<iframe {start_attrs}'
        f'style="display:block;width:100%;aspect-ratio:{aspect};'
        'border:1px solid #e5e8ec;border-radius:8px;background:#fff;"></iframe>'
        f'{hit}</div>'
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


def apply_rewrites(html_text: str, analysis: Analysis, mapping: dict, video_embed: str = "iframe",
                   inline_local_files: bool = True) -> str:
    """inline_local_files=False 时保留本地 <link rel=stylesheet> / <script src> 原样（它们作为文件打进 ZIP）。"""
    edits: list[tuple[int, int, str]] = []
    used_video_iframe = False
    for use in analysis.uses:
        if not inline_local_files and use.role in ("link_css", "script_src"):
            continue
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
                                        block.width, block.height, block.style, block.css_class, block.tag_id,
                                        block.box_width, block.box_height, page_url=page_url)
            used_video_iframe = True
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
    if used_video_iframe:
        out = _inject_video_fs_assets(out)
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
    "application/pdf": ".pdf", "application/msword": ".doc", "application/rtf": ".rtf",
    "application/vnd.ms-excel": ".xls", "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
}
# 内嵌 base64 媒体落地规则（与体积策略配套）：
#   - video：无条件提取（占体积最大，且后续可单独传乐享视频条目用 iframe 嵌入）
#   - pdf / office 附件：无条件提取（可单独传乐享文件条目用链接引用）
#   - image：只提取不小于 min_bytes 的（小图/图标继续内联，避免切碎）；需要时由调用方降低阈值
INLINE_PREFIX = {"image": "image", "video": "video", "attachment": "file"}
INLINE_FILE_RE = re.compile(r"^(?:image|video|audio|file)-\d{2,}\.[A-Za-z0-9]+$")
ASSETS_SCRIPT_RE = re.compile(r"""<script[^>]*\bid=["']assets["'][^>]*>(.*?)</script>""", re.IGNORECASE | re.DOTALL)


def _inline_kind(mime: str) -> str:
    """base64 data URI 的 mime -> image / video / attachment / ''(保持内联)。"""
    major = mime.split("/", 1)[0]
    if major in ("image", "video"):
        return major
    if mime in ATTACHMENT_MIMES:
        return "attachment"
    return ""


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
    min_bytes: int = 1024 * 1024,
    asset_keys: dict[str, str] | None = None,
    ref_prefix: str = "",
) -> tuple[str, list[dict]]:
    """Extract embedded base64 media to out_dir.

    Rules:
      - video: always extracted (any size)
      - pdf / office attachments: always extracted (any size)
      - image: extracted only when the decoded payload reaches min_bytes
      - audio / other mime types: stay inline
    Replaced occurrences point at ``ref_prefix + <file name>`` (relative to the HTML file).
    Existing files in out_dir (``image-NN.*`` / ``video-NN.*`` / ``file-NN.*``) are never
    overwritten: numbering continues after the highest index found, so repeated calls
    (e.g. lowering the image threshold) never collide.

    Returns (new_text, extracted) where extracted items are
    {name, path, kind, mime, size, sha, occurrences}.
    """
    by_sha: dict[str, dict] = {}
    edits: list[tuple[int, int, str]] = []
    counters: dict[str, int] = {}
    if out_dir.exists():
        for existing in out_dir.iterdir():
            m = re.match(r"^(image|video|file)-(\d+)\.", existing.name)
            if m:
                counters[m.group(1)] = max(counters.get(m.group(1), 0), int(m.group(2)))
    for match in INLINE_DATA_RE.finditer(text):
        mime = match.group("mime").lower()
        kind = _inline_kind(mime)
        if not kind:
            continue  # fonts / audio / unknown mime ... keep inline
        payload = match.group("payload")
        approx = len(re.sub(r"\s+", "", payload)) * 3 // 4
        if kind == "image" and approx < min_bytes:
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
            prefix = INLINE_PREFIX[kind]
            counters[prefix] = counters.get(prefix, 0) + 1
            ext = MIME_EXT.get(mime) or (mimetypes.guess_extension(mime) or ".bin")
            name = f"{prefix}-{counters[prefix]:02d}{ext}"
            path = out_dir / name
            out_dir.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            item = {"name": name, "path": str(path), "kind": kind, "mime": mime,
                    "size": len(data), "sha": sha, "occurrences": 0}
            by_sha[sha] = item
        item["occurrences"] += 1
        edits.append((match.start(), match.end(), ref_prefix + item["name"]))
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



def cleanup_inline_dir(out_dir: Path, extracted: list[dict]) -> int:
    """Remove files left by a previous run (image-01.png … video-04.mp4) that are no longer used."""
    if not out_dir.exists():
        return 0
    keep = {item["name"] for item in extracted}
    removed = 0
    for path in out_dir.iterdir():
        if path.is_file() and INLINE_FILE_RE.match(path.name) and path.name not in keep:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed

