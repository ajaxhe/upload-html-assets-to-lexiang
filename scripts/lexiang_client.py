"""Lexiang access layer for upload-html-assets-to-lexiang.

- Config: profile config + fallbacks (~/.lexiang/openapi.json, sibling upload-html-to-lexiang config)
- MCPClient: JSON-RPC over HTTP (preset=all, call_tool gateway fallback)
- OpenApiClient: access_token + POST /cgi-bin/v1/assets (image / audio assets)
- upload_bytes / upload_local_file: KB file upload that handles BOTH channels
  returned by file_apply_upload:
    * data.session               -> normal COS pre-signed PUT (docs / images / html ...)
    * data.client_upload_session -> VOD channel (video / audio). PUT needs the
      temporary-credential header x-cos-security-token, otherwise COS answers
      403 InvalidAccessKeyId. The result is a real video/audio entry that plays
      in Lexiang (do NOT disguise media as application/zip: that creates a
      "pkg" entry with status failed / extension_not_support).
- small KB helpers (list / ensure folder / move / rename / delete / describe)
"""
from __future__ import annotations

import json
import mimetypes
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

VERSION = "0.4.0"
DEFAULT_MCP_BASE_URL = "https://mcp.lexiang-app.com/mcp"
DEFAULT_API_BASE = "https://lxapi.lexiangla.com"
DEFAULT_WEB_BASE = "https://lexiangla.com"

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
CONFIG_DIR = SKILL_DIR / "config"
DEFAULT_CONFIG_FILE = CONFIG_DIR / "default" / "config.json"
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
                    "clientInfo": {"name": "upload-html-assets-to-lexiang", "version": VERSION},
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
# KB file upload (both COS session and VOD client_upload_session channels)
# --------------------------------------------------------------------------- #
def _http_put(url: str, data: bytes, headers: dict, timeout: int = 900) -> None:
    final = {k: v for k, v in headers.items() if v}
    final["Content-Length"] = str(len(data))
    request = urllib.request.Request(url, data=data, headers=final, method="PUT")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status not in (200, 201, 204):
                body = response.read().decode("utf-8", errors="replace")[:300]
                raise MCPError(f"COS PUT HTTP {response.status}: {body}")
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")[:300]
        raise MCPError(f"COS PUT HTTP {error.code}: {body}") from error
    except urllib.error.URLError as error:
        raise MCPError(f"COS PUT 网络错误：{error}") from error


def _put_vod(session: dict, data: bytes) -> None:
    """PUT into the VOD bucket of a client_upload_session.

    Verified 2026-12-14: the query-signed upload_url works only together with
    the x-cos-security-token header (temporary credentials). Fallback: the
    canonical bucket host signed with object.auth.Authorization + token.
    """
    obj = session.get("object") or {}
    auth = obj.get("auth") or {}
    token = auth.get("XCosSecurityToken", "")
    content_type = (obj.get("headers") or {}).get("Content-Type") or "application/octet-stream"
    errors: list[str] = []
    if obj.get("upload_url"):
        try:
            _http_put(obj["upload_url"], data, {"Content-Type": content_type, "x-cos-security-token": token})
            return
        except MCPError as error:
            errors.append(f"upload_url: {error}")
    options = session.get("options") or {}
    bucket = options.get("bucket") or options.get("Bucket")
    region = options.get("region") or options.get("Region")
    key = str(obj.get("key", "")).lstrip("/")
    if bucket and region and key and auth.get("Authorization"):
        url = f"https://{bucket}.cos.{region}.myqcloud.com/{urllib.parse.quote(key)}"
        try:
            _http_put(url, data, {
                "Content-Type": content_type,
                "Authorization": auth["Authorization"],
                "x-cos-security-token": token,
            })
            return
        except MCPError as error:
            errors.append(f"bucket host: {error}")
    raise MCPError("VOD 通道上传失败：" + (" | ".join(errors) or "会话缺少 upload_url / bucket 信息"))


def upload_bytes(
    client: "MCPClient",
    parent_entry_id: str,
    data: bytes,
    name: str,
    mime_type: str,
    extension: str | None = None,
    file_id: str | None = None,
) -> dict:
    """file_apply_upload -> PUT -> file_commit_upload. Returns the entry dict.

    Update in place: file_id=<entry.target_id> and parent_entry_id=<the entry's own id>.
    """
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
    payload = result.get("data", {}) or {}
    if "session" in payload:
        session = payload["session"] or {}
        session_id = session.get("session_id", "")
        upload_url = ""
        objects = session.get("objects") or []
        if objects and isinstance(objects[0], dict):
            upload_url = objects[0].get("upload_url", "")
        upload_url = upload_url or session.get("upload_url", "")
        if not upload_url or not session_id:
            raise MCPError(f"file_apply_upload 未返回 upload_url/session_id：{str(result)[:300]}")
        _http_put(upload_url, data, {"Content-Type": mime_type})
    elif "client_upload_session" in payload:
        session = payload["client_upload_session"] or {}
        session_id = session.get("session_id") or (session.get("object") or {}).get("state", "")
        if not session_id:
            raise MCPError(f"VOD 上传会话缺少 session_id：{list(session.keys())}")
        _put_vod(session, data)
    else:
        raise MCPError(f"file_apply_upload 返回未知上传通道：{list(payload.keys())}")
    commit = client.json("file_commit_upload", {"session_id": session_id})
    entry = (commit.get("data", {}) or {}).get("entry", {}) or {}
    if not entry.get("id") and not file_id:
        raise MCPError(f"file_commit_upload 未返回 entry：{str(commit)[:300]}")
    return entry


