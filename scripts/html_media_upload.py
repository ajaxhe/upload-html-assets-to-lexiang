#!/usr/bin/env python3
"""Upload an HTML file that references local media to Lexiang as ONE raw .html entry.

Pipeline (per HTML file):
  1. analyze local references (html_refs.analyze_html)
  2. images / audio            -> OpenAPI assets  -> https://lexiangla.com/assets/<id> (inline <img>/<audio>)
  3. referenced files          -> KB entries inside ONE child folder of the HTML entry
                                  (default "引用资源", no per-type sub folders)
       video (mp4/mov/...)     -> real video entry (VOD channel) -> <video> replaced by an <iframe>
                                  of the entry page (plays inline in the Lexiang HTML preview)
       other (pdf/zip/...)     -> file entry -> <a href> rewritten to the entry page
       images / audio          -> archive copies (skip with --no-archive)
  4. rewrite the HTML (no local refs left; local CSS/JS inlined) -> <stem>.lexiang.html
  5. upload the rewritten HTML as a single raw .html file (new entry or --entry-id in place)

Modules: lexiang_client.py (network), html_refs.py (parsing / rewriting).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from html_refs import (
    AUDIO_ASSET_EXTS,
    IMAGE_ASSET_EXTS,
    Analysis,
    Resource,
    analyze_html,
    apply_rewrites,
    cleanup_inline_dir,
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

DEFAULT_SUBDIR_NAME = "引用资源"
# older default names: an existing folder with one of these names is renamed on update
LEGACY_SUBDIR_NAMES = ("引用资源（请勿删除）",)
MANIFEST_PATH = SKILL_DIR / "manifests" / "html-media-import.json"
MAX_BUNDLE_ZIP_BYTES = 20 * 1024 * 1024  # upload-html-to-lexiang bundle limit (hint only)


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
# Media conversion for the assets API (png/jpg/jpeg/gif, mp3/wav/ogg only)
# --------------------------------------------------------------------------- #
def _run(cmd: list[str]) -> bool:
    try:
        return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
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


# --------------------------------------------------------------------------- #
# Planning
# --------------------------------------------------------------------------- #
def _poster_only(res: Resource, args) -> bool:
    return set(res.roles) == {"poster"} and args.video_embed == "iframe"


def needs_asset(res: Resource, args) -> bool:
    return not res.missing and res.kind in ("image", "audio") and not _poster_only(res, args)


def needs_archive(res: Resource, args) -> bool:
    if res.missing or _poster_only(res, args):
        return False
    if res.kind in ("video", "other"):
        return True
    if "a_href" in res.roles or any(r in res.roles for r in ("object_data", "embed_src")):
        return True  # linked file: the link target is the KB entry
    return not args.no_archive


def plan_action(res: Resource, args) -> str:
    if res.missing:
        return "missing"
    if _poster_only(res, args):
        return "unused (poster of embedded video)"
    if res.kind == "video":
        return f"video-entry+{args.video_embed}"
    parts = []
    if needs_asset(res, args):
        parts.append("asset")
    if needs_archive(res, args):
        parts.append("archive" if parts else "archive+link")
    return "+".join(parts)


def compute_hash(raw: bytes, analysis: Analysis, args) -> str:
    h = hashlib.sha256()
    h.update(f"v4|{args.video_embed}|{args.embed_mode}|{args.no_archive}|{args.subdir_name}|".encode())
    h.update(raw)
    for key in sorted(analysis.resources):
        h.update(key.encode() + b"|" + analysis.resources[key].sha.encode())
    for key in sorted(analysis.css_files):
        h.update(key.encode() + analysis.css_files[key]["text"].encode("utf-8", "replace"))
    for key in sorted(analysis.js_files):
        h.update(key.encode() + analysis.js_files[key].encode("utf-8", "replace"))
    return h.hexdigest()


def resource_row(res: Resource, args) -> dict:
    return {"ref": res.ref_display, "resolved": str(res.path or ""), "kind": res.kind, "size": res.size,
            "roles": res.roles, "action": plan_action(res, args)}


# --------------------------------------------------------------------------- #
# Uploader
# --------------------------------------------------------------------------- #
class Uploader:
    def __init__(self, client: MCPClient | None, api: OpenApiClient | None, cfg: Config | None,
                 args, manifest: Manifest | None, log) -> None:
        self.client, self.api, self.cfg = client, api, cfg
        self.args, self.manifest, self.log = args, manifest, log

    # ---- resources -------------------------------------------------------
    def asset_for(self, res: Resource, tmpdir: Path) -> dict:
        key = f"{res.sha}|{res.kind}"
        if self.manifest and key in self.manifest.asset_cache:
            return self.manifest.asset_cache[key]
        path, note = prepare_for_asset(res.path, res.kind, tmpdir)
        self.log(f"  素材上传：{res.ref_display}")
        asset = self.api.upload_asset(path, res.kind, is_public=1)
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

    def archive(self, res: Resource, folder_id: str, previous: dict) -> dict:
        prev = previous.get(res.sha) or {}
        entry = describe_entry(self.client, prev.get("kb_entry_id", ""))
        if entry and entry.get("parent_id") == folder_id and entry.get("extension") != "pkg":
            return {"id": entry["id"], "name": entry.get("name", ""), "entry_type": entry.get("entry_type", ""),
                    "reused": True}
        self.log(f"  上传到乐享：{res.ref_display}")
        entry = upload_local_file(self.client, folder_id, res.path)
        return {"id": entry.get("id", ""), "name": entry.get("name", ""), "entry_type": entry.get("entry_type", ""),
                "status": (entry.get("status") or {}).get("status", "")}

    def resource_folder(self, html_entry_id: str) -> str:
        """Folder under an existing HTML entry; a legacy-named folder is renamed in place."""
        name = self.args.subdir_name
        legacy = None
        for child in list_children(self.client, html_entry_id):
            if child.get("entry_type") != "folder":
                continue
            if child.get("name") == name:
                return child["id"]
            if legacy is None and child.get("name") in LEGACY_SUBDIR_NAMES:
                legacy = child
        if legacy:
            self.log(f"  资源目录改名：{legacy['name']} -> {name}")
            rename_entry(self.client, legacy["id"], name)
            return legacy["id"]
        return create_folder(self.client, html_entry_id, name)

    # ---- main ------------------------------------------------------------
    def process(self, html_path: Path, parent_entry_id: str) -> dict:
        args = self.args
        source_key = str(html_path.resolve())
        raw = html_path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        title = args.name or html_path.stem  # 默认用文件名（不含扩展名），与本地文件一一对应

        # base64 media embedded in the HTML -> real files next to it, then uploaded separately
        inline_dir: Path | None = None
        extracted: list[dict] = []
        work_dir = html_path.parent
        if args.extract_inline:
            target = (Path(args.inline_dir).expanduser() if args.inline_dir
                      else html_path.with_name(f"{html_path.stem}_embedded"))
            inline_dir = Path(tempfile.mkdtemp(prefix="lxinline_")) if args.dry_run else target
            text, extracted = extract_inline_media(text, inline_dir, args.inline_min_mb * 1024 * 1024)
            pruned = cleanup_inline_dir(inline_dir, extracted) if extracted else []
            if pruned:
                self.log(f"  清理上次提取的 {pruned} 个文件")
            if extracted:
                work_dir = inline_dir
                self.log(f"  内嵌媒体：{len(extracted)} 个文件写入 {inline_dir}")
        html_size_after = len(text.encode("utf-8"))
        analysis = analyze_html(text, work_dir)
        resources = list(analysis.resources.values())
        content_hash = compute_hash(raw, analysis, args)
        base = {"source": str(html_path), "title": title}
        inline_info = {
            "inline_extracted": [{k: i[k] for k in ("name", "kind", "size", "mime")} for i in extracted],
            "inline_dir": str(inline_dir) if extracted else "",
            "html_size_before": len(raw),
            "html_size_after": html_size_after,
        }

        if args.dry_run:
            assets_size = sum(r.size for r in resources if not r.missing)
            result = {**base, "status": "dry_run", "content_hash": content_hash[:12], **inline_info,
                      "html_size": html_size_after, "assets_total_size": assets_size,
                      "would_exceed_bundle_20mb": html_size_after + assets_size > MAX_BUNDLE_ZIP_BYTES,
                      "inline_css": len(analysis.css_files), "inline_js": len(analysis.js_files),
                      "resources": [resource_row(r, args) for r in resources],
                      "message": "dry-run 完成，未上传"}
            if extracted and inline_dir is not None:
                shutil.rmtree(inline_dir, ignore_errors=True)
            return result

        prev_record = self.manifest.get(source_key) if self.manifest else {}
        if (prev_record and not args.force and prev_record.get("content_hash") == content_hash
                and (not args.entry_id or prev_record.get("entry_id") == args.entry_id)
                and describe_entry(self.client, prev_record.get("entry_id", ""))):  # deleted in Lexiang -> re-upload
            return {**base, "status": "skipped", "entry_id": prev_record.get("entry_id", ""),
                    "page_url": prev_record.get("page_url", ""), "message": "内容未变更，跳过上传（幂等）"}
        previous = {r["sha"]: r for r in prev_record.get("resources", []) or [] if r.get("sha")}

        if any(needs_asset(r, args) for r in resources):
            self.cfg.validate_openapi()
        tmpdir = Path(tempfile.mkdtemp(prefix="lxmedia_"))
        temp_folder = ""
        try:
            # 1. inline assets
            for res in resources:
                if needs_asset(res, args):
                    res.asset = self.asset_for(res, tmpdir)

            # 2. referenced files -> one folder under the HTML entry
            to_archive = [r for r in resources if needs_archive(r, args)]
            folder_id = ""
            if to_archive:
                if args.entry_id:
                    folder_id = self.resource_folder(args.entry_id)
                else:
                    # the HTML entry does not exist yet: build the folder as a sibling, move it under later
                    folder_id = temp_folder = create_folder(self.client, parent_entry_id, f"〈{title}〉·{args.subdir_name}")
                for res in to_archive:
                    res.kb_entry = self.archive(res, folder_id, previous)

            # 3. rewrite
            mapping, rows, degraded, missing = {}, [], [], []
            for res in resources:
                info = {"missing": res.missing, "ref_display": res.ref_display, "path": str(res.path or "")}
                row = {**resource_row(res, args), "sha": res.sha}
                if res.asset:
                    info["embed_url"] = self.embed_url(res.asset)
                    row.update({"asset_id": res.asset.get("asset_id", ""), "embed_url": info["embed_url"],
                                "public_url": res.asset.get("public_url", "")})
                    if res.asset.get("note"):
                        row["note"] = res.asset["note"]
                if res.kb_entry:
                    info["kb_url"] = entry_page_url(self.cfg, res.kb_entry["id"])
                    if res.kind == "video":
                        info["video_embed_url"] = entry_embed_url(self.cfg, res.kb_entry["id"])
                        row["video_embed_url"] = info["video_embed_url"]
                    row.update({"kb_entry_id": res.kb_entry["id"], "kb_url": info["kb_url"],
                                "kb_entry_type": res.kb_entry.get("entry_type", "")})
                if res.missing:
                    missing.append(res.ref_display)
                if res.kind == "video" and args.video_embed == "card":
                    degraded.append(res.ref_display)
                mapping[res.key] = info
                rows.append(row)
            rewritten = apply_rewrites(text, analysis, mapping, video_embed=args.video_embed)
            out_path = html_path if args.in_place else (
                Path(args.output_html).expanduser() if args.output_html
                else html_path.with_name(html_path.stem + ".lexiang.html"))
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rewritten, encoding="utf-8")
            body = rewritten.encode("utf-8")

            # 4. upload the single HTML
            if args.entry_id:
                meta = describe_entry(self.client, args.entry_id) or {}
                if meta.get("entry_type") != "file":
                    raise MCPError(f"entry {args.entry_id} 的 entry_type={meta.get('entry_type')!r}，只有 file 类型支持原地更新")
                entry = upload_bytes(self.client, args.entry_id, body, f"{title}.html", "text/html",
                                     extension="html", file_id=meta.get("target_id", ""))
                html_entry_id = entry.get("id") or args.entry_id
            else:
                entry = upload_bytes(self.client, parent_entry_id, body, f"{title}.html", "text/html", extension="html")
                html_entry_id = entry.get("id", "")

            # 5. hang the folder under the HTML entry
            if temp_folder:
                move_entry(self.client, temp_folder, html_entry_id)
                rename_entry(self.client, temp_folder, args.subdir_name)
                temp_folder = ""

            # 6. stale children in the folder (legacy layout / removed refs)
            stale, pruned = [], []
            if folder_id:
                keep = {r.kb_entry["id"] for r in to_archive if r.kb_entry}
                for child in list_children(self.client, folder_id):
                    if child.get("id") in keep:
                        continue
                    item = {"id": child.get("id"), "name": child.get("name"), "entry_type": child.get("entry_type")}
                    if args.prune:
                        delete_entry(self.client, child["id"])
                        pruned.append(item)
                    else:
                        stale.append(item)

            too_big = len(body) > args.max_html_mb * 1024 * 1024
            record = {
                **base, "status": "degraded" if degraded else "succeed",
                "html_size_warning": too_big,
                **inline_info,
                "entry_id": html_entry_id, "page_url": entry_page_url(self.cfg, html_entry_id),
                "video_embed": args.video_embed, "embed_mode": args.embed_mode,
                "content_hash": content_hash, "rewritten_html": str(out_path), "html_size": len(body),
                "folder": {"entry_id": folder_id, "name": args.subdir_name, "under_html_entry": bool(folder_id)},
                "resources": rows, "degraded_resources": degraded, "missing_resources": missing,
                "stale_entries": stale, "pruned_entries": pruned,
                "message": "上传成功" + ("（视频为链接卡片，不能页内播放）" if degraded else "")
                           + (f"；内嵌媒体已提取 {len(extracted)} 个文件到 {inline_dir}"
                              f"（{inline_info['html_size_before'] // 1024} KB -> {len(body) // 1024} KB）" if extracted else "")
                           + (f"；HTML 仍有 {len(body) // 1024 // 1024} MB，超过 {args.max_html_mb} MB 建议再精简" if too_big else "")
                           + (f"；资源目录里有 {len(stale)} 个未被引用的旧条目，可加 --prune 清理" if stale else ""),
            }
            if self.manifest:
                self.manifest.upsert(source_key, {**record, "uploaded_at": int(time.time())})
            return record
        except Exception:
            if temp_folder and self.client is not None:
                delete_entry_quiet(self.client, temp_folder)
            raise
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="html_media_upload.py",
        description="上传引用本地图片/音频/视频/附件的 HTML 到乐享：资源先传乐享，改写引用后单文件上传 HTML。")
    p.add_argument("source", help="源 HTML 文件，或包含 .html 的目录")
    p.add_argument("--target-url", help="乐享目标目录 URL（/pages/<id>）")
    p.add_argument("--parent-entry-id", help="目标父节点 entry_id")
    p.add_argument("--entry-id", help="原地更新已有 HTML 条目（/pages/<id>）；不加则新建")
    p.add_argument("--name", help="条目标题（默认取 HTML 文件名，不含扩展名）")
    p.add_argument("--profile", help="凭证 profile（config/<name>/config.json）")
    p.add_argument("--config-file", help="配置文件路径")
    p.add_argument("--mcp-base-url", help="临时覆盖 MCP 地址")
    p.add_argument("--video-embed", choices=["iframe", "card"], default="iframe",
                   help="视频改写方式：iframe=内嵌乐享视频条目页、页内可播（默认）；card=链接卡片")
    p.add_argument("--embed-mode", choices=["assets", "public"], default="assets",
                   help="图片/音频链接：assets=lexiangla.com/assets/<id>（默认）；public=公网 CDN 地址")
    p.add_argument("--subdir-name", default=DEFAULT_SUBDIR_NAME, help=f"HTML 条目下的资源目录名（默认 {DEFAULT_SUBDIR_NAME}）")
    p.add_argument("--no-archive", action="store_true", help="图片/音频不在资源目录留副本（视频与链接文件仍会上传）")
    p.add_argument("--extract-inline", dest="extract_inline", action="store_true", default=True,
                   help="把 HTML 里内嵌的 base64 图片/音频/视频提取成本地文件再分别上传（默认开启）")
    p.add_argument("--no-extract-inline", dest="extract_inline", action="store_false",
                   help="保留内嵌 base64，不做提取（文件会很大，通常不建议）")
    p.add_argument("--inline-dir", help="内嵌媒体提取目录（默认源文件旁的 <文件名>_embedded/）")
    p.add_argument("--inline-min-mb", type=float, default=1.0,
                   help="只提取不小于该体积（MB）的内嵌图片/视频，更小的保持内联（默认 1）")
    p.add_argument("--max-html-mb", type=int, default=10,
                   help="上传的 HTML 超过该体积（MB）时在结果里告警（默认 10）")
    p.add_argument("--prune", action="store_true", help="删除资源目录里未被当前 HTML 引用的旧条目（含旧版分类子目录）")
    p.add_argument("--output-html", help="改写后 HTML 输出路径（默认同目录 <stem>.lexiang.html）")
    p.add_argument("--in-place", action="store_true", help="直接覆盖源 HTML")
    p.add_argument("--dry-run", action="store_true", help="只分析，不上传")
    p.add_argument("--force", action="store_true", help="忽略幂等检查，强制重传")
    p.add_argument("--no-incremental", action="store_true", help="不读写 manifest")
    p.add_argument("--manifest-path", help=f"manifest 路径（默认 {MANIFEST_PATH}）")
    p.add_argument("--json", action="store_true", help="stdout 只输出 JSON")
    p.add_argument("--version", action="version", version=f"html_media_upload {VERSION}")
    return p


def summarize(results: list[dict]) -> dict:
    count = lambda s: sum(1 for r in results if r.get("status") == s)  # noqa: E731
    return {"total": len(results), "succeed": count("succeed"), "degraded": count("degraded"),
            "skipped": count("skipped"), "failed": count("error"), "dry_run": count("dry_run")}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = (lambda msg: print(msg, file=sys.stderr)) if not args.json else (lambda msg: None)

    source = Path(args.source).expanduser()
    if source.is_file():
        if source.suffix.lower() not in (".html", ".htm"):
            print(f"错误：{source} 不是 .html / .htm 文件", file=sys.stderr)
            return 2
        html_files = [source]
    elif source.is_dir():
        html_files = sorted(p for p in [*source.glob("*.html"), *source.glob("*.htm")]
                            if not p.name.endswith(".lexiang.html"))
        if not html_files:
            print(f"错误：目录 {source} 下没有 .html / .htm 文件", file=sys.stderr)
            return 2
    else:
        print(f"错误：{source} 不存在", file=sys.stderr)
        return 2
    if args.entry_id and len(html_files) != 1:
        print("错误：--entry-id 只能与单个 HTML 文件配合使用", file=sys.stderr)
        return 2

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
        manifest = Manifest(Path(args.manifest_path).expanduser() if args.manifest_path else MANIFEST_PATH)

    uploader = Uploader(client, api, cfg, args, manifest, log)
    results, exit_code = [], 0
    for html_file in html_files:
        log(f"处理：{html_file.name}")
        try:
            rec = uploader.process(html_file, parent_entry_id)
            log(f"  -> {rec['status']}: {rec.get('page_url', '') or rec.get('message', '')}")
        except (AuthError, MCPError) as error:
            rec, exit_code = {"source": str(html_file), "status": "error", "message": str(error)}, 1
        except Exception as error:  # noqa: BLE001 - keep batch alive
            rec, exit_code = {"source": str(html_file), "status": "error", "message": f"{type(error).__name__}: {error}"}, 1
        results.append(rec)
        if rec["status"] == "error":
            log(f"  -> 失败：{rec['message']}")

    print(json.dumps({"results": results, "summary": summarize(results)}, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
