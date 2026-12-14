#!/usr/bin/env python3
"""Upload an HTML file (with local images/audio/video/attachments) to Lexiang.

Why this skill exists
---------------------
The classic HTML ZIP-bundle upload is capped at 20 MB (HTML + all local
assets). When an HTML references big local media (videos, large images...)
the bundle can no longer be uploaded. This skill avoids bundling entirely:

  1. detect every local relative reference in the HTML
     (img / source / srcset / video / audio / poster / CSS url() / a href ...)
  2. upload each referenced file to Lexiang:
       - images (png/jpg/jpeg/gif) and audio (mp3/wav/ogg) -> Lexiang assets
         via OpenAPI POST /cgi-bin/v1/assets -> durable URLs
         * https://lexiangla.com/assets/<asset_id>  (default, renders inline
           inside the Lexiang HTML preview, verified 2026-12-14)
         * or the public_url CDN link (--embed-mode public)
       - video -> archived into the KB subfolder; the <video> element is
         rewritten into a link card (Lexiang gives no durable inline URL for
         videos; see references/lexiang-api-notes.md)
       - other local files / <a href> attachments -> KB file entry, href
         rewritten to the Lexiang entry page URL
       - local CSS / JS -> inlined into the single HTML
  3. rewrite the HTML so it references NO local files
  4. upload the rewritten HTML as ONE raw .html file (previewable, no 20MB
     bundle limit)
  5. organize the referenced files as KB entries under a dedicated child
     folder of the HTML entry, split by category (图片 / 音频 / 视频 / 其他文件)
     for tidiness; inline links point at Lexiang assets, so deleting that
     folder never breaks the rendered page.

Config: config/<profile>/config.json (default: config/default/config.json).
Required fields:
  mcp_token, company_from, target_space_id (same as upload-html-to-lexiang)
  openapi_app_key, openapi_app_secret, openapi_staff_id, api_base
Fallbacks when fields are absent:
  - OpenAPI creds <- ~/.lexiang/openapi.json (app_key/app_secret/staff_id/api_base)
  - MCP creds     <- ../upload-html-to-lexiang/config/<profile>/config.json
"""
from __future__ import annotations

import argparse
import hashlib
import html as html_mod
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

VERSION = "0.2.0"
DEFAULT_MCP_BASE_URL = "https://mcp.lexiang-app.com/mcp"
DEFAULT_API_BASE = "https://lxapi.lexiangla.com"
DEFAULT_WEB_BASE = "https://lexiangla.com"
DEFAULT_SUBDIR_NAME = "引用资源（请勿删除）"
CATEGORY_DIRS = {"image": "图片", "audio": "音频", "video": "视频", "other": "其他文件"}
# Lexiang bundle limit (only relevant for messaging / decision hints)
MAX_BUNDLE_ZIP_BYTES = 20 * 1024 * 1024