def upload_local_file(client: "MCPClient", parent_entry_id: str, path: Path, name: str | None = None) -> dict:
    """Upload a local file as a KB entry with its natural MIME type.

    mp4/mov/... -> video entry, mp3/wav/... -> audio entry (VOD channel, playable);
    pdf/png/... -> kb_file entry (COS channel, previewable).
    """
    name = name or path.name
    ext = path.suffix.lower().lstrip(".")
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return upload_bytes(client, parent_entry_id, path.read_bytes(), name, mime, extension=ext or None)


# --------------------------------------------------------------------------- #
# KB helpers
# --------------------------------------------------------------------------- #
def entry_page_url(cfg: Config, entry_id: str) -> str:
    return f"{cfg.web_base}/pages/{entry_id}?company_from={cfg.company_from}"


# Player-only embed page of a KB entry (no top bar / AI panel / footer / space sidebar)
EMBED_UI_PARAMS = "ui_page_topbar=0&ui_ai_panel=0&ui_page_footer=0&ui_space_sidebar=0"


def entry_embed_url(cfg: Config, entry_id: str) -> str:
    return f"{cfg.web_base}/pages/{entry_id}/iframe?{EMBED_UI_PARAMS}&company_from={cfg.company_from}"


def parse_lexiang_url(url: str) -> str:
    parts = [p for p in urllib.parse.urlparse(url).path.split("/") if p]
    for i, part in enumerate(parts):
        if part == "pages" and i + 1 < len(parts):
            return parts[i + 1]
    return ""


def describe_entry(client: MCPClient, entry_id: str) -> dict | None:
    if not entry_id:
        return None
    try:
        entry = client.json("entry_describe_entry", {"entry_id": entry_id}).get("data", {}).get("entry", {})
    except MCPError:
        return None
    return entry if entry.get("id") else None


def list_children(client: MCPClient, parent_id: str) -> list[dict]:
    entries: list[dict] = []
    page_token = ""
    for _ in range(50):
        args: dict = {"parent_id": parent_id, "limit": 100}
        if page_token:
            args["page_token"] = page_token
        data = client.json("entry_list_children", args).get("data", {})
        entries.extend(data.get("entries", []) or [])
        page_token = data.get("next_page_token", "") or ""
        if not page_token:
            break
    return entries


def create_folder(client: MCPClient, parent_id: str, name: str) -> str:
    result = client.json("entry_create_entry", {"entry_type": "folder", "parent_entry_id": parent_id, "name": name})
    folder_id = result.get("data", {}).get("entry", {}).get("id", "")
    if not folder_id:
        raise MCPError(f"创建目录失败：{name}")
    return folder_id


def ensure_folder(client: MCPClient, parent_id: str, name: str) -> str:
    for entry in list_children(client, parent_id):
        if entry.get("name") == name and entry.get("entry_type") == "folder":
            return entry.get("id", "")
    return create_folder(client, parent_id, name)


def move_entry(client: MCPClient, entry_id: str, parent_id: str) -> None:
    # NB: parameter is parent_id (not target_parent_id)
    client.json("entry_move_entry", {"entry_id": entry_id, "parent_id": parent_id})


def rename_entry(client: MCPClient, entry_id: str, name: str) -> None:
    client.json("entry_rename_entry", {"entry_id": entry_id, "name": name})


def delete_entry(client: MCPClient, entry_id: str) -> None:
    client.json("entry_delete_entry", {"entry_id": entry_id})


def delete_entry_quiet(client: MCPClient, entry_id: str) -> None:
    try:
        delete_entry(client, entry_id)
    except Exception:  # noqa: BLE001 - best-effort cleanup
        pass


def resolve_target_from_config(client: MCPClient, cfg: Config, log) -> str:
    if cfg.target_entry_id:
        log(f"目标目录来自配置 target_entry_id: {cfg.target_entry_id}")
        return cfg.target_entry_id
    legacy = (cfg.target_url or "").strip()
    if legacy:
        if ENTRY_ID_RE.match(legacy):
            return legacy
        parsed = parse_lexiang_url(legacy)
        if parsed:
            return parsed
    if cfg.target_space_id:
        try:
            space = client.json("space_describe_space", {"space_id": cfg.target_space_id}).get("data", {}).get("space", {})
            root = (space or {}).get("root_entry_id", "")
            if root:
                log(f"目标为知识库根目录（target_space_id={cfg.target_space_id}）: {root}")
                return root
        except (AuthError, MCPError) as error:
            log(f"警告：target_space_id={cfg.target_space_id} 解析失败（{error}）")
    return ""
