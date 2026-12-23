#!/usr/bin/env python3
"""Upload an HTML file / directory to Lexiang with a size-aware strategy.

Default: MCP only (no OpenAPI assets needed). OpenAPI is ONLY required when images must be
inlined and the HTML+bundle still exceeds the backend limits even after image compression.

All thresholds come from config/default/limits.json (see scripts/limits.py):
  max_html_mb (20) single HTML file, max_zip_mb (200) ZIP bundle, max_unzipped_mb (1024)
  unzipped total, proxied_max_file_mb / proxied_max_total_mb (20/20) for server-proxied
  resources (= bundle files whose extension is NOT in proxied_exclude_exts; audio/video/
  images/fonts are 302-redirected to COS and do not count), inline_min_mb (1.0),
  inline_image_floor_mb (0.125), compress_tiers, layout …

Strategy (numbers below are the shipped defaults; the live values are in limits.json):
  1. single HTML <= 20MB and no local references            -> raw HTML upload
     (single HTML <= 20MB WITH local relative references    -> try ZIP bundle first)
  2. directory, HTML <= 20MB and bundle passes fit check    -> ZIP bundle upload
     (main HTML renamed to index.html inside the zip)
  3. HTML > 20MB (or bundle over limit): extract embedded base64 media to local files:
       images >= inline-min-mb (1MB), ALL videos, ALL pdf/office attachments
     (if the HTML is still > 20MB the image threshold is lowered step by step)
  4. after step 3: HTML <= 20MB and bundle passes fit check -> ZIP bundle upload
     (fit check = HTML / ZIP / unzipped total / proxied resources per-file & total)
  5. not fitting: keep HTML + images (+ css/js/other) in the ZIP; upload videos (real video
     entry -> iframe) and pdf/office attachments (KB file entry -> link) separately, rewrite
     the HTML, rebuild the ZIP; fits -> ZIP bundle upload
  6. still not fitting: compress images (same format, sips/ffmpeg); fits -> ZIP bundle upload
  7. still not fitting: images -> OpenAPI assets (https://lexiangla.com/assets/<id>, inline);
     HTML rewritten and uploaded raw. OpenAPI credentials are validated HERE only.
  8. if the single HTML is STILL > 20MB (or leftover proxied resources are over limit)
     -> honest error: not supported.

Modules: lexiang_client.py (network), html_refs.py (parsing / rewriting), limits.py (config).
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from html_refs import (
    ATTACHMENT_EXTS,
    AUDIO_ASSET_EXTS,
    IMAGE_ASSET_EXTS,
    Analysis,
    Resource,
    analyze_html,
    apply_rewrites,
    classify_path,
    cleanup_inline_dir,
    configure_layout,
    extract_inline_media,
)
from lexiang_client import (
    SKILL_DIR,
    VERSION,
    AuthError,
    Config,
    MCPClient,
    MCPError,
    OpenApiClient,
    create_folder,
    delete_entry,
    delete_entry_quiet,
    describe_entry,
    entry_embed_url,
    entry_page_url,
    list_children,
    move_entry,
    parse_lexiang_url,
    rename_entry,
    resolve_target_from_config,
    upload_bytes,
    upload_local_file,
)
from limits import BUILTIN_DEFAULTS, DEFAULT_LIMITS_FILE, Limits, LimitsError

STRATEGY_LABELS = {
    "raw_html": "直接上传 HTML",
    "zip_bundle": "ZIP 打包上传（index.html）",
    "zip_bundle_split": "ZIP（HTML+图片等）+ 视频 iframe / 附件引用",
    "zip_bundle_compressed": "图片压缩后 ZIP 打包上传",
    "openapi_assets": "图片走 OpenAPI 素材内联 + 上传 HTML",
}


def _fmt(n: int) -> str:
    return f"{n / 1024 / 1024:.2f}MB"


# --------------------------------------------------------------------------- #
# Manifest (idempotency + asset cache)
# --------------------------------------------------------------------------- #
class Manifest:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.records: dict[str, dict] = {}
        self.asset_cache: dict[str, dict] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            if isinstance(data, dict):
                self.records = data.get("records", {}) or {}
                self.asset_cache = data.get("asset_cache", {}) or {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"records": self.records, "asset_cache": self.asset_cache},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def get(self, source: str) -> dict:
        return self.records.get(source) or {}

    def upsert(self, source: str, record: dict) -> None:
        self.records[source] = record
        self._save()

    def cache_asset(self, key: str, asset: dict) -> None:
        self.asset_cache[key] = asset
        self._save()


# --------------------------------------------------------------------------- #
# Local helpers: commands, image compression, zips
# --------------------------------------------------------------------------- #
def _run(cmd: list[str]) -> bool:
    try:
        return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def compress_image(src: Path, dst: Path, quality: int, max_dim: int,
                   exts: frozenset[str] | set[str] | None = None) -> bool:
    """Shrink an image in place (same format / same extension). Returns True if dst is smaller."""
    ext = src.suffix.lower()
    if exts is not None and ext not in exts:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    sips = shutil.which("sips")
    if sips:
        cmd = [sips, "-Z", str(max_dim)]
        if ext in (".jpg", ".jpeg"):
            cmd += ["-s", "format", "jpeg", "-s", "formatOptions", str(quality)]
        else:
            cmd += ["-s", "format", "png"]
        cmd += [str(src), "--out", str(dst)]
        if _run(cmd) and dst.exists() and dst.stat().st_size > 0:
            return dst.stat().st_size < src.stat().st_size
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        vf = f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease"
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-i", str(src), "-vf", vf]
        if ext in (".jpg", ".jpeg"):
            cmd += ["-q:v", str(max(2, int((100 - quality) / 10)))]
        cmd += [str(dst)]
        if _run(cmd) and dst.exists() and dst.stat().st_size > 0:
            return dst.stat().st_size < src.stat().st_size
    return False


def prepare_for_asset(path: Path, kind: str, tmpdir: Path) -> tuple[Path, str]:
    ext = path.suffix.lower()
    if (kind == "image" and ext in IMAGE_ASSET_EXTS) or (kind == "audio" and ext in AUDIO_ASSET_EXTS):
        return path, ""
    target = tmpdir / (path.stem + (".png" if kind == "image" else ".mp3"))
    commands = []
    if kind == "image" and shutil.which("sips"):
        commands.append(("sips", [shutil.which("sips"), "-s", "format", "png", str(path), "--out", str(target)]))
    if shutil.which("ffmpeg"):
        extra = ["-vn", "-q:a", "4"] if kind == "audio" else []
        commands.append(("ffmpeg", [shutil.which("ffmpeg"), "-y", "-loglevel", "error", "-i", str(path), *extra, str(target)]))
    for tool, cmd in commands:
        if _run(cmd) and target.exists() and target.stat().st_size > 0:
            return target, f"converted {ext}->{target.suffix} via {tool}"
    allowed = "png/jpg/jpeg/gif" if kind == "image" else "mp3/wav/ogg"
    raise MCPError(f"{path.name}：{ext} 无法转换（乐享素材仅支持 {allowed}，需要 sips 或 ffmpeg）")


def _rel_under(path: Path, root: Path) -> str | None:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def _collect_files(analysis: Analysis, extracted: list[dict], root: Path) -> list[dict]:
    """Unified file list (referenced resources + extracted inline files + css/js), rel to root."""
    items: dict[str, dict] = {}

    def add(rel: str, path: Path, kind: str, size: int, sha: str, key: str, ref: str) -> None:
        if rel in items:
            return
        items[rel] = {"rel": rel, "path": path, "kind": kind, "size": size, "sha": sha,
                      "key": key, "ref_display": ref}

    for res in analysis.resources.values():
        if res.missing or not res.path:
            continue
        rel = _rel_under(res.path, root)
        if rel is None:
            raise MCPError(f"资源 {res.ref_display} 不在 HTML 所在目录 {root} 内，无法保持相对路径打包；"
                           f"请把资源移到该目录下再上传")
        kind = res.kind
        if kind == "other" and res.path.suffix.lower() in ATTACHMENT_EXTS:
            kind = "attachment"  # PDF / Office 附件在引用分析里是 other，这里按附件对待
        add(rel, res.path, kind, res.size, res.sha, res.key, res.ref_display)
    for it in extracted:
        p = Path(it["path"])
        rel = _rel_under(p, root)
        if rel is None:
            raise MCPError(f"内嵌媒体提取目录必须在 HTML 所在目录内：{p}")
        k = classify_path(p)
        if k == "other" and p.suffix.lower() in ATTACHMENT_EXTS:
            k = "attachment"
        add(rel, p, k, it["size"], it["sha"], str(p.resolve()), rel)
    for key, css in analysis.css_files.items():
        p = Path(key)
        rel = _rel_under(p, root)
        if rel is None:
            continue
        try:
            data = p.read_bytes()
        except OSError:
            continue
        add(rel, p, "css", len(data), hashlib.sha256(data).hexdigest(), key, rel)
    for key in analysis.js_files:
        p = Path(key)
        rel = _rel_under(p, root)
        if rel is None:
            continue
        try:
            data = p.read_bytes()
        except OSError:
            continue
        add(rel, p, "js", len(data), hashlib.sha256(data).hexdigest(), key, rel)
    return list(items.values())


def _missing_map(analysis: Analysis | None) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not analysis:
        return out
    for res in analysis.resources.values():
        if res.missing:
            out[res.key] = {"missing": True, "ref_display": res.ref_display}
    return out


def _dummy_page_url() -> str:
    return "https://lexiangla.com/pages/" + "0" * 32


def _dummy_embed_url() -> str:
    return ("https://lexiangla.com/pages/" + "0" * 32 +
            "/iframe?ui_page_topbar=0&ui_ai_panel=0&ui_page_footer=0&ui_space_sidebar=0&company_from=" + "0" * 32)


def _dummy_asset_url() -> str:
    return "https://lexiangla.com/assets/" + "0" * 32


def compute_hash(raw: bytes, analysis: Analysis, args) -> str:
    h = hashlib.sha256()
    lim = args.limits
    flags = (f"{lim.pipeline_version}|{args.video_embed}|{args.embed_mode}|{args.no_archive}|{args.subdir_name}|"
             f"{args.max_html_mb}|{args.max_zip_mb}|{lim.max_unzipped_mb}|{lim.proxied_max_file_mb}|"
             f"{lim.proxied_max_total_mb}|{args.inline_min_mb}|{args.extract_inline}|"
             f"{args.no_compress_images}|{lim.image_subdir_name}|{lim.image_compress_exts}|"
             f"{lim.compress_tiers}|{json.dumps(lim.layout, sort_keys=True)}|")
    h.update(flags.encode())
    h.update(raw)
    for key in sorted(analysis.resources):
        h.update(key.encode() + b"|" + analysis.resources[key].sha.encode())
    for key in sorted(analysis.css_files):
        h.update(key.encode() + b"|" + analysis.css_files[key]["text"].encode("utf-8", "replace"))
    for key in sorted(analysis.js_files):
        h.update(key.encode() + b"|" + analysis.js_files[key].encode("utf-8", "replace"))
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# Decision / plan
# --------------------------------------------------------------------------- #
@dataclass
class Task:
    html_path: Path
    input_kind: str
    title: str
    raw: bytes
    text: str
    steps: list[str] = field(default_factory=list)
    strategy: str = ""
    base_text: str = ""
    analysis: Analysis | None = None
    analysis3: Analysis | None = None
    extracted: list[dict] = field(default_factory=list)
    inline_dir: Path | None = None
    threshold_used: float = 0.0
    files: list[dict] = field(default_factory=list)
    heavy: list[dict] = field(default_factory=list)
    remaining: list[dict] = field(default_factory=list)
    zip_files: dict[str, Path] = field(default_factory=dict)
    zip_path: Path | None = None
    zip_size: int = 0
    rewritten_text: str = ""
    final_size: int = 0
    compressed: list[dict] = field(default_factory=list)
    requires_openapi: bool = False
    degraded: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    error: str = ""


class Uploader:
    def __init__(self, client: MCPClient | None, api: OpenApiClient | None, cfg: Config | None,
                 args, manifest: Manifest | None, log) -> None:
        self.client, self.api, self.cfg = client, api, cfg
        self.args, self.manifest, self.log = args, manifest, log
        self.limits: Limits = args.limits
        self.work: Path = Path(tempfile.mkdtemp(prefix="lxwork_"))
        self._zip_counter = 0

    # ---- zip helpers -----------------------------------------------------
    def _build_zip(self, html_bytes: bytes, files: dict[str, Path], tag: str) -> dict:
        self._zip_counter += 1
        dest = self.work / f"{tag}_{self._zip_counter}.zip"
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("index.html", html_bytes)
            for rel in sorted(files):
                src = files[rel]
                if isinstance(src, (bytes, bytearray)):
                    zf.writestr(rel, src)
                else:
                    zf.write(src, rel)
        return {"path": dest, "size": dest.stat().st_size}

    def _zip_dir(self, root: Path, main_html: Path) -> dict:
        """Directory fast path (step 2): zip the whole directory, main HTML -> index.html."""
        files: dict[str, Path] = {}
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root)
            if any(part.startswith(".") for part in rel.parts):
                continue
            if p.name.endswith(".lexiang.html"):
                continue
            if any(part.endswith("_embedded") for part in rel.parts[:-1]):
                continue
            if p.resolve() == main_html.resolve():
                continue
            files[rel.as_posix()] = p
        zr = self._build_zip(main_html.read_bytes(), files, "dir")
        return {"path": zr["path"], "size": zr["size"], "files": files}

    # ---- title -----------------------------------------------------------
    def _title(self, html_path: Path) -> str:
        if self.args.name:
            return self.args.name
        if html_path.stem.lower() == "index":
            return html_path.parent.name or html_path.stem
        return html_path.stem

    # ---- inline extraction -----------------------------------------------
    def _thresholds(self, size0: int, max_html: int) -> list[float]:
        first = self.args.inline_min_mb
        if size0 <= max_html:
            return [first]
        floor = min(first, self.limits.inline_image_floor_mb)
        out = [first]
        cur = first
        while cur > floor:
            nxt = max(round(cur / 2, 6), floor)
            if nxt >= cur:
                break
            out.append(nxt)
            cur = nxt
        return out

    def _extract_inline(self, task: Task, max_html: int) -> None:
        args = self.args
        if not args.extract_inline:
            task.steps.append("已禁用内嵌媒体提取（--no-extract-inline）")
            return
        root = task.html_path.parent
        inline_dir = (Path(args.inline_dir).expanduser() if args.inline_dir
                      else task.html_path.with_name(f"{task.html_path.stem}_embedded"))
        if args.dry_run:
            # 放在 HTML 同目录下的临时隐藏目录，保证相对路径引用成立；dry-run 结束即删
            inline_dir = Path(tempfile.mkdtemp(prefix=".lxinline_", dir=str(root)))
        rel = _rel_under(inline_dir, root)
        if rel is None or rel == "":
            raise MCPError(f"内嵌媒体提取目录必须在 HTML 所在目录内：{inline_dir}")
        ref_prefix = rel.rstrip("/") + "/"

        base_text = task.text
        all_extracted: list[dict] = []
        last_threshold = args.inline_min_mb
        for idx, th in enumerate(self._thresholds(len(task.raw), max_html)):
            if idx > 0 and len(base_text.encode("utf-8")) <= max_html:
                break
            base_text, got = extract_inline_media(base_text, inline_dir, int(th * 1024 * 1024),
                                                  ref_prefix=ref_prefix)
            if got:
                all_extracted.extend(got)
                last_threshold = th
            if len(base_text.encode("utf-8")) <= max_html:
                break
        if args.dry_run and not all_extracted:
            shutil.rmtree(inline_dir, ignore_errors=True)
        if all_extracted:
            seen: set[str] = set()
            dedup: list[dict] = []
            for it in all_extracted:
                if it["name"] in seen:
                    continue
                seen.add(it["name"])
                dedup.append(it)
            task.extracted = dedup
            task.inline_dir = inline_dir
            task.threshold_used = last_threshold
            if not args.dry_run:
                pruned = cleanup_inline_dir(inline_dir, dedup)
                if pruned:
                    self.log(f"  清理上次提取的 {pruned} 个文件")
        task.base_text = base_text
        size_after = len(base_text.encode("utf-8"))
        if task.extracted:
            note = f"提取内嵌媒体 {len(task.extracted)} 个（图片阈值 {last_threshold:g}MB + 全部视频/PDF/Office 附件）到 {inline_dir}"
            if last_threshold < args.inline_min_mb:
                note += (f"，为保证 HTML ≤ {args.max_html_mb:g}MB 已自动降低图片阈值"
                         f"（下限 {self.limits.inline_image_floor_mb:g}MB）")
            task.steps.append(note + f"，HTML {_fmt(len(task.raw))} -> {_fmt(size_after)}")

    # ---- limits ----------------------------------------------------------
    def _fit_check(self, html_len: int, files: dict, zip_size: int | None = None) -> tuple[bool, str]:
        """Check a candidate HTML / ZIP bundle against the backend limits (config/limits.json).

        Limits: single HTML, ZIP bundle, unzipped total, and server-proxied resources
        (bundle files whose ext is NOT in proxied_exclude_exts — audio/video/images/fonts are
        302-redirected to COS and excluded) per-file and total.
        Returns (ok, reason). HTML itself is capped by max_html_mb and not counted as proxied.
        """
        lim = self.limits
        if html_len > lim.max_html_bytes:
            return False, f"HTML {_fmt(html_len)} > {lim.max_html_mb:g}MB"
        if zip_size is not None and zip_size > lim.max_zip_bytes:
            return False, f"ZIP {_fmt(zip_size)} > {lim.max_zip_mb:g}MB"
        exclude = lim.proxied_exclude_exts
        total = html_len
        proxied = 0
        biggest_rel, biggest_size = "", 0
        for rel, src in files.items():
            try:
                size = len(src) if isinstance(src, (bytes, bytearray)) else Path(src).stat().st_size
            except OSError:
                continue
            total += size
            if Path(rel).suffix.lower() in exclude:
                continue
            proxied += size
            if size > biggest_size:
                biggest_rel, biggest_size = rel, size
        if total > lim.max_unzipped_bytes:
            return False, f"解压后总量 {_fmt(total)} > {lim.max_unzipped_mb:g}MB"
        if biggest_size > lim.proxied_max_file_bytes:
            return False, (f"服务端代理资源单文件 {biggest_rel}（{_fmt(biggest_size)}）> "
                           f"{lim.proxied_max_file_mb:g}MB")
        if proxied > lim.proxied_max_total_bytes:
            return False, (f"服务端代理资源合计 {_fmt(proxied)} > {lim.proxied_max_total_mb:g}MB"
                           f"（不含音视频/图片/字体）")
        return True, ""

    # ---- core decision ---------------------------------------------------
    def _decide(self, html_path: Path, input_kind: str, archive_root: Path | None) -> Task:
        args = self.args
        lim = self.limits
        max_html = int(args.max_html_mb * 1024 * 1024)
        root = html_path.parent
        raw = html_path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        title = self._title(html_path)
        task = Task(html_path=html_path, input_kind=input_kind, title=title, raw=raw, text=text, base_text=text)
        size0 = len(raw)

        # ---- step 1 / 2 fast paths --------------------------------------
        if size0 <= max_html:
            if input_kind == "file":
                a0 = analyze_html(text, root)
                if not a0.has_local_refs:
                    task.steps.append(f"单个 HTML {_fmt(size0)} ≤ {args.max_html_mb:g}MB 且无本地引用 → 直接上传 HTML（步骤1）")
                    task.strategy = "raw_html"
                    task.analysis = a0
                    task.missing = [r.ref_display for r in a0.resources.values() if r.missing]
                    task.final_size = size0
                    return task
            if input_kind == "directory":
                zr = self._zip_dir(archive_root or root, html_path)
                ok, why = self._fit_check(size0, zr["files"], zr["size"])
                if ok:
                    task.steps.append(
                        f"目录模式：HTML {_fmt(size0)} ≤ {args.max_html_mb:g}MB，整目录 ZIP {_fmt(zr['size'])} 通过体积校验 → "
                        f"ZIP 打包上传（index.html，步骤2）")
                    task.strategy = "zip_bundle"
                    task.zip_path = zr["path"]
                    task.zip_size = zr["size"]
                    task.zip_files = zr["files"]
                    task.analysis = analyze_html(text, root)
                    task.missing = [r.ref_display for r in task.analysis.resources.values() if r.missing]
                    task.final_size = size0
                    return task
                task.steps.append(f"目录模式：整目录 ZIP {_fmt(zr['size'])} 未通过体积校验（{why}），进入剥离/拆分")
            else:  # single file WITH local references -> try a referenced-files bundle
                a0 = analyze_html(text, root)
                files0 = _collect_files(a0, [], root)
                files0_map = {f["rel"]: f["path"] for f in files0}
                zr = self._build_zip(text.encode("utf-8"), files0_map, "cand")
                ok, why = self._fit_check(size0, files0_map, zr["size"])
                if ok:
                    task.steps.append(
                        f"单个 HTML {_fmt(size0)} ≤ {args.max_html_mb:g}MB 但引用本地资源 → 打包 ZIP {_fmt(zr['size'])} "
                        f"通过体积校验 → ZIP 打包上传（index.html）")
                    task.strategy = "zip_bundle"
                    task.zip_path = zr["path"]
                    task.zip_size = zr["size"]
                    task.zip_files = files0_map
                    task.analysis = a0
                    task.files = files0
                    task.missing = [r.ref_display for r in a0.resources.values() if r.missing]
                    task.final_size = size0
                    return task
                task.steps.append(f"单个 HTML 引用本地资源，ZIP {_fmt(zr['size'])} 未通过体积校验（{why}），进入剥离/拆分")
        else:
            task.steps.append(f"单个 HTML {_fmt(size0)} > {args.max_html_mb:g}MB，进入内嵌媒体剥离（步骤3）")

        # ---- step 3: extract inline media -------------------------------
        self._extract_inline(task, max_html)
        html_bytes = task.base_text.encode("utf-8")
        if len(html_bytes) > max_html:
            task.strategy = "unsupported"
            task.error = (f"经过视频、图片、附件剥离后，单个 HTML 仍有 {_fmt(len(html_bytes))}，超过乐享 "
                          f"{args.max_html_mb:g}MB 上限，系统暂不支持该文件（图片提取阈值下限 "
                          f"{lim.inline_image_floor_mb:g}MB，不再继续拆小图）。建议：拆分 HTML，或精简内联文本/脚本后再上传。")
            task.steps.append(task.error)
            return task

        analysis = analyze_html(task.base_text, root)
        task.analysis = analysis
        files = _collect_files(analysis, task.extracted, root)
        task.files = files
        task.missing = [r.ref_display for r in analysis.resources.values() if r.missing]

        # ---- step 4a: everything fits in one zip --------------------------
        all_map = {f["rel"]: f["path"] for f in files}
        zr_all = self._build_zip(html_bytes, all_map, "all")
        ok, why = self._fit_check(len(html_bytes), all_map, zr_all["size"])
        if ok:
            task.steps.append(
                f"HTML {_fmt(len(html_bytes))} ≤ {args.max_html_mb:g}MB，ZIP（HTML+全部资源）{_fmt(zr_all['size'])} "
                f"通过体积校验 → ZIP 打包上传（index.html，步骤4）")
            task.strategy = "zip_bundle"
            task.zip_path = zr_all["path"]
            task.zip_size = zr_all["size"]
            task.zip_files = all_map
            task.final_size = len(html_bytes)
            return task

        # ---- step 4b: split video / pdf / office out ---------------------
        task.steps.append(
            f"ZIP（HTML+全部资源）{_fmt(zr_all['size'])} 未通过体积校验（{why}）→ 视频/PDF/Office 附件单独上传（步骤4）")
        heavy = [f for f in files if f["kind"] in ("video", "attachment")]
        remaining = [f for f in files if f["kind"] not in ("video", "attachment")]
        task.heavy = heavy
        task.remaining = remaining
        if not heavy:
            task.steps.append("无视频/PDF/Office 附件可拆分，资源合计仍未达标")

        dummy_map: dict[str, dict] = _missing_map(analysis)
        for f in heavy:
            info = {"kb_url": _dummy_page_url()}
            if f["kind"] == "video":
                info["video_embed_url"] = _dummy_embed_url()
                if args.video_embed == "card":
                    task.degraded.append(f["ref_display"])
            dummy_map[f["key"]] = info
        text_split = (apply_rewrites(task.base_text, analysis, dummy_map,
                                     video_embed=args.video_embed, inline_local_files=False)
                      if heavy else task.base_text)
        text_split_bytes = text_split.encode("utf-8")
        if len(text_split_bytes) > max_html:
            task.strategy = "unsupported"
            task.error = (f"拆分改写后单个 HTML 仍有 {_fmt(len(text_split_bytes))}，超过乐享 "
                          f"{args.max_html_mb:g}MB 上限，系统暂不支持该文件。")
            task.steps.append(task.error)
            return task
        task.rewritten_text = text_split
        rem_map = {f["rel"]: f["path"] for f in remaining} if heavy else all_map
        zr_split = self._build_zip(text_split_bytes, rem_map, "split") if heavy else zr_all
        ok, why = self._fit_check(len(text_split_bytes), rem_map, zr_split["size"])
        if ok:
            task.steps.append(
                f"拆分后 ZIP（HTML+图片/CSS/JS 等）{_fmt(zr_split['size'])} 通过体积校验 → ZIP 上传（步骤4）")
            task.strategy = "zip_bundle_split"
            task.zip_path = zr_split["path"]
            task.zip_size = zr_split["size"]
            task.zip_files = rem_map
            task.final_size = len(text_split_bytes)
            return task
        if heavy:
            task.steps.append(f"拆分后 ZIP（HTML+图片/CSS/JS 等）{_fmt(zr_split['size'])} 未通过体积校验（{why}）")

        # ---- step 5: compress images --------------------------------------
        image_items = [f for f in remaining if f["kind"] == "image"]
        if why.startswith("服务端代理资源"):
            task.steps.append(f"超限项为服务端代理资源（{why}），压缩图片无帮助 → 图片改走 OpenAPI 素材（步骤6）")
        elif image_items and not args.no_compress_images:
            why_tier = why
            for ti, tier in enumerate(lim.compress_tiers):
                comp_dir = self.work / f"compress_{ti}"
                comp_files, comp_rows = self._compress_stage(remaining, comp_dir, tier)
                zc = self._build_zip(text_split_bytes, comp_files, f"comp{ti}")
                ok, why_tier = self._fit_check(len(text_split_bytes), comp_files, zc["size"])
                self.log(f"  图片压缩档位 q={tier['quality']} max={tier['max_dim']}px -> ZIP {_fmt(zc['size'])}")
                task.steps.append(f"压缩档位 q={tier['quality']} max={tier['max_dim']}px → ZIP {_fmt(zc['size'])}")
                if ok:
                    task.strategy = "zip_bundle_compressed"
                    task.zip_path = zc["path"]
                    task.zip_size = zc["size"]
                    task.zip_files = comp_files
                    task.compressed = comp_rows
                    task.final_size = len(text_split_bytes)
                    task.steps.append(f"压缩后 ZIP {_fmt(zc['size'])} 通过体积校验 → ZIP 上传（步骤5）")
                    return task
            task.steps.append(f"图片压缩后仍未达标（{why_tier}）→ 图片改走 OpenAPI 素材（步骤6）")
        else:
            task.steps.append("无可压缩图片或已禁用压缩 → 图片改走 OpenAPI 素材（步骤6）")

        # ---- step 6: images -> OpenAPI assets -----------------------------
        task.requires_openapi = True
        analysis3 = analyze_html(text_split, root)
        task.analysis3 = analysis3
        dummy_assets: dict[str, dict] = {}
        for r in analysis3.resources.values():
            if r.missing:
                continue
            if r.kind in ("image", "audio"):
                url = _dummy_asset_url()
                dummy_assets[r.key] = {"embed_url": url, "kb_url": url}
        est_final = apply_rewrites(text_split, analysis3, dummy_assets,
                                   video_embed=args.video_embed, inline_local_files=True)
        est_size = len(est_final.encode("utf-8"))
        if est_size > max_html:
            task.strategy = "unsupported"
            task.error = (f"经过视频/附件剥离与图片素材化后，单个 HTML 仍有 {_fmt(est_size)}，超过乐享 "
                          f"{args.max_html_mb:g}MB 上限（内联的 CSS/JS 等也计入 HTML 体积），系统暂不支持该文件。"
                          "建议：把大体积 CSS/JS/字体改为外链，或拆分 HTML 后再上传。")
            task.steps.append(task.error)
            return task
        # 素材化后仍留在本地的非媒体资源（CSS/JS 会被内联进 HTML，不计；其余如字体/JSON/文本要打包）
        leftover_est: dict[str, int] = {}
        for r in analysis3.resources.values():
            if r.missing or not r.path or r.kind in ("image", "audio", "video"):
                continue
            if r.path.suffix.lower() in ATTACHMENT_EXTS:
                continue
            rel = _rel_under(r.path, root)
            if rel:
                leftover_est[rel] = r.size
        ok, why_est = self._fit_check(est_size, leftover_est)
        if not ok:
            task.strategy = "unsupported"
            task.error = (f"视频/附件剥离并图片素材化后，仍超出乐享限制：{why_est}。"
                          f"单个 HTML {_fmt(est_size)}（上限 {args.max_html_mb:g}MB）；"
                          f"服务端代理资源（非音视频/图片/字体）单文件与合计上限均为 "
                          f"{lim.proxied_max_total_mb:g}MB。建议：把大体积 CSS/JS/字体等改为外链，或拆分 HTML 后再上传。")
            task.steps.append(task.error)
            return task
        task.steps.append(
            f"图片走 OpenAPI 素材接口（https://lexiangla.com/assets/<id>）内联，图片副本单独存入子目录"
            f"「{args.image_subdir_name}」，HTML {_fmt(est_size)} ≤ {args.max_html_mb:g}MB → 直接上传 HTML（步骤6）")
        task.strategy = "openapi_assets"
        task.final_size = est_size
        return task

    def _compress_stage(self, remaining: list[dict], comp_dir: Path, tier: dict) -> tuple[dict[str, Path], list[dict]]:
        files: dict[str, Path] = {}
        rows: list[dict] = []
        exts = self.limits.image_compress_exts
        for f in remaining:
            rel, p = f["rel"], f["path"]
            if f["kind"] == "image" and p.suffix.lower() in exts:
                dst = comp_dir / rel
                if compress_image(p, dst, tier["quality"], tier["max_dim"], exts):
                    files[rel] = dst
                    rows.append({"rel": rel, "before": f["size"], "after": dst.stat().st_size,
                                 "quality": tier["quality"], "max_dim": tier["max_dim"]})
                    continue
            files[rel] = p
        return files, rows

    # ---- network: resources ---------------------------------------------
    def asset_for_resource(self, res: Resource, tmpdir: Path) -> dict:
        key = f"{res.sha}|{res.kind}"
        if self.manifest and key in self.manifest.asset_cache:
            return self.manifest.asset_cache[key]
        path, note = prepare_for_asset(res.path, res.kind, tmpdir)
        self.log(f"  素材上传：{res.ref_display}")
        try:
            asset = self.api.upload_asset(path, res.kind, is_public=1)
        except MCPError as err:
            msg = str(err)
            retryable = res.kind == "image" and (
                "大小" in msg or "too large" in msg.lower() or "HTTP 400" in msg)
            if not retryable:
                raise
            # 素材接口对单张图片有大小限制（实测 22MB JPEG 返回 400「文件大小超出限制」）：逐档压缩后重试
            self.log(f"  素材超过大小限制，压缩后重试：{res.ref_display}")
            last_err = err
            for i, tier in enumerate(self.limits.compress_tiers):
                dst = tmpdir / f"asset_comp{i}{Path(path).suffix}"
                if not compress_image(path, dst, tier["quality"], tier["max_dim"],
                                      self.limits.image_compress_exts):
                    continue
                try:
                    asset = self.api.upload_asset(dst, res.kind, is_public=1)
                    extra = f"compressed {path.stat().st_size}->{dst.stat().st_size} (q={tier['quality']}, max={tier['max_dim']})"
                    note = ((note + "; ") if note else "") + extra
                    break
                except MCPError as err2:
                    last_err = err2
            else:
                raise MCPError(f"{last_err}（已尝试压缩重试仍失败：{res.ref_display}）") from last_err
        asset.update({"note": note, "sha": res.sha})
        if self.manifest:
            self.manifest.cache_asset(key, asset)
        return asset

    def embed_url(self, asset: dict) -> str:
        if self.args.embed_mode == "public" and asset.get("public_url"):
            return asset["public_url"]
        if asset.get("asset_id"):
            return f"{self.cfg.web_base}/assets/{asset['asset_id']}"
        return asset.get("public_url", "")

    def upload_entry(self, item: dict, folder_id: str, previous: dict) -> dict:
        prev = previous.get(item["sha"]) or {}
        entry = describe_entry(self.client, prev.get("kb_entry_id", ""))
        if entry and entry.get("parent_id") == folder_id and entry.get("extension") != "pkg":
            return {"id": entry["id"], "name": entry.get("name", ""), "entry_type": entry.get("entry_type", ""),
                    "reused": True}
        self.log(f"  上传到乐享：{item['ref_display']}")
        entry = upload_local_file(self.client, folder_id, item["path"])
        return {"id": entry.get("id", ""), "name": entry.get("name", ""), "entry_type": entry.get("entry_type", ""),
                "status": (entry.get("status") or {}).get("status", "")}

    def entry_subfolder(self, html_entry_id: str, name: str, legacy_names: tuple[str, ...] = ()) -> str:
        """Folder under an existing HTML entry; a legacy-named folder is renamed in place."""
        legacy = None
        for child in list_children(self.client, html_entry_id):
            if child.get("entry_type") != "folder":
                continue
            if child.get("name") == name:
                return child["id"]
            if legacy is None and child.get("name") in legacy_names:
                legacy = child
        if legacy:
            self.log(f"  资源目录改名：{legacy['name']} -> {name}")
            rename_entry(self.client, legacy["id"], name)
            return legacy["id"]
        return create_folder(self.client, html_entry_id, name)

    def resource_folder(self, html_entry_id: str) -> str:
        return self.entry_subfolder(html_entry_id, self.args.subdir_name, self.limits.legacy_subdir_names)

    # ---- network: payloads ----------------------------------------------
    def _upload_html_entry(self, task: Task, parent_entry_id: str, body: bytes) -> dict:
        if self.args.entry_id:
            meta = describe_entry(self.client, self.args.entry_id) or {}
            if meta.get("entry_type") != "file":
                raise MCPError(f"entry {self.args.entry_id} 的 entry_type={meta.get('entry_type')!r}，只有 file 类型支持原地更新")
            return upload_bytes(self.client, self.args.entry_id, body, f"{task.title}.html", "text/html",
                                extension="html", file_id=meta.get("target_id", ""))
        return upload_bytes(self.client, parent_entry_id, body, f"{task.title}.html", "text/html", extension="html")

    def _upload_bundle_entry(self, task: Task, parent_entry_id: str, body: bytes) -> dict:
        if self.args.entry_id:
            meta = describe_entry(self.client, self.args.entry_id) or {}
            if meta.get("entry_type") != "file":
                raise MCPError(f"entry {self.args.entry_id} 的 entry_type={meta.get('entry_type')!r}，只有 file 类型支持原地更新")
            return upload_bytes(self.client, self.args.entry_id, body, f"{task.title}.zip", "application/zip",
                                extension="html", file_id=meta.get("target_id", ""))
        return upload_bytes(self.client, parent_entry_id, body, f"{task.title}.zip", "application/zip", extension="html")

    def _write_output_html(self, task: Task, text: str) -> str:
        if self.args.in_place:
            out = task.html_path
        elif self.args.output_html:
            out = Path(self.args.output_html).expanduser()
        else:
            out = task.html_path.with_name(task.html_path.stem + ".lexiang.html")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        return str(out)

    # ---- records ---------------------------------------------------------
    def _rows(self, task: Task, heavy_kb: dict[str, dict] | None = None,
              assets: dict[str, dict] | None = None) -> list[dict]:
        rows: list[dict] = []
        heavy_kb = heavy_kb or {}
        assets = assets or {}
        files = task.files or []
        known_rel = {f["rel"] for f in files}
        for f in files:
            kind = f["kind"]
            row = {"ref": f["ref_display"], "resolved": str(f["path"]), "kind": kind, "size": f["size"],
                   "sha": f["sha"]}
            if kind in ("video", "attachment"):
                kb = heavy_kb.get(f["key"]) or {}
                if kb:
                    row["action"] = ("video-entry+" + self.args.video_embed) if kind == "video" else "kb-entry-ref"
                    row.update({"kb_entry_id": kb.get("id", ""), "kb_url": kb.get("kb_url", ""),
                                "kb_entry_type": kb.get("entry_type", "")})
                    if kb.get("video_embed_url"):
                        row["video_embed_url"] = kb["video_embed_url"]
                else:
                    row["action"] = "planned:" + ("video-entry+" + self.args.video_embed if kind == "video" else "kb-entry-ref")
            elif kind == "image" and f["key"] in assets:
                a = assets[f["key"]]
                row["action"] = "asset-inline"
                row.update({"asset_id": a.get("asset_id", ""), "embed_url": a.get("embed_url", ""),
                            "public_url": a.get("public_url", "")})
                kb_img = f.get("image_kb") or {}
                if kb_img:
                    row["action"] = "asset-inline+archive"
                    row.update({"kb_entry_id": kb_img.get("id", ""),
                                "kb_url": entry_page_url(self.cfg, kb_img["id"]),
                                "kb_entry_type": kb_img.get("entry_type", "")})
            elif kind == "image" and task.strategy == "openapi_assets":
                kb_img = f.get("image_kb") or {}
                if kb_img:
                    row["action"] = "asset-inline+archive"
                    row.update({"kb_entry_id": kb_img.get("id", ""),
                                "kb_url": entry_page_url(self.cfg, kb_img["id"]),
                                "kb_entry_type": kb_img.get("entry_type", "")})
                elif self.args.dry_run or f["key"] in assets:
                    row["action"] = "asset-inline+archive"
                else:
                    row["action"] = "unused"
            elif kind in ("css", "js"):
                row["action"] = "inlined" if task.strategy in ("openapi_assets", "raw_html") else "in-zip"
            else:
                row["action"] = "in-zip"
            rows.append(row)
        # directory fast path: we did not analyze references; list zip files
        for rel, p in sorted(task.zip_files.items()):
            if rel in known_rel or rel == "index.html":
                continue
            try:
                size = p.stat().st_size
                data = p.read_bytes()
            except OSError:
                continue
            rows.append({"ref": rel, "resolved": str(p), "kind": classify_path(p), "size": size,
                         "sha": hashlib.sha256(data).hexdigest(), "action": "in-zip"})
        return rows

    def _base_record(self, task: Task, content_hash: str) -> dict:
        return {
            "source": str(task.html_path),
            "title": task.title,
            "input_kind": task.input_kind,
            "upload_strategy": task.strategy,
            "strategy_label": STRATEGY_LABELS.get(task.strategy, task.strategy),
            "steps": task.steps,
            "html_size_before": len(task.raw),
            "html_size_after": task.final_size,
            "zip_size": task.zip_size,
            "inline_extracted": [{k: i[k] for k in ("name", "kind", "size", "mime")} for i in task.extracted],
            "inline_dir": str(task.inline_dir) if task.extracted and task.inline_dir else "",
            "inline_threshold_mb": task.threshold_used,
            "compressed_images": task.compressed,
            "requires_openapi": task.requires_openapi,
            "content_hash": content_hash,
            "video_embed": self.args.video_embed,
            "embed_mode": self.args.embed_mode,
            "limits": self.limits.summary(),
        }

    def _dry_record(self, task: Task, content_hash: str) -> dict:
        rec = {**self._base_record(task, content_hash), "status": "dry_run"}
        if task.strategy == "unsupported":
            rec["status"] = "error"
            rec["error"] = task.error
            rec["message"] = task.error
        else:
            rec["message"] = "dry-run 完成，未上传"
        rec["resources"] = self._rows(task)
        rec["degraded_resources"] = task.degraded
        rec["missing_resources"] = task.missing
        rec["planned_heavy"] = [f["ref_display"] for f in task.heavy]
        rec["planned_zip_files"] = sorted(task.zip_files)
        if task.strategy == "openapi_assets":
            rec["planned_image_folder"] = self.args.image_subdir_name
        return rec

    def _error_record(self, task: Task, content_hash: str, message: str) -> dict:
        rec = self._base_record(task, content_hash)
        rec.update({"status": "error", "error": message, "message": message,
                    "degraded_resources": task.degraded, "missing_resources": task.missing})
        if task.strategy == "unsupported":
            rec["error_code"] = "HTML_TOO_LARGE"
        elif task.requires_openapi:
            rec["error_code"] = "OPENAPI_REQUIRED"
        return rec

    # ---- main ------------------------------------------------------------
    def process(self, html_path: Path, parent_entry_id: str, input_kind: str = "file",
                archive_root: Path | None = None) -> dict:
        args = self.args
        root = html_path.parent
        source_key = str(html_path.resolve())
        raw = html_path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        title = self._title(html_path)
        init_analysis = analyze_html(text, root)
        content_hash = compute_hash(raw, init_analysis, args)
        base = {"source": str(html_path), "title": title}

        if not args.dry_run:
            prev_record = self.manifest.get(source_key) if self.manifest else {}
            if (prev_record and not args.force and prev_record.get("content_hash") == content_hash
                    and (not args.entry_id or prev_record.get("entry_id") == args.entry_id)
                    and describe_entry(self.client, prev_record.get("entry_id", ""))):
                return {**base, "status": "skipped", "entry_id": prev_record.get("entry_id", ""),
                        "page_url": prev_record.get("page_url", ""), "message": "内容未变更，跳过上传（幂等）"}

        task = self._decide(html_path, input_kind, archive_root)
        task.title = title
        if args.dry_run:
            rec = self._dry_record(task, content_hash)
            if task.inline_dir and task.inline_dir.name.startswith(".lxinline_"):
                shutil.rmtree(task.inline_dir, ignore_errors=True)
                rec["inline_dir"] = ""
            return rec
        if task.strategy == "unsupported":
            return self._error_record(task, content_hash, task.error)
        if task.requires_openapi:
            try:
                self.cfg.validate_openapi()
            except AuthError as error:
                msg = ("图片无法继续打包在 ZIP 里（当前超出乐享上传限制），需要配置乐享 OpenAPI 素材接口把图片上传为素材链接"
                       "（https://lexiangla.com/assets/<id>）后内联。请在配置里填写 openapi_app_key / "
                       f"openapi_app_secret / openapi_staff_id（管理后台【开发-接口凭证管理】，需【素材管理】权限）。"
                       f"原始错误：{error}")
                return self._error_record(task, content_hash, msg)
        return self._execute(task, parent_entry_id, content_hash, source_key)

    def _execute(self, task: Task, parent_entry_id: str, content_hash: str, source_key: str) -> dict:
        args = self.args
        title = task.title
        max_html = int(args.max_html_mb * 1024 * 1024)
        prev_record = self.manifest.get(source_key) if self.manifest else {}
        previous = {r["sha"]: r for r in prev_record.get("resources", []) or [] if r.get("sha")}
        temp_folder = ""
        image_temp_folder = ""
        folder_id = ""
        image_folder_id = ""
        heavy_kb: dict[str, dict] = {}
        assets: dict[str, dict] = {}
        asset_map: dict[str, dict] = {}
        rewritten_for_output = ""
        try:
            # 1) heavy resources (video / pdf / office) -> folder entries
            if task.heavy:
                if args.entry_id:
                    folder_id = self.resource_folder(args.entry_id)
                else:
                    folder_id = temp_folder = create_folder(
                        self.client, parent_entry_id, f"〈{title}〉·{args.subdir_name}")
                for item in task.heavy:
                    kb = self.upload_entry(item, folder_id, previous)
                    item["kb_entry"] = kb
                    kb_url = entry_page_url(self.cfg, kb["id"])
                    info = {"kb_url": kb_url}
                    if item["kind"] == "video":
                        info["video_embed_url"] = entry_embed_url(self.cfg, kb["id"])
                    heavy_kb[item["key"]] = {**kb, **info}
                    asset_map[item["key"]] = info

            asset_map.update(_missing_map(task.analysis))

            # 2) strategy-specific final payload
            if task.strategy == "raw_html":
                body = task.text.encode("utf-8")
                entry = self._upload_html_entry(task, parent_entry_id, body)
                html_entry_id = entry.get("id") or args.entry_id or ""
                final_size, zip_size = len(body), 0
                final_text = task.text
            elif task.strategy == "zip_bundle":
                body = task.zip_path.read_bytes() if task.zip_path else b""
                entry = self._upload_bundle_entry(task, parent_entry_id, body)
                html_entry_id = entry.get("id") or args.entry_id or ""
                final_size, zip_size = task.final_size or len(task.base_text.encode("utf-8")), len(body)
                final_text = task.base_text if task.extracted else task.text
                if task.extracted:
                    rewritten_for_output = self._write_output_html(task, final_text)
            elif task.strategy in ("zip_bundle_split", "zip_bundle_compressed"):
                text_real = apply_rewrites(task.base_text, task.analysis, asset_map,
                                           video_embed=args.video_embed, inline_local_files=False)
                if len(text_real.encode("utf-8")) > max_html:
                    raise MCPError(f"改写后单个 HTML 仍有 {_fmt(len(text_real.encode('utf-8')))}，超过 "
                                   f"{args.max_html_mb:g}MB 上限，系统暂不支持")
                zr = self._build_zip(text_real.encode("utf-8"), task.zip_files, "final")
                ok, why = self._fit_check(len(text_real.encode("utf-8")), task.zip_files, zr["size"])
                if not ok:
                    raise MCPError(f"最终上传包未通过体积校验（{why}，链接长度变化导致），系统暂不支持")
                body = zr["path"].read_bytes()
                entry = self._upload_bundle_entry(task, parent_entry_id, body)
                html_entry_id = entry.get("id") or args.entry_id or ""
                final_size, zip_size = len(text_real.encode("utf-8")), len(body)
                final_text = text_real
                rewritten_for_output = self._write_output_html(task, final_text)
            else:  # openapi_assets
                text3 = apply_rewrites(task.base_text, task.analysis, asset_map,
                                       video_embed=args.video_embed, inline_local_files=False)
                analysis3 = analyze_html(text3, task.html_path.parent)
                tmpdir = Path(tempfile.mkdtemp(prefix="lxasset_", dir=str(self.work)))
                for r in analysis3.resources.values():
                    if r.missing or r.kind not in ("image", "audio"):
                        continue
                    asset = self.asset_for_resource(r, tmpdir)
                    url = self.embed_url(asset)
                    assets[r.key] = {**asset, "embed_url": url}
                    asset_map[r.key] = {"embed_url": url, "kb_url": url}
                img_rels = set()
                for r in analysis3.resources.values():
                    if not r.missing and r.kind == "image" and r.key in assets and r.path:
                        rel = _rel_under(r.path, task.html_path.parent)
                        if rel:
                            img_rels.add(rel)
                image_items = [f for f in task.files if f["kind"] == "image" and f["rel"] in img_rels]
                if image_items:
                    if args.entry_id:
                        image_folder_id = self.entry_subfolder(args.entry_id, args.image_subdir_name)
                    else:
                        image_folder_id = image_temp_folder = create_folder(
                            self.client, parent_entry_id, f"〈{title}〉·{args.image_subdir_name}")
                    for item in image_items:
                        item["image_kb"] = self.upload_entry(item, image_folder_id, previous)
                text4 = apply_rewrites(text3, analysis3, asset_map,
                                       video_embed=args.video_embed, inline_local_files=True)
                if len(text4.encode("utf-8")) > max_html:
                    raise MCPError(f"素材化后单个 HTML 仍有 {_fmt(len(text4.encode('utf-8')))}，超过 "
                                   f"{args.max_html_mb:g}MB 上限，系统暂不支持")
                analysis4 = analyze_html(text4, task.html_path.parent)
                leftover = _collect_files(analysis4, [], task.html_path.parent)
                final_text = text4
                if leftover:
                    rem_map = {f["rel"]: f["path"] for f in leftover}
                    zr = self._build_zip(text4.encode("utf-8"), rem_map, "assets_rem")
                    ok, why = self._fit_check(len(text4.encode("utf-8")), rem_map, zr["size"])
                    if ok:
                        body = zr["path"].read_bytes()
                        entry = self._upload_bundle_entry(task, parent_entry_id, body)
                        html_entry_id = entry.get("id") or args.entry_id or ""
                        final_size, zip_size = len(text4.encode("utf-8")), len(body)
                        task.steps.append(f"素材化后仍有非图片本地文件，打包 ZIP {_fmt(zr['size'])} 上传")
                    else:
                        raise MCPError(f"素材化后剩余本地文件打包未通过体积校验（{why}），暂不支持")
                else:
                    body = text4.encode("utf-8")
                    entry = self._upload_html_entry(task, parent_entry_id, body)
                    html_entry_id = entry.get("id") or args.entry_id or ""
                    final_size, zip_size = len(body), 0
                rewritten_for_output = self._write_output_html(task, final_text)

            # 3) hang the temp folder under the HTML entry
            if temp_folder:
                move_entry(self.client, temp_folder, html_entry_id)
                rename_entry(self.client, temp_folder, args.subdir_name)
                temp_folder = ""
            if image_temp_folder:
                move_entry(self.client, image_temp_folder, html_entry_id)
                rename_entry(self.client, image_temp_folder, args.image_subdir_name)
                image_temp_folder = ""

            # 4) stale children
            stale, pruned = [], []
            if folder_id:
                keep = {it["kb_entry"]["id"] for it in task.heavy if it.get("kb_entry")}
                for child in list_children(self.client, folder_id):
                    if child.get("id") in keep:
                        continue
                    item = {"id": child.get("id"), "name": child.get("name"), "entry_type": child.get("entry_type")}
                    if args.prune:
                        delete_entry(self.client, child["id"])
                        pruned.append(item)
                    else:
                        stale.append(item)
            if image_folder_id:
                keep_img = {it["image_kb"]["id"] for it in task.files if it.get("image_kb")}
                for child in list_children(self.client, image_folder_id):
                    if child.get("id") in keep_img:
                        continue
                    item = {"id": child.get("id"), "name": child.get("name"), "entry_type": child.get("entry_type")}
                    if args.prune:
                        delete_entry(self.client, child["id"])
                        pruned.append(item)
                    else:
                        stale.append(item)

            rows = self._rows(task, heavy_kb=heavy_kb, assets=assets)
            record = {
                **self._base_record(task, content_hash),
                "status": "degraded" if task.degraded else "succeed",
                "entry_id": html_entry_id,
                "page_url": entry_page_url(self.cfg, html_entry_id),
                "html_size_after": final_size,
                "zip_size": zip_size,
                "rewritten_html": rewritten_for_output,
                "folder": {"entry_id": folder_id, "name": args.subdir_name, "under_html_entry": bool(folder_id)},
                "image_folder": {"entry_id": image_folder_id, "name": args.image_subdir_name,
                                 "under_html_entry": bool(image_folder_id)},
                "resources": rows,
                "degraded_resources": task.degraded,
                "missing_resources": task.missing,
                "stale_entries": stale,
                "pruned_entries": pruned,
                "message": "上传成功：" + "；".join(task.steps)
                           + ("（视频为链接卡片，不能页内播放）" if task.degraded else "")
                           + (f"；资源目录里有 {len(stale)} 个未被引用的旧条目，可加 --prune 清理" if stale else ""),
            }
            if self.manifest:
                self.manifest.upsert(source_key, {**record, "uploaded_at": int(time.time())})
            return record
        except Exception:
            if temp_folder and self.client is not None:
                delete_entry_quiet(self.client, temp_folder)
            if image_temp_folder and self.client is not None:
                delete_entry_quiet(self.client, image_temp_folder)
            raise


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    try:
        dl = Limits.load(None, None)
    except LimitsError:
        dl = Limits(copy.deepcopy(BUILTIN_DEFAULTS), ["builtin"])
    p = argparse.ArgumentParser(
        prog="html_media_upload.py",
        description="上传 HTML（单文件或目录）到乐享：默认只用 MCP，按体积自动选 raw / ZIP / 拆分 / 压缩 / 素材 策略。"
                    "阈值来自 config/default/limits.json（可用 --profile 的 limits.json 或 --limits-file 覆盖）。")
    p.add_argument("source", help="源 HTML 文件，或包含入口 HTML（index.html 或唯一的 .html）的目录")
    p.add_argument("--target-url", help="乐享目标目录 URL（/pages/<id>）")
    p.add_argument("--parent-entry-id", help="目标父节点 entry_id")
    p.add_argument("--entry-id", help="原地更新已有 HTML 条目（/pages/<id>）；不加则新建")
    p.add_argument("--name", help="条目标题（默认取 HTML 文件名；index.html 时取所在目录名）")
    p.add_argument("--profile", help="profile 名（config/<name>/config.json；存在 config/<name>/limits.json 时覆盖默认阈值）")
    p.add_argument("--config-file", help="凭证配置文件路径")
    p.add_argument("--limits-file", help=f"阈值配置文件（默认 {DEFAULT_LIMITS_FILE}；字段说明见该文件）")
    p.add_argument("--mcp-base-url", help="临时覆盖 MCP 地址")
    p.add_argument("--video-embed", choices=["iframe", "card"], default="iframe",
                   help="视频改写方式：iframe=内嵌乐享视频条目页、页内可播（默认）；card=链接卡片")
    p.add_argument("--embed-mode", choices=["assets", "public"], default="assets",
                   help="步骤6 素材链接：assets=lexiangla.com/assets/<id>（默认）；public=公网 CDN")
    p.add_argument("--subdir-name", default=None,
                   help=f"HTML 条目下存放视频/附件的目录名（默认 {dl.subdir_name}）")
    p.add_argument("--image-subdir-name", default=None,
                   help=f"步骤6（openapi_assets）模式下图片副本目录名（默认 {dl.image_subdir_name}，挂在 HTML 条目下）")
    p.add_argument("--no-archive", action="store_true", help="已废弃（新版不再为图片/音频创建目录副本），保留兼容")
    p.add_argument("--extract-inline", dest="extract_inline", action="store_true", default=True,
                   help="超限时把内嵌 base64 媒体提取成本地文件再处理（默认开启）")
    p.add_argument("--no-extract-inline", dest="extract_inline", action="store_false",
                   help=f"不提取内嵌 base64（HTML 超 {dl.max_html_mb:g}MB 时通常只能报不支持）")
    p.add_argument("--inline-dir", help="内嵌媒体提取目录（默认源文件旁的 <文件名>_embedded/，须在 HTML 所在目录内）")
    p.add_argument("--inline-min-mb", type=float, default=None,
                   help=f"只提取不小于该体积（MB）的内嵌图片；更小的保持内联（视频、PDF/Office 附件始终提取；"
                        f"默认 {dl.inline_min_mb:g}；HTML 超限时自动下调，下限 {dl.inline_image_floor_mb:g}）")
    p.add_argument("--max-html-mb", type=float, default=None,
                   help=f"单个 HTML 体积上限（MB，默认 {dl.max_html_mb:g}）；超限触发剥离，处理后仍超限则报不支持")
    p.add_argument("--max-zip-mb", type=float, default=None,
                   help=f"HTML ZIP bundle 体积上限（MB，默认 {dl.max_zip_mb:g}）")
    p.add_argument("--no-compress-images", action="store_true",
                   help="上传包超限时不压缩图片，直接进入 OpenAPI 素材步骤")
    p.add_argument("--prune", action="store_true", help="删除资源目录里未被当前 HTML 引用的旧条目")
    p.add_argument("--output-html", help="改写后 HTML 输出路径（默认同目录 <stem>.lexiang.html）")
    p.add_argument("--in-place", action="store_true", help="直接覆盖源 HTML")
    p.add_argument("--dry-run", action="store_true", help="只分析并给出策略/体积，不上传")
    p.add_argument("--force", action="store_true", help="忽略幂等检查，强制重传")
    p.add_argument("--no-incremental", action="store_true", help="不读写 manifest")
    p.add_argument("--manifest-path", help=f"manifest 路径（默认 {dl.manifest_resolved()}）")
    p.add_argument("--json", action="store_true", help="stdout 只输出 JSON")
    p.add_argument("--version", action="version", version=f"html_media_upload {VERSION}")
    return p


def apply_limits(args, log) -> Limits:
    """Load thresholds from config/default/limits.json (+ profile / --limits-file) and
    fill CLI defaults; CLI-explicit values win."""
    limits = Limits.load(args.profile, args.limits_file, log=log)
    if args.max_html_mb is None:
        args.max_html_mb = limits.max_html_mb
    if args.max_zip_mb is None:
        args.max_zip_mb = limits.max_zip_mb
    if args.inline_min_mb is None:
        args.inline_min_mb = limits.inline_min_mb
    if not args.subdir_name:
        args.subdir_name = limits.subdir_name
    if not args.image_subdir_name:
        args.image_subdir_name = limits.image_subdir_name
    args.limits = limits
    configure_layout(limits.layout)
    return limits


def summarize(results: list[dict]) -> dict:
    count = lambda s: sum(1 for r in results if r.get("status") == s)  # noqa: E731
    return {"total": len(results), "succeed": count("succeed"), "degraded": count("degraded"),
            "skipped": count("skipped"), "failed": count("error"), "dry_run": count("dry_run")}


def resolve_source(source: Path) -> tuple[Path, str, Path] | None:
    """Return (main_html, input_kind, archive_root) or None (error printed)."""
    if source.is_file():
        if source.suffix.lower() not in (".html", ".htm"):
            print(f"错误：{source} 不是 .html / .htm 文件", file=sys.stderr)
            return None
        return source, "file", source.parent
    if source.is_dir():
        for name in ("index.html", "index.htm"):
            cand = source / name
            if cand.is_file():
                return cand, "directory", source
        htmls = sorted(p for p in [*source.glob("*.html"), *source.glob("*.htm")]
                       if not p.name.endswith(".lexiang.html"))
        if len(htmls) == 1:
            return htmls[0], "directory", source
        if len(htmls) > 1:
            names = ", ".join(p.name for p in htmls[:5])
            print(f"错误：目录 {source} 下有多个 HTML（{names}…）且没有 index.html，无法确定入口；请直接指定入口 HTML 文件",
                  file=sys.stderr)
            return None
        print(f"错误：目录 {source} 下没有 .html / .htm 文件", file=sys.stderr)
        return None
    print(f"错误：{source} 不存在", file=sys.stderr)
    return None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = (lambda msg: print(msg, file=sys.stderr)) if not args.json else (lambda msg: None)
    try:
        limits = apply_limits(args, log)
    except LimitsError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2
    log(f"阈值配置：{', '.join(limits.sources)}（HTML ≤ {args.max_html_mb:g}MB，ZIP ≤ {args.max_zip_mb:g}MB，"
        f"代理资源 ≤ {limits.proxied_max_total_mb:g}MB）")

    source = Path(args.source).expanduser()
    resolved = resolve_source(source)
    if resolved is None:
        return 2
    main_html, input_kind, archive_root = resolved

    client = api = cfg = None
    parent_entry_id = ""
    if not args.dry_run:
        try:
            cfg = Config.load(args.profile, args.config_file)
            if args.mcp_base_url:
                cfg.mcp_base_url = args.mcp_base_url
            client = MCPClient(cfg)
        except (AuthError, MCPError) as error:
            print(f"初始化失败：{error}", file=sys.stderr)
            return 3
        api = OpenApiClient(cfg)
        parent_entry_id = args.parent_entry_id or (parse_lexiang_url(args.target_url) if args.target_url else "")
        if not parent_entry_id and not args.entry_id:
            parent_entry_id = resolve_target_from_config(client, cfg, log)
        if not parent_entry_id and not args.entry_id:
            print("错误：需要 --parent-entry-id / --target-url / --entry-id，或在配置里设 target_space_id / target_entry_id",
                  file=sys.stderr)
            return 2

    manifest = None
    if not args.no_incremental and not args.dry_run:
        manifest = Manifest(Path(args.manifest_path).expanduser() if args.manifest_path else limits.manifest_resolved())

    uploader = Uploader(client, api, cfg, args, manifest, log)
    results, exit_code = [], 0
    try:
        log(f"处理：{main_html}（{input_kind}）")
        try:
            rec = uploader.process(main_html, parent_entry_id, input_kind=input_kind, archive_root=archive_root)
            log(f"  -> {rec['status']}: {rec.get('page_url', '') or rec.get('message', '')}")
        except (AuthError, MCPError) as error:
            rec, exit_code = {"source": str(main_html), "status": "error", "message": str(error)}, 1
        except Exception as error:  # noqa: BLE001
            rec, exit_code = {"source": str(main_html), "status": "error",
                              "message": f"{type(error).__name__}: {error}"}, 1
        results.append(rec)
        if rec["status"] == "error":
            exit_code = 1
            log(f"  -> 失败：{rec['message']}")
    finally:
        shutil.rmtree(uploader.work, ignore_errors=True)

    print(json.dumps({"results": results, "summary": summarize(results)}, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