IMAGE_ASSET_EXTS = {".png", ".jpg", ".jpeg", ".gif"}
IMAGE_CONVERT_EXTS = {".webp", ".bmp", ".svg", ".tif", ".tiff", ".ico", ".avif", ".heic"}
AUDIO_ASSET_EXTS = {".mp3", ".wav", ".ogg"}
AUDIO_CONVERT_EXTS = {".m4a", ".aac", ".flac", ".opus", ".wma", ".amr"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v", ".ogv", ".avi", ".mkv", ".wmv", ".flv"}
CSS_EXTS = {".css"}
JS_EXTS = {".js", ".mjs"}

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
CONFIG_DIR = SKILL_DIR / "config"
DEFAULT_CONFIG_FILE = CONFIG_DIR / "default" / "config.json"
MANIFEST_PATH = SKILL_DIR / "manifests" / "html-media-import.json"
SIBLING_HTML_SKILL = SKILL_DIR.parent / "upload-html-to-lexiang"
HOME_OPENAPI_FILE = Path("~/.lexiang/openapi.json").expanduser()
PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
ENTRY_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class AuthError(RuntimeError):
    pass


class MCPError(RuntimeError):
    pass


class VodRouteError(RuntimeError):
    """file_apply_upload routed the file to the VOD channel (broken for now)."""


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    mcp_token: str = ""
    company_from: str = ""
    mcp_base_url: str = ""
    target_space_id: str = ""
    target_entry_id: str = ""
    target_url: str = ""
    openapi_app_key: str = ""
    openapi_app_secret: str = ""
    openapi_staff_id: str = ""
    api_base: str = DEFAULT_API_BASE
    web_base: str = DEFAULT_WEB_BASE
    credential_help_url: str = "https://lexiangla.com/ai/claw"

    @classmethod
    def load(cls, profile: str | None, config_file: str | None) -> "Config":
        path = resolve_config_file(profile, config_file)
        cfg = cls()
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as error:
                raise AuthError(f"配置文件 JSON 解析失败：{path}: {error}") from error
            if isinstance(data, dict):
                cfg._apply_dict(data)
        # config file may be absent when fallbacks (sibling skill config /
        # ~/.lexiang/openapi.json) provide everything; validate() below decides.
        cfg._merge_openapi_fallback()
        cfg._merge_mcp_sibling_fallback(profile)
        if not (cfg.mcp_token and cfg.company_from):
            raise AuthError(
                f"配置文件不存在或缺少 mcp_token/company_from：{path}\n"
                f"请复制模板并填值：\n"
                f"  cp {CONFIG_DIR / 'default' / 'config.example.json'} {DEFAULT_CONFIG_FILE}\n"
                f"  编辑 {DEFAULT_CONFIG_FILE} 填入 mcp_token / company_from / target_space_id / "
                f"openapi_app_key / openapi_app_secret / openapi_staff_id\n"
                f"  chmod 600 {DEFAULT_CONFIG_FILE}\n"
                f"（凭证获取：{cfg.credential_help_url}；OpenAPI AppKey 在乐享管理后台【开发-接口凭证管理】）"
            )
        cfg.validate()
        if path.exists():
            try:
                if path.stat().st_mode & 0o077:
                    path.chmod(0o600)
            except OSError:
                pass
        return cfg

    def _apply_dict(self, data: dict) -> None:
        def pick(*keys: str) -> str:
            for key in keys:
                if data.get(key):
                    return str(data[key]).strip()
            return ""

        self.mcp_token = pick("mcp_token", "access_token", "token")
        self.company_from = pick("company_from", "mcp_company_from")
        self.mcp_base_url = pick("mcp_base_url", "mcp_url", "mcp_endpoint")
        self.target_space_id = pick("target_space_id", "space_id")
        self.target_entry_id = pick("target_entry_id", "parent_entry_id")
        self.target_url = pick("target_url", "default_target_url")
        self.openapi_app_key = pick("openapi_app_key", "app_key")
        self.openapi_app_secret = pick("openapi_app_secret", "app_secret")
        self.openapi_staff_id = pick("openapi_staff_id", "staff_id")
        self.api_base = pick("api_base", "openapi_api_base") or DEFAULT_API_BASE
        self.web_base = (pick("web_base", "web_base_url") or DEFAULT_WEB_BASE).rstrip("/")
        self.credential_help_url = pick("credential_help_url") or self.credential_help_url

    def _merge_openapi_fallback(self) -> None:
        if self.openapi_app_key and self.openapi_app_secret and self.openapi_staff_id:
            return
        if not HOME_OPENAPI_FILE.exists():
            return
        try:
            data = json.loads(HOME_OPENAPI_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        home_company = str(data.get("company_from") or "").strip()
        if home_company and self.company_from and home_company != self.company_from:
            return  # creds belong to another company, do not mix
        self.openapi_app_key = self.openapi_app_key or str(data.get("app_key") or "")
        self.openapi_app_secret = self.openapi_app_secret or str(data.get("app_secret") or "")
        self.openapi_staff_id = self.openapi_staff_id or str(data.get("staff_id") or "")
        if data.get("api_base"):
            self.api_base = str(data["api_base"])
        if not self.company_from and home_company:
            self.company_from = home_company

    def _merge_mcp_sibling_fallback(self, profile: str | None) -> None:
        if self.mcp_token and self.company_from and (self.target_space_id or self.target_entry_id or self.target_url):
            return
        candidates = []
        if profile:
            candidates.append(SIBLING_HTML_SKILL / "config" / profile / "config.json")
        candidates.append(SIBLING_HTML_SKILL / "config" / "default" / "config.json")
        for cand in candidates:
            if not cand.exists():
                continue
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            self.mcp_token = self.mcp_token or str(data.get("mcp_token") or "")
            self.company_from = self.company_from or str(data.get("company_from") or "")
            self.mcp_base_url = self.mcp_base_url or str(data.get("mcp_base_url") or "")
            self.target_space_id = self.target_space_id or str(data.get("target_space_id") or "")
            self.target_entry_id = self.target_entry_id or str(data.get("target_entry_id") or "")
            self.target_url = self.target_url or str(data.get("target_url") or "")
            break

    def validate(self) -> None:
        missing = [
            label
            for label, value in (
                ("mcp_token", self.mcp_token),
                ("company_from", self.company_from),
            )
            if not value
        ]
        if missing:
            raise AuthError(f"配置缺少必填字段：{', '.join(missing)}")

    def validate_openapi(self) -> None:
        missing = [
            label
            for label, value in (
                ("openapi_app_key", self.openapi_app_key),
                ("openapi_app_secret", self.openapi_app_secret),
                ("openapi_staff_id", self.openapi_staff_id),
                ("api_base", self.api_base),
            )
            if not value
        ]
        if missing:
            raise AuthError(
                "上传图片/音频素材需要乐享 OpenAPI 凭证，缺少："
                + ", ".join(missing)
                + "。可在 config/<profile>/config.json 中配置 openapi_app_key / openapi_app_secret / "
                "openapi_staff_id，或放置 ~/.lexiang/openapi.json（同公司）。"
            )


def resolve_config_file(profile: str | None, config_file: str | None) -> Path:
    if config_file:
        return Path(config_file).expanduser()
    if profile:
        if not PROFILE_RE.match(profile):
            raise AuthError(f"profile 名非法：{profile}")
        return CONFIG_DIR / profile / "config.json"
    return DEFAULT_CONFIG_FILE


# --------------------------------------------------------------------------- #
# MCP client (JSON-RPC 2.0 over HTTP) — same conventions as upload-html-to-lexiang
# --------------------------------------------------------------------------- #
class MCPClient:
    def __init__(self, cfg: Config, retries: int = 3) -> None:
        self.cfg = cfg
        self.retries = retries
        self.access_token = cfg.mcp_token
        self.session_id = ""
        self._initialize()

    @property
    def url(self) -> str:
        base = self.cfg.mcp_base_url or DEFAULT_MCP_BASE_URL
        parsed = urllib.parse.urlparse(base)
        query: dict[str, str] = {}
        for key, values in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items():
            if values:
                query[key] = values[0]
        query.setdefault("preset", "all")
        query["company_from"] = self.cfg.company_from
        return parsed._replace(query=urllib.parse.urlencode(query)).geturl()

    @staticmethod
    def _parse_transport(raw: str) -> dict:
        candidates = [raw.strip()]
        candidates.extend(line[5:].strip() for line in raw.splitlines() if line.strip().startswith("data:"))
        for candidate in candidates:
            if not candidate or candidate == "[DONE]":
                continue
            try:
                outer = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if "error" in outer:
                raise MCPError(f"MCP JSON-RPC error: {outer['error']}")
            result = outer.get("result", outer)
            if isinstance(result, dict) and result.get("isError"):
                content = result.get("content", [])
                message = content[0].get("text", "unknown error") if content else "unknown error"
                raise MCPError(message)
            return result
        raise MCPError("MCP 返回无法解析")

    def _post(self, payload: dict, *, initialize: bool = False) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.access_token}",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        last_error: Exception | None = None
        for attempt in range(self.retries):
            request = urllib.request.Request(
                self.url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=180) as response:
                    if initialize:
                        self.session_id = response.headers.get("Mcp-Session-Id", "")
                    return self._parse_transport(response.read().decode("utf-8"))
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8", errors="replace")
                if error.code == 401:
                    raise AuthError(
                        "乐享 MCP 凭证无效或已过期（401）。请访问 "
                        f"{self.cfg.credential_help_url} 续期"
                    ) from error
                if error.code < 500 or attempt == self.retries - 1:
                    raise MCPError(f"MCP HTTP {error.code}: {detail[:500]}") from error
                last_error = error
            except (urllib.error.URLError, TimeoutError) as error:
                last_error = error
                if attempt == self.retries - 1:
                    break
            time.sleep(2**attempt)
        raise MCPError(f"MCP 网络请求失败，已重试 {self.retries} 次：{last_error}")

    def _initialize(self) -> None:
        self._post(
            {
                "jsonrpc": "2.0",
                "id": uuid.uuid4().hex,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "html-media-upload", "version": VERSION},
                },
            },
            initialize=True,
        )

    def _request(self, tool: str, arguments: dict) -> dict:
        try:
            return self._post(
                {
                    "jsonrpc": "2.0",
                    "id": uuid.uuid4().hex,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                }
            )
        except MCPError as error:
            # Gateway fallback: if a business tool is refused with
            # "tool is not allowed", forward through the call_tool meta tool.
            if "tool is not allowed" not in str(error):
                raise
            return self._post(
                {
                    "jsonrpc": "2.0",
                    "id": uuid.uuid4().hex,
                    "method": "tools/call",
                    "params": {
                        "name": "call_tool",
                        "arguments": {"tool_name": tool, "arguments": arguments},
                    },
                }
            )

    def json(self, tool: str, arguments: dict) -> dict:
        result = self._request(tool, arguments)
        content = result.get("content", [])
        text = content[0].get("text", "") if content else ""
        try:
            value = json.loads(text)
        except json.JSONDecodeError as error:
            raise MCPError(f"{tool} 应返回 JSON，实际为：{text[:500]}") from error
        if isinstance(value, dict) and value.get("code", 0) != 0:
            raise MCPError(f"{tool}: {value.get('message', value)}")
        return value


# --------------------------------------------------------------------------- #
# OpenAPI client (token + asset upload)
# --------------------------------------------------------------------------- #
class OpenApiClient:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.base = cfg.api_base.rstrip("/")
        self._token = ""
        self._expires_at = 0.0

    def token(self, force: bool = False) -> str:
        if not force and self._token and time.time() < self._expires_at - 60:
            return self._token
        body = json.dumps(
            {
                "grant_type": "client_credentials",
                "app_key": self.cfg.openapi_app_key,
                "app_secret": self.cfg.openapi_app_secret,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self.base + "/cgi-bin/token",
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")[:400]
            raise AuthError(f"乐享 OpenAPI 换取 access_token 失败（HTTP {error.code}）：{detail}") from error
        except urllib.error.URLError as error:
            raise MCPError(f"乐享 OpenAPI 网络错误：{error}") from error
        token = data.get("access_token", "")
        if not token:
            raise AuthError(f"乐享 OpenAPI 未返回 access_token：{data}")
        self._token = token
        self._expires_at = time.time() + int(data.get("expires_in", 7200))
        return token

    def _headers(self) -> dict:
        return {
            "Authorization": "Bearer " + self.token(),
            "x-staff-id": self.cfg.openapi_staff_id,
        }

    def upload_asset(self, file_path: Path, kind: str, is_public: int = 1) -> dict:
        """POST /cgi-bin/v1/assets -> {asset_id, url, public_url}."""
        if kind not in ("image", "audio"):
            raise ValueError(f"unsupported asset kind: {kind}")
        data = file_path.read_bytes()
        filename = file_path.name
        boundary = "----lxasset" + uuid.uuid4().hex
        parts: list[bytes] = []

        def field(name: str, value: str) -> None:
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
            )

        field("type", kind)
        field("is_public", str(is_public))
        parts.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n"
            ).encode("utf-8")
            + data
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        for attempt in range(2):
            headers = self._headers()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            req = urllib.request.Request(
                self.base + "/cgi-bin/v1/assets", data=body, headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
                if not result.get("asset_id"):
                    raise MCPError(f"素材上传未返回 asset_id：{str(result)[:300]}")
                return result
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8", errors="replace")[:400]
                if error.code == 401 and attempt == 0:
                    self.token(force=True)
                    continue
                raise MCPError(f"素材上传失败（{filename}，HTTP {error.code}）：{detail}") from error
            except urllib.error.URLError as error:
                raise MCPError(f"素材上传网络错误（{filename}）：{error}") from error
        raise MCPError("素材上传失败")


# --------------------------------------------------------------------------- #
# Generic helpers
# --------------------------------------------------------------------------- #
def put_to_presigned_url(upload_url: str, data: bytes, mime_type: str) -> None:
    request = urllib.request.Request(
        upload_url,
        data=data,
        headers={"Content-Type": mime_type, "Content-Length": str(len(data))},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            if response.status not in (200, 201, 204):
                body = response.read().decode("utf-8", errors="replace")[:400]
                raise MCPError(f"COS PUT 失败：HTTP {response.status} {body}")
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")[:400]
        raise MCPError(f"COS PUT HTTP {error.code}: {body}") from error


def entry_page_url(cfg: Config, entry_id: str) -> str:
    return f"{cfg.web_base}/pages/{entry_id}?company_from={cfg.company_from}"


def asset_embed_url(cfg: Config, asset: dict, embed_mode: str) -> str:
    if embed_mode == "public" and asset.get("public_url"):
        return asset["public_url"]
    asset_id = asset.get("asset_id", "")
    if asset_id:
        return f"{cfg.web_base}/assets/{asset_id}"
    return asset.get("public_url", "")


def lex_attachment_url(ref: str, title: str, entry_url: str, poster_url: str = "") -> str:
    """Degraded card replacing a <video> element (no durable inline URL exists)."""
    title_esc = html_mod.escape(title, quote=True)
    if entry_url:
        href = html_mod.escape(entry_url, quote=True)
        sub = "本地视频已转存到乐享知识库，点击在乐享中打开 / 下载"
        style_link = f'href="{href}" target="_blank" rel="noopener"'
        cursor = "pointer"
    else:
        style_link = ""
        sub = f"视频未转存（{html_mod.escape(ref, quote=True)}），请在本地查看"
        cursor = "default"
    poster_html = ""
    if poster_url:
        poster_html = (
            f'<img src="{html_mod.escape(poster_url, quote=True)}" alt="" '
            f'style="width:96px;height:54px;object-fit:cover;border-radius:4px;flex:none;">'
        )
    else:
        poster_html = (
            '<span style="width:48px;height:48px;border-radius:50%;background:#0969da;color:#fff;'
            'display:flex;align-items:center;justify-content:center;font-size:20px;flex:none;">▶</span>'
        )
    return (
        f'<a class="lx-video-ref" {style_link} style="display:flex;align-items:center;gap:12px;'
        f'max-width:560px;padding:12px 14px;margin:12px 0;border:1px solid #d0d7de;border-left:4px solid #1a73ff;'
        f'border-radius:8px;background:#f6f8fa;color:#1f2328;text-decoration:none;cursor:{cursor};'
        "font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;\">"
        f"{poster_html}"
        '<span style="display:flex;flex-direction:column;gap:2px;min-width:0;">'
        f'<span style="font-size:14px;font-weight:600;color:#0969da;word-break:break-all;">{title_esc}</span>'
        f'<span style="font-size:12px;color:#59636e;">{html_mod.escape(sub)}</span>'
        "</span></a>"
    )


def missing_placeholder(ref: str, as_link: bool = False) -> str:
    esc = html_mod.escape(ref, quote=True)
    text = f"[资源缺失：{ref} — 源文件不存在，已跳过]"
    return (
        '<span style="display:inline-block;padding:3px 8px;border:1px dashed #d1242f;border-radius:4px;'
        f'color:#d1242f;font-size:12px;">{html_mod.escape(text)}</span>'
    )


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


def parse_lexiang_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    for i, part in enumerate(parts):
        if part == "pages" and i + 1 < len(parts):
            return parts[i + 1]
    return ""


def which_tool(name: str) -> str:
    return shutil.which(name) or ""


def run_cmd(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
        return proc.returncode, proc.stdout.decode("utf-8", errors="replace")[-400:]
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, str(error)


# --------------------------------------------------------------------------- #
# HTML scanning / analysis
# --------------------------------------------------------------------------- #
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
SRCSET_SPLIT_RE = re.compile(r"\s*,\s*")


@dataclass
class Resource:
    key: str  # absolute resolved path, or MISSING::<base>::<ref>
    ref_display: str
    path: Path | None
    kind: str
    size: int = 0
    sha: str = ""
    missing: bool = False
    roles: list[str] = field(default_factory=list)


@dataclass
class Use:
    """A rewrite instruction location in the original HTML."""

    role: str  # img_src | srcset | audio_src | video_block | poster | css_url | a_href | object | link_css | script_src | style_attr_url
    res_key: str
    start: int
    end: int
    attr_quote: str = '"'
    fragment: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class Analysis:
    resources: dict[str, Resource]
    uses: list[Use]
    video_blocks: list[dict]
    css_files: dict[str, dict]  # key -> {path, text, urls: [(start,end,res_key,fragment)]}
    js_files: dict[str, str]  # key -> js text


def _add_resource(analysis: Analysis, base_dir: Path, raw_url: str, role: str) -> tuple[str, str]:
    ref_path, fragment = clean_ref_path(raw_url)
    resolved = resolve_local(base_dir, ref_path) if ref_path else None
    if resolved is not None:
        key = str(resolved)
        if key not in analysis.resources:
            analysis.resources[key] = Resource(
                key=key,
                ref_display=ref_path,
                path=resolved,
                kind=classify_path(resolved),
            )
        res = analysis.resources[key]
        if role not in res.roles:
            res.roles.append(role)
        return key, fragment
    key = f"MISSING::{base_dir}::{ref_path}"
    if key not in analysis.resources:
        analysis.resources[key] = Resource(
            key=key, ref_display=ref_path, path=None, kind="missing", missing=True)
    return key, fragment


def analyze_html(html_text: str, html_dir: Path) -> Analysis:
    tags, contents = scan_html(html_text)
    analysis = Analysis(resources={}, uses=[], video_blocks=[], css_files={}, js_files={})

    # map content blocks by tag for <style>
    for content in contents:
        if content.name == "style":
            css_text = html_text[content.start:content.end]
            for m in CSS_URL_RE.finditer(css_text):
                raw_url = next(g for g in m.groups() if g is not None)
                if is_external_ref(raw_url):
                    continue
                key, fragment = _add_resource(analysis, html_dir, raw_url, "css_url")
                group_start = None
                for gi in (1, 2, 3):
                    if m.group(gi) is not None:
                        group_start = content.start + m.start(gi)
                        group_end = content.start + m.end(gi)
                        break
                analysis.uses.append(Use("css_url", key, group_start, group_end, '"', fragment))

    # find video block ranges first so inner <source> tags are skipped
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
        block_end = close_tag.end if close_tag else tag.end
        block = {
            "start": tag.start,
            "end": block_end,
            "tag": tag,
            "sources": [],  # (res_key, fragment)
            "poster": None,  # (res_key, fragment)
        }
        attrs = parse_attrs(tag)
        attr_map = {a.name: a for a in attrs}
        title_hint = ""
        for a in attrs:
            if a.name == "title" and a.value:
                title_hint = a.value
        block["title_hint"] = title_hint
        for a in attrs:
            if a.name == "src" and a.value and not is_external_ref(a.value):
                key, frag = _add_resource(analysis, html_dir, a.value, "video")
                block["sources"].append((key, frag))
            elif a.name == "poster" and a.value and not is_external_ref(a.value):
                key, frag = _add_resource(analysis, html_dir, a.value, "poster")
                block["poster"] = (key, frag)
        # nested <source> inside the block
        if close_tag:
            for other in tags[idx + 1:]:
                if other.start >= close_tag.start:
                    break
                if other.name == "source" and not other.closing:
                    for a in parse_attrs(other):
                        if a.name == "src" and a.value and not is_external_ref(a.value):
                            key, frag = _add_resource(analysis, html_dir, a.value, "video")
                            block["sources"].append((key, frag))
        analysis.video_blocks.append(block)
        video_ranges.append((block["start"], block["end"]))

    def inside_video(pos: int) -> bool:
        return any(s <= pos < e for s, e in video_ranges)

    for tag in tags:
        if tag.closing:
            continue
        if tag.name == "video":
            continue
        if inside_video(tag.start):
            continue
        attrs = parse_attrs(tag)
        attr_by_name = {a.name: a for a in attrs}
        # style attribute url(...)
        style_attr = attr_by_name.get("style")
        if style_attr and style_attr.value and "url(" in style_attr.value.lower():
            for m in CSS_URL_RE.finditer(style_attr.value):
                raw_url = next(g for g in m.groups() if g is not None)
                if is_external_ref(raw_url):
                    continue
                key, fragment = _add_resource(analysis, html_dir, raw_url, "css_url")
                for gi in (1, 2, 3):
                    if m.group(gi) is not None:
                        gs = style_attr.value_start + m.start(gi)
                        ge = style_attr.value_start + m.end(gi)
                        break
                analysis.uses.append(Use("css_url", key, gs, ge, '"', fragment))

        if tag.name == "link":
            rel = (attr_by_name.get("rel").value if attr_by_name.get("rel") else "").lower()
            href = attr_by_name.get("href")
            if href and "stylesheet" not in rel and href.value and not is_external_ref(href.value) and href.value_start >= 0:
                ref_path, _ = clean_ref_path(href.value)
                resolved = resolve_local(html_dir, ref_path)
                if resolved is not None and classify_path(resolved) in ("image", "audio"):
                    key, fragment = _add_resource(analysis, html_dir, href.value, "link_href")
                    analysis.uses.append(
                        Use("link_href", key, href.value_start, href.value_end, href.quote, fragment,
                            {"tag_start": tag.start, "tag_end": tag.end, "tag_name": "link"})
                    )
                    continue
            if href and "stylesheet" in rel and href.value and not is_external_ref(href.value):
                ref_path, _ = clean_ref_path(href.value)
                resolved = resolve_local(html_dir, ref_path)
                if resolved is not None:
                    try:
                        css_text = resolved.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        css_text = ""
                    key = str(resolved)
                    analysis.css_files[key] = {"path": resolved, "text": css_text, "uses": []}
                    entry = analysis.css_files[key]
                    for m in CSS_URL_RE.finditer(css_text):
                        raw_url = next(g for g in m.groups() if g is not None)
                        if is_external_ref(raw_url):
                            continue
                        rkey, frag = _add_resource(analysis, resolved.parent, raw_url, "css_url")
                        for gi in (1, 2, 3):
                            if m.group(gi) is not None:
                                gs, ge = m.start(gi), m.end(gi)
                                break
                        entry["uses"].append((gs, ge, rkey, frag))
                    analysis.uses.append(Use("link_css", key, tag.start, tag.end))
                else:
                    key = _add_resource(analysis, html_dir, href.value, "link_css_missing")[0]
                    analysis.uses.append(Use("link_css", key, tag.start, tag.end))
                continue

        if tag.name == "script":
            src = attr_by_name.get("src")
            if src and src.value and not is_external_ref(src.value):
                ref_path, _ = clean_ref_path(src.value)
                resolved = resolve_local(html_dir, ref_path)
                if resolved is not None:
                    try:
                        js_text = resolved.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        js_text = ""
                    key = str(resolved)
                    analysis.js_files[key] = js_text
                    # include closing tag if immediately follows
                    end = tag.end
                    for other in tags:
                        if other.start >= tag.end and other.name == "script" and other.closing:
                            if html_text[tag.end:other.start].strip() == "":
                                end = other.end
                            break
                    analysis.uses.append(Use("script_src", key, tag.start, end))
                else:
                    key = _add_resource(analysis, html_dir, src.value, "script_missing")[0]
                    analysis.uses.append(Use("script_src", key, tag.start, tag.end))
                continue

        if tag.name == "a":
            href = attr_by_name.get("href")
            if href and href.value and not is_external_ref(href.value):
                key, fragment = _add_resource(analysis, html_dir, href.value, "a_href")
                if href.value_start >= 0:
                    analysis.uses.append(Use("a_href", key, href.value_start, href.value_end, href.quote, fragment))
            continue

        # media tags
        single_attrs = {
            "img": ("src",),
            "source": ("src",),
            "audio": ("src",),
            "track": ("src",),
            "embed": ("src",),
            "input": ("src",),
            "object": ("data",),
        }.get(tag.name, ())
        for attr_name in single_attrs:
            a = attr_by_name.get(attr_name)
            if not a or not a.value or is_external_ref(a.value) or a.value_start < 0:
                continue
            key, fragment = _add_resource(analysis, html_dir, a.value, f"{tag.name}_{attr_name}")
            analysis.uses.append(Use(f"{tag.name}_{attr_name}", key, a.value_start, a.value_end, a.quote, fragment,
                                     {"tag_start": tag.start, "tag_end": tag.end, "tag_name": tag.name}))

        if tag.name in ("img", "source"):
            srcset = attr_by_name.get("srcset")
            if srcset and srcset.value and srcset.value_start >= 0:
                items = []
                for chunk in srcset.value.split(","):
                    chunk = chunk.strip()
                    if not chunk:
                        continue
                    parts = chunk.split()
                    url = parts[0]
                    desc = " ".join(parts[1:])
                    if is_external_ref(url):
                        items.append(("external", url, desc))
                    else:
                        key, _ = _add_resource(analysis, html_dir, url, "srcset")
                        items.append((key, url, desc))
                analysis.uses.append(
                    Use("srcset", "", srcset.value_start, srcset.value_end, srcset.quote, "", {"items": items})
                )

    # fill resource stats
    for res in analysis.resources.values():
        if res.path is not None:
            try:
                data = res.path.read_bytes()
                res.size = len(data)
                res.sha = hashlib.sha256(data).hexdigest()
            except OSError:
                res.missing = True
                res.path = None
                res.kind = "missing"
    return analysis


# --------------------------------------------------------------------------- #
# Media preparation (conversion)
# --------------------------------------------------------------------------- #
def prepare_image_for_asset(path: Path, tmpdir: Path) -> tuple[Path, str]:
    ext = path.suffix.lower()
    if ext in IMAGE_ASSET_EXTS:
        return path, ""
    out = tmpdir / (path.stem + ".png")
    sips = which_tool("sips")
    if sips:
        code, _ = run_cmd([sips, "-s", "format", "png", str(path), "--out", str(out)])
        if code == 0 and out.exists() and out.stat().st_size > 0:
            return out, f"converted {ext}->png via sips"
    ffmpeg = which_tool("ffmpeg")
    if ffmpeg:
        code, _ = run_cmd([ffmpeg, "-y", "-loglevel", "error", "-i", str(path), str(out)])
        if code == 0 and out.exists() and out.stat().st_size > 0:
            return out, f"converted {ext}->png via ffmpeg"
    raise MCPError(f"图片格式 {ext} 无法转为 png（乐享素材仅支持 png/jpg/jpeg/gif）")


def prepare_audio_for_asset(path: Path, tmpdir: Path) -> tuple[Path, str]:
    ext = path.suffix.lower()
    if ext in AUDIO_ASSET_EXTS:
        return path, ""
    out = tmpdir / (path.stem + ".mp3")
    ffmpeg = which_tool("ffmpeg")
    if ffmpeg:
        code, _ = run_cmd([ffmpeg, "-y", "-loglevel", "error", "-i", str(path), "-vn", "-q:a", "4", str(out)])
        if code == 0 and out.exists() and out.stat().st_size > 0:
            return out, f"converted {ext}->mp3 via ffmpeg"
    raise MCPError(f"音频格式 {ext} 无法转为 mp3（乐享素材仅支持 mp3/wav/ogg）")


# --------------------------------------------------------------------------- #
# Lexiang KB operations (MCP)
# --------------------------------------------------------------------------- #
def mcp_upload_file(
    client: MCPClient,
    parent_entry_id: str,
    data: bytes,
    name: str,
    mime_type: str,
    extension: str | None = None,
    put_mime: str | None = None,
    file_id: str | None = None,
) -> dict:
    args = {
        "parent_entry_id": parent_entry_id,
        "name": name,
        "size": str(len(data)),
        "mime_type": mime_type,
        "upload_type": "PRE_SIGNED_URL",
    }
    if extension:
        args["extension"] = extension
    if file_id:
        args["file_id"] = file_id
    result = client.json("file_apply_upload", args)
    data_obj = result.get("data", {})
    if "session" not in data_obj:
        # video/audio media routes to the VOD upload channel
        raise VodRouteError(
            f"file_apply_upload routed {name} to non-session channel: "
            f"{list(data_obj.keys())}"
        )
    session = data_obj["session"]
    session_id = session.get("session_id", "")
    objects = session.get("objects", [])
    upload_url = ""
    if isinstance(objects, list) and objects and isinstance(objects[0], dict):
        upload_url = objects[0].get("upload_url", "")
    if not upload_url:
        upload_url = session.get("upload_url", "")
    if not upload_url or not session_id:
        raise MCPError(f"file_apply_upload 未返回 upload_url/session_id：{str(result)[:300]}")
    put_to_presigned_url(upload_url, data, put_mime or mime_type)
    commit = client.json("file_commit_upload", {"session_id": session_id})
    return commit.get("data", {}).get("entry", {})


def mcp_upload_kb_file(client: MCPClient, parent_entry_id: str, local_path: Path, display_name: str | None = None) -> dict:
    """Upload an arbitrary local file as a KB file entry.

    Tries its natural MIME first. If Lexiang routes the upload to the VOD
    channel (mp4/mp3/... — currently broken in the tenant), falls back to
    uploading it as a generic package entry that keeps the original filename.
    """
    name = display_name or local_path.name
    ext = local_path.suffix.lower().lstrip(".")
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    data = local_path.read_bytes()
    try:
        return mcp_upload_file(client, parent_entry_id, data, name, mime, extension=ext or None)
    except VodRouteError:
        return mcp_upload_file(
            client, parent_entry_id, data, name, "application/zip", extension="zip", put_mime="application/zip"
        )


def list_children(client: MCPClient, parent_id: str) -> list[dict]:
    entries: list[dict] = []
    page_token = ""
    for _ in range(50):
        args = {"parent_id": parent_id, "limit": 100}
        if page_token:
            args["page_token"] = page_token
        result = client.json("entry_list_children", args)
        data = result.get("data", {})
        entries.extend(data.get("entries", []) or [])
        page_token = data.get("next_page_token", "") or ""
        if not page_token:
            break
    return entries


def find_child(client: MCPClient, parent_id: str, name: str, entry_type: str | None = None) -> str:
    try:
        for entry in list_children(client, parent_id):
            if entry.get("name") == name and (entry_type is None or entry.get("entry_type") == entry_type):
                return entry.get("id", "")
    except MCPError:
        return ""
    return ""


def ensure_folder(client: MCPClient, parent_id: str, name: str) -> str:
    existing = find_child(client, parent_id, name, "folder")
    if existing:
        return existing
    result = client.json("entry_create_entry", {"entry_type": "folder", "parent_entry_id": parent_id, "name": name})
    return result.get("data", {}).get("entry", {}).get("id", "")


def move_entry(client: MCPClient, entry_id: str, parent_id: str) -> None:
    client.json("entry_move_entry", {"entry_id": entry_id, "parent_id": parent_id})


def rename_entry(client: MCPClient, entry_id: str, name: str) -> None:
    client.json("entry_rename_entry", {"entry_id": entry_id, "name": name})


def delete_entry_quiet(client: MCPClient, entry_id: str) -> None:
    try:
        client.json("entry_delete_entry", {"entry_id": entry_id})
    except Exception:
        pass


def entry_exists(client: MCPClient, entry_id: str) -> bool:
    if not entry_id:
        return False
    try:
        result = client.json("entry_describe_entry", {"entry_id": entry_id})
        return bool(result.get("data", {}).get("entry", {}).get("id"))
    except MCPError:
        return False


def resolve_target_from_config(client: MCPClient, cfg: Config, log) -> str:
    entry = (cfg.target_entry_id or "").strip()
    if entry:
        log(f"目标目录来自配置 target_entry_id: {entry}")
        return entry
    legacy = (cfg.target_url or "").strip()
    if legacy:
        if ENTRY_ID_RE.match(legacy):
            return legacy
        parsed = parse_lexiang_url(legacy)
        if parsed:
            return parsed
    space = (cfg.target_space_id or "").strip()
    if space:
        try:
            result = client.json("space_describe_space", {"space_id": space})
            root = (result.get("data", {}).get("space", {}) or {}).get("root_entry_id", "")
            if root:
                log(f"目标为知识库根目录（target_space_id={space}）: {root}")
                return root
        except (AuthError, MCPError, KeyError, ValueError) as error:
            log(f"警告：target_space_id={space} 解析失败（{error}）")
    return ""


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #
class Manifest:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.records: dict[str, dict] = {}
        self.asset_cache: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        if "records" in data or "asset_cache" in data:
            self.records = data.get("records", {}) or {}
            self.asset_cache = data.get("asset_cache", {}) or {}
        else:  # legacy flat mapping tolerance
            self.records = data

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps({"records": self.records, "asset_cache": self.asset_cache}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def get(self, source: str) -> dict | None:
        return self.records.get(source)

    def is_unchanged(self, source: str, content_hash: str) -> bool:
        rec = self.get(source)
        return bool(rec and rec.get("content_hash") == content_hash)

    def upsert(self, source: str, record: dict) -> None:
        self.records[source] = record
        self._save()

    def cache_asset(self, cache_key: str, asset: dict) -> None:
        self.asset_cache[cache_key] = asset
        self._save()


# --------------------------------------------------------------------------- #
# Rewriting
# --------------------------------------------------------------------------- #
def escape_attr_value(value: str, quote: str) -> str:
    escaped = html_mod.escape(value, quote=True)
    if quote == "'":
        escaped = escaped.replace("&#x27;", "'")
    return escaped


def rewrite_css(css_text: str, uses: list[tuple[int, int, str, str]], mapping: dict) -> str:
    out = css_text
    for start, end, res_key, fragment in sorted(uses, key=lambda x: x[0], reverse=True):
        info = mapping.get(res_key, {})
        url = info.get("css_url") or info.get("embed_url")
        if url:
            replacement = url + fragment
        elif info.get("missing"):
            replacement = ""
        else:
            continue
        out = out[:start] + replacement + out[end:]
    return out


def apply_rewrites(html_text: str, analysis: Analysis, mapping: dict, title: str) -> str:
    edits: list[tuple[int, int, str]] = []
    missing_inline_notes: dict[str, str] = {}
    # used by video blocks: which source resource is the primary source
    for use in analysis.uses:
        info = mapping.get(use.res_key, {})
        if use.role == "srcset":
            new_items = []
            for key, url, desc in use.extra.get("items", []):
                if key == "external":
                    new_items.append(f"{url} {desc}".strip())
                else:
                    sub = mapping.get(key, {})
                    if sub.get("embed_url"):
                        new_items.append(f"{sub['embed_url']} {desc}".strip())
                    else:
                        continue
            edits.append((use.start, use.end, escape_attr_value(", ".join(new_items), use.attr_quote or '"')))
            continue
        if use.role == "link_css":
            css_info = analysis.css_files.get(use.res_key)
            if css_info is not None:
                css_rewritten = rewrite_css(css_info["text"], css_info["uses"], mapping)
                css_rewritten = css_rewritten.replace("</style", "<\\/style")
                edits.append((use.start, use.end, "<style>\n" + css_rewritten + "\n</style>"))
            else:
                edits.append((use.start, use.end, missing_placeholder(info.get("ref_display", use.res_key))))
            continue
        if use.role == "script_src":
            if use.res_key in analysis.js_files:
                js_text = analysis.js_files[use.res_key].replace("</script", "<\\/script")
                edits.append((use.start, use.end, "<script>\n" + js_text + "\n</script>"))
            else:
                edits.append((use.start, use.end, "<!-- 资源缺失：本地脚本不存在，已跳过 -->"))
            continue
        if info.get("missing"):
            tag_name = use.extra.get("tag_name", "")
            if use.role in ("a_href",):
                edits.append((use.start, use.end, escape_attr_value("#", use.attr_quote or '"')))
            elif use.role == "css_url":
                edits.append((use.start, use.end, ""))
            elif tag_name in ("img", "source", "audio", "video", "embed", "track", "input", "object"):
                edits.append((use.extra["tag_start"], use.extra["tag_end"],
                              missing_placeholder(info.get("ref_display", "unknown"))))
            else:
                edits.append((use.start, use.end, ""))
            continue
        url = ""
        if use.role in ("img_src", "srcset", "audio_src", "source_src", "video_poster", "track_src",
                        "embed_src", "input_src", "object_data", "css_url", "video_src", "link_href"):
            if use.role == "video_poster":
                url = info.get("embed_url") or info.get("css_url") or ""
            elif use.role in ("object_data", "embed_src", "track_src", "input_src"):
                url = info.get("kb_url") or info.get("embed_url") or ""
            else:
                url = info.get("embed_url") or info.get("css_url") or ""
        elif use.role == "a_href":
            url = info.get("kb_url") or info.get("embed_url") or ""
        if use.role == "css_url":
            if not url:
                continue
            edits.append((use.start, use.end, url + use.fragment))
        else:
            if not url:
                # resource uploaded but no usable url (should not happen) -> leave
                continue
            edits.append((use.start, use.end, escape_attr_value(url + (use.fragment or ""), use.attr_quote or '"')))

    # video blocks -> link cards
    for block in analysis.video_blocks:
        poster_url = ""
        if block.get("poster"):
            pinfo = mapping.get(block["poster"][0], {})
            poster_url = pinfo.get("embed_url") or ""
        title_hint = block.get("title_hint") or ""
        primary = block["sources"][0][0] if block["sources"] else ""
        info = mapping.get(primary, {}) if primary else {}
        label = title_hint or (Path(info["path"]).name if info.get("path") else "") or "本地视频"
        entry_url = info.get("kb_url") or ""
        card = lex_attachment_url(str(info.get("ref_display") or label), html_mod.unescape(str(label)), entry_url, poster_url)
        edits.append((block["start"], block["end"], card))

    # apply edits from the end so offsets remain valid
    edits.sort(key=lambda e: (e[0], e[1]), reverse=True)
    out = html_text
    last_start = None
    for start, end, replacement in edits:
        if last_start is not None and end > last_start:
            continue  # overlapping edit, skip the inner one
        out = out[:start] + replacement + out[end:]
        last_start = start
    # add a marker comment at the top for traceability
    marker = f"<!-- rewritten by upload-html-assets-to-lexiang: local media replaced with Lexiang links -->\n"
    if marker not in out:
        out = marker + out
    return out


# --------------------------------------------------------------------------- #
# Core processing
# --------------------------------------------------------------------------- #
def dry_run_record(html_path: Path, html_text: str, title: str, analysis: Analysis, args) -> dict:
    resources = []
    for res in analysis.resources.values():
        resources.append(
            {
                "ref": res.ref_display,
                "resolved": str(res.path) if res.path else "",
                "kind": res.kind,
                "size": res.size,
                "roles": res.roles,
                "missing": res.missing,
            }
        )
    total_size = len(html_text.encode("utf-8")) + sum(r["size"] for r in resources if not r["missing"])
    return {
        "source": str(html_path),
        "title": title,
        "status": "dry_run",
        "mode": "assets" if resources else "raw",
        "html_size": len(html_text.encode("utf-8")),
        "assets_total_size": sum(r["size"] for r in resources if not r["missing"]),
        "bundle_equivalent_size": total_size,
        "would_exceed_bundle_20mb": total_size > MAX_BUNDLE_ZIP_BYTES,
        "resources": resources,
        "message": "dry-run 完成，未上传（分类、体积与改写计划见 resources）",
    }


def process_one_html(client: MCPClient | None, api: OpenApiClient | None, cfg: Config | None, html_path: Path,
                     parent_entry_id: str, args, manifest: Manifest | None, log) -> dict:
    source_key = str(html_path.resolve())
    raw_bytes = html_path.read_bytes()
    html_text = raw_bytes.decode("utf-8", errors="replace")
    title = args.name or extract_title(html_text, html_path)
    analysis = analyze_html(html_text, html_path.parent)

    if not analysis.resources:
        # nothing local referenced: plain raw html upload
        if args.dry_run:
            return dry_run_record(html_path, html_text, title, analysis, args)
        content_hash = hashlib.sha256(b"raw|" + raw_bytes).hexdigest()
        if manifest and not args.force and manifest.is_unchanged(source_key, content_hash):
            prev = manifest.get(source_key) or {}
            return {
                "source": str(html_path), "title": title, "status": "skipped",
                "entry_id": prev.get("entry_id", ""), "entry_name": prev.get("entry_name", ""),
                "message": "内容未变更，跳过上传（幂等）",
            }
        if args.entry_id:
            detail = client.json("entry_describe_entry", {"entry_id": args.entry_id})
            meta = detail.get("data", {}).get("entry", {})
            if meta.get("entry_type") != "file":
                raise MCPError(f"entry {args.entry_id} 的 entry_type={meta.get('entry_type')!r}，只有 file 类型支持原地更新")
            file_id = meta.get("target_id", "")
            entry = mcp_upload_file(
                client, args.entry_id, raw_bytes, f"{title}.html", "text/html",
                extension="html", put_mime="text/html", file_id=file_id,
            )
        else:
            entry = mcp_upload_file(
                client, parent_entry_id, raw_bytes, f"{title}.html", "text/html",
                extension="html", put_mime="text/html",
            )
        entry_id = entry.get("id", "") or args.entry_id or ""
        rec = {
            "source": str(html_path), "title": title, "status": "succeed", "mode": "raw",
            "entry_id": entry_id, "entry_name": entry.get("name", ""),
            "page_url": entry_page_url(cfg, entry_id) if entry_id else "",
            "content_hash": content_hash, "resources": [],
            "message": "无本地引用，直接上传单 HTML 成功",
        }
        if manifest and entry_id:
            manifest.upsert(source_key, {**rec, "uploaded_at": int(time.time())})
        return rec

    # hash over original html + resource bytes
    hasher = hashlib.sha256()
    hasher.update(b"assets|")
    hasher.update(raw_bytes)
    for key in sorted(analysis.resources.keys()):
        res = analysis.resources[key]
        hasher.update(key.encode("utf-8"))
        if res.path is not None:
            try:
                hasher.update(res.path.read_bytes())
            except OSError:
                pass
    content_hash = hasher.hexdigest()

    if args.dry_run:
        rec = dry_run_record(html_path, html_text, title, analysis, args)
        rec["content_hash"] = content_hash[:12]
        return rec

    if manifest and not args.force and manifest.is_unchanged(source_key, content_hash) and not args.entry_id:
        prev = manifest.get(source_key) or {}
        return {
            "source": str(html_path), "title": title, "status": "skipped",
            "entry_id": prev.get("entry_id", ""), "entry_name": prev.get("entry_name", ""),
            "page_url": prev.get("page_url", ""),
            "message": "内容未变更，跳过上传（幂等）",
        }

    prev_record = manifest.get(source_key) if manifest else None
    prev_res_by_sha = {}
    if prev_record:
        for item in prev_record.get("resources", []) or []:
            if item.get("sha"):
                prev_res_by_sha[item["sha"]] = item

    needs_openapi = any(not r.missing and r.kind in ("image", "audio") for r in analysis.resources.values())
    if needs_openapi:
        cfg.validate_openapi()
    tmpdir = Path(tempfile.mkdtemp(prefix="lxmedia_"))
    created_sibling = ""
    try:
        # ---- 1. assets (images / audio) ----
        for res in analysis.resources.values():
            if res.missing:
                continue
            if res.kind == "image":
                cache_key = f"{res.sha}|image"
                cached = manifest.asset_cache.get(cache_key) if manifest else None
                if cached:
                    res_asset = cached
                    res._asset = res_asset  # type: ignore[attr-defined]
                    continue
                asset_path, note = prepare_image_for_asset(res.path, tmpdir)
                asset = api.upload_asset(asset_path, "image", is_public=1)
                asset["note"] = note
                asset["sha"] = res.sha
                if manifest:
                    manifest.cache_asset(cache_key, asset)
                res._asset = asset  # type: ignore[attr-defined]
            elif res.kind == "audio":
                cache_key = f"{res.sha}|audio"
                cached = manifest.asset_cache.get(cache_key) if manifest else None
                if cached:
                    res_asset = cached
                    res._asset = res_asset  # type: ignore[attr-defined]
                    continue
                asset_path, note = prepare_audio_for_asset(res.path, tmpdir)
                asset = api.upload_asset(asset_path, "audio", is_public=1)
                asset["note"] = note
                asset["sha"] = res.sha
                if manifest:
                    manifest.cache_asset(cache_key, asset)
                res._asset = asset  # type: ignore[attr-defined]

        # ---- 2. folder structure for reference docs ----
        def needs_archive(res: Resource) -> bool:
            if res.missing:
                return False
            if args.no_archive and res.kind in ("image", "audio"):
                # still need archive if an <a href> or object points to it
                return any(r in ("a_href", "object_data") for r in res.roles)
            return True

        archive_resources = [r for r in analysis.resources.values() if needs_archive(r)]
        container_parent = ""
        subdir_entry_id = ""
        folder_created_sibling = False
        if archive_resources:
            if args.entry_id:
                # updating an existing html entry: folder lives under it
                container_parent = args.entry_id
                subdir_entry_id = ensure_folder(client, container_parent, args.subdir_name)
            else:
                # brand new upload: create a sibling folder first, move it under
                # the HTML entry once the HTML entry exists
                sib_name = f"〈{title}〉·{args.subdir_name}"
                sibling_id = client.json(
                    "entry_create_entry",
                    {"entry_type": "folder", "parent_entry_id": parent_entry_id, "name": sib_name},
                ).get("data", {}).get("entry", {}).get("id", "")
                created_sibling = sibling_id
                container_parent = sibling_id
                folder_created_sibling = True
                subdir_entry_id = sibling_id

            # category folders + archive uploads
            cat_folders: dict[str, str] = {}
            for res in archive_resources:
                cat = res.kind if res.kind in CATEGORY_DIRS else "other"
                if cat not in cat_folders:
                    cat_folders[cat] = ensure_folder(client, container_parent, CATEGORY_DIRS[cat])
                # reuse previous archive entry when content + folder match
                reuse_id = ""
                prev = prev_res_by_sha.get(res.sha) if res.kind != "missing" else None
                if prev and prev.get("kb_entry_id") and prev.get("kb_category") == cat:
                    if entry_exists(client, prev["kb_entry_id"]):
                        reuse_id = prev["kb_entry_id"]
                if reuse_id:
                    res._kb_entry = {"id": reuse_id, "name": res.path.name}  # type: ignore[attr-defined]
                    continue
                entry = mcp_upload_kb_file(client, cat_folders[cat], res.path)
                entry_id = entry.get("id", "")
                if not entry_id:
                    raise MCPError(f"归档资源上传未返回 entry_id：{res.path}")
                res._kb_entry = {"id": entry_id, "name": entry.get("name", res.path.name)}  # type: ignore[attr-defined]

        # ---- 3. build mapping ----
        mapping: dict[str, dict] = {}
        degraded_resources: list[str] = []
        missing_resources: list[str] = []
        resource_rows: list[dict] = []
        for key, res in analysis.resources.items():
            row: dict = {
                "ref": res.ref_display,
                "resolved": str(res.path) if res.path else "",
                "kind": res.kind,
                "size": res.size,
                "sha": res.sha,
                "roles": res.roles,
                "missing": res.missing,
            }
            info: dict = {"missing": res.missing, "path": str(res.path) if res.path else "", "ref_display": res.ref_display}
            if res.missing:
                missing_resources.append(res.ref_display)
                row["action"] = "missing"
                mapping[key] = info
                resource_rows.append(row)
                continue
            asset = getattr(res, "_asset", None)
            if res.kind == "image":
                embed_url = asset_embed_url(cfg, asset, args.embed_mode)
                info["embed_url"] = embed_url
                info["css_url"] = embed_url
                info["asset_url"] = asset.get("url", "")
                info["asset_id"] = asset.get("asset_id", "")
                row.update({
                    "action": "asset",
                    "asset_id": asset.get("asset_id", ""),
                    "asset_url": asset.get("url", ""),
                    "public_url": asset.get("public_url", ""),
                    "embed_url": embed_url,
                    "note": asset.get("note", ""),
                })
            elif res.kind == "audio":
                embed_url = asset_embed_url(cfg, asset, args.embed_mode)
                info["embed_url"] = embed_url
                info["asset_url"] = asset.get("url", "")
                info["asset_id"] = asset.get("asset_id", "")
                row.update({
                    "action": "asset",
                    "asset_id": asset.get("asset_id", ""),
                    "asset_url": asset.get("url", ""),
                    "public_url": asset.get("public_url", ""),
                    "embed_url": embed_url,
                    "note": asset.get("note", ""),
                })
            kb_entry = getattr(res, "_kb_entry", None)
            if kb_entry:
                kb_url = entry_page_url(cfg, kb_entry["id"])
                info["kb_url"] = kb_url
                info["kb_entry_id"] = kb_entry["id"]
                row["kb_entry_id"] = kb_entry["id"]
                row["kb_url"] = kb_url
                row["kb_category"] = res.kind if res.kind in CATEGORY_DIRS else "other"
                if res.kind == "video":
                    row["action"] = "archive+link-card"
                    row["note"] = (row.get("note", "") + " 视频无长期内嵌直链，已转存并改写为乐享链接卡片").strip()
                    degraded_resources.append(res.ref_display)
                elif row.get("action") != "asset":
                    row["action"] = "archive+link"
            elif res.kind == "video":
                row.setdefault("action", "degraded")
                degraded_resources.append(res.ref_display)
            mapping[key] = info
            resource_rows.append(row)

        # ---- 4. rewrite HTML ----
        rewritten = apply_rewrites(html_text, analysis, mapping, title)
        out_path = Path(args.output_html).expanduser() if args.output_html else html_path.with_name(html_path.stem + ".lexiang.html")
        if args.in_place:
            out_path = html_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rewritten, encoding="utf-8")
        rewritten_bytes = rewritten.encode("utf-8")

        # ---- 5. upload the single HTML ----
        if args.entry_id:
            detail = client.json("entry_describe_entry", {"entry_id": args.entry_id})
            meta = detail.get("data", {}).get("entry", {})
            if meta.get("entry_type") != "file":
                raise MCPError(f"entry {args.entry_id} 的 entry_type={meta.get('entry_type')!r}，只有 file 类型支持原地更新")
            file_id = meta.get("target_id", "")
            entry = mcp_upload_file(
                client, args.entry_id, rewritten_bytes, f"{title}.html", "text/html",
                extension="html", put_mime="text/html", file_id=file_id,
            )
            html_entry_id = entry.get("id", "") or args.entry_id
        else:
            entry = mcp_upload_file(
                client, parent_entry_id, rewritten_bytes, f"{title}.html", "text/html",
                extension="html", put_mime="text/html",
            )
            html_entry_id = entry.get("id", "")
        if not html_entry_id:
            raise MCPError("HTML 上传成功但未返回 entry_id")

        # ---- 6. move sibling folder under the HTML entry ----
        if folder_created_sibling and subdir_entry_id:
            move_entry(client, subdir_entry_id, html_entry_id)
            if args.subdir_name != f"〈{title}〉·{args.subdir_name}":
                rename_entry(client, subdir_entry_id, args.subdir_name)
            created_sibling = ""  # ownership transferred

        status = "degraded" if degraded_resources else "succeed"
        message = "上传成功（含降级项）" if degraded_resources else "上传成功"
        record = {
            "source": str(html_path),
            "title": title,
            "status": status,
            "mode": "assets",
            "embed_mode": args.embed_mode,
            "entry_id": html_entry_id,
            "entry_name": entry.get("name", ""),
            "page_url": entry_page_url(cfg, html_entry_id),
            "content_hash": content_hash,
            "rewritten_html": str(out_path),
            "html_size": len(rewritten_bytes),
            "subdir": {
                "entry_id": subdir_entry_id,
                "name": args.subdir_name,
                "under_html_entry": bool(subdir_entry_id) and (args.entry_id or not folder_created_sibling),
            },
            "resources": resource_rows,
            "degraded_resources": degraded_resources,
            "missing_resources": missing_resources,
            "message": message + ("（含降级资源）" if degraded_resources else ""),
        }
        if manifest:
            manifest.upsert(source_key, {**record, "uploaded_at": int(time.time())})
        return record
    except Exception:
        # clean up the temporary sibling folder if HTML upload never happened
        if created_sibling and client is not None:
            delete_entry_quiet(client, created_sibling)
        raise
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="html_media_upload.py",
        description="上传含本地图片/音频/视频引用的 HTML 到乐享：媒体先传乐享（素材/子目录），改写 src 后单文件上传 HTML。",
    )
    parser.add_argument("source", help="源 HTML 文件路径，或包含 .html 的目录")
    parser.add_argument("--target-url", help="乐享目标目录 URL")
    parser.add_argument("--parent-entry-id", help="目标乐享父节点 entry_id")
    parser.add_argument("--entry-id", help="原地更新已有 file 条目（/pages/<id> 中的 id）；不加则新建")
    parser.add_argument("--name", help="导入后的条目标题（默认取 HTML <title>）")
    parser.add_argument("--profile", help="凭证 profile（config/<name>/config.json）")
    parser.add_argument("--config-file", dest="config_file", help="配置文件路径")
    parser.add_argument("--mcp-base-url", help="临时覆盖 MCP 接口地址")
    parser.add_argument("--embed-mode", choices=["assets", "public"], default="assets",
                        help="HTML 内嵌媒体 URL 形态：assets=lexiangla.com/assets/<id>（默认，需乐享登录态）；public=公网 CDN 地址")
    parser.add_argument("--subdir-name", default=DEFAULT_SUBDIR_NAME,
                        help=f"挂在 HTML 条目下的参考资源子目录名（默认 {DEFAULT_SUBDIR_NAME}）")
    parser.add_argument("--no-archive", action="store_true",
                        help="不把图片/音频副本归档进 HTML 子目录（视频与附件类仍会归档）")
    parser.add_argument("--output-html", help="改写后 HTML 的输出路径（默认源文件同目录 <stem>.lexiang.html）")
    parser.add_argument("--in-place", action="store_true", help="直接覆盖源 HTML 文件（默认输出副本）")
    parser.add_argument("--dry-run", action="store_true", help="只分析分类与改写计划，不上传")
    parser.add_argument("--force", action="store_true", help="忽略 manifest 幂等检查，强制重传")
    parser.add_argument("--no-incremental", action="store_true", help="禁用 manifest 读写")
    parser.add_argument("--manifest-path", help=f"manifest 路径（默认 {MANIFEST_PATH}）")
    parser.add_argument("--json", action="store_true", help="stdout 只输出 JSON")
    parser.add_argument("--version", action="version", version=f"html_media_upload {VERSION}")
    return parser


def summarize(results: list[dict]) -> dict:
    def count(status: str) -> int:
        return sum(1 for r in results if r.get("status") == status)

    degraded_res: list[str] = []
    for r in results:
        degraded_res.extend(r.get("degraded_resources", []) or [])
    return {
        "total": len(results),
        "succeed": count("succeed") + count("ok"),
        "skipped": count("skipped"),
        "degraded": count("degraded"),
        "failed": count("error"),
        "degraded_resources": degraded_res,
    }


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    log = (lambda msg: None) if args.json else (lambda msg: print(msg, file=sys.stderr))

    source = Path(args.source).expanduser()
    if source.is_file():
        if source.suffix.lower() not in (".html", ".htm"):
            print(f"错误：{source} 不是 .html / .htm 文件", file=sys.stderr)
            return 2
        html_files = [source]
    elif source.is_dir():
        html_files = sorted(
            p for p in list(source.glob("*.html")) + list(source.glob("*.htm"))
            if not p.name.endswith(".lexiang.html")
        )
        if not html_files:
            print(f"错误：目录 {source} 下没有 .html / .htm 文件", file=sys.stderr)
            return 2
    else:
        print(f"错误：{source} 不存在", file=sys.stderr)
        return 2

    if args.entry_id and len(html_files) != 1:
        print("错误：--entry-id 只能与单个 HTML 文件配合使用", file=sys.stderr)
        return 2

    log(f"发现 {len(html_files)} 个 HTML 文件")

    if args.dry_run:
        results = []
        for hf in html_files:
            try:
                results.append(process_one_html(None, None, None, hf, "", args, None, log))
            except (AuthError, MCPError) as error:
                results.append({"source": str(hf), "status": "error", "message": str(error)})
        print(json.dumps({"results": results, "summary": summarize(results)}, ensure_ascii=False, indent=2))
        return 0

    try:
        cfg = Config.load(args.profile, args.config_file)
    except AuthError as error:
        print(f"配置错误：{error}", file=sys.stderr)
        return 3
    if args.mcp_base_url:
        cfg.mcp_base_url = args.mcp_base_url

    try:
        client = MCPClient(cfg)
    except (AuthError, MCPError) as error:
        print(f"MCP 初始化失败：{error}", file=sys.stderr)
        return 3

    parent_entry_id = args.parent_entry_id or ""
    if args.target_url:
        parent_entry_id = parent_entry_id or parse_lexiang_url(args.target_url)
    if not parent_entry_id and not args.entry_id:
        parent_entry_id = resolve_target_from_config(client, cfg, log)
    if not parent_entry_id and not args.entry_id:
        print("错误：需要 --parent-entry-id / --target-url（新建）、--entry-id（原地更新），"
              "或在配置文件配置 target_space_id / target_entry_id", file=sys.stderr)
        return 2

    manifest = None
    if not args.no_incremental:
        mpath = Path(args.manifest_path).expanduser() if args.manifest_path else MANIFEST_PATH
        manifest = Manifest(mpath)
        log(f"manifest: {mpath}")

    api = OpenApiClient(cfg)

    results: list[dict] = []
    exit_code = 0
    for hf in html_files:
        log(f"处理：{hf.name}")
        try:
            rec = process_one_html(client, api, cfg, hf, parent_entry_id, args, manifest, log)
            results.append(rec)
            eid = rec.get("entry_id", "")
            if eid:
                log(f"  -> {rec['status']}: entry_id={eid[:16]} url={rec.get('page_url', '')}")
            else:
                log(f"  -> {rec.get('status')}: {rec.get('message', '')}")
        except (AuthError, MCPError) as error:
            results.append({"source": str(hf), "status": "error", "message": str(error)})
            log(f"  -> 失败：{error}")
            exit_code = 1
        except Exception as error:  # unexpected but keep batch alive
            results.append({"source": str(hf), "status": "error", "message": f"{type(error).__name__}: {error}"})
            log(f"  -> 异常：{error}")
            exit_code = 1

    print(json.dumps({"results": results, "summary": summarize(results)}, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
