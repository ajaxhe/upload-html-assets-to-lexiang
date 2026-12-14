---
name: upload-html-assets-to-lexiang
description: >-
  Upload an HTML file that references local images / audio / video / attachments
  to a Tencent Lexiang knowledge base WITHOUT the 20MB ZIP-bundle path. Each
  local reference is uploaded to Lexiang first (images & audio -> Lexiang
  assets API -> durable https://lexiangla.com/assets/<id> URLs that render
  inline in Lexiang's HTML preview; attachments -> KB file entries; CSS/JS ->
  inlined), the HTML's src/href fields are rewritten to those Lexiang links,
  then the rewritten HTML is uploaded as a single raw .html file. Referenced
  files are archived under a dedicated child folder of the HTML entry
  (引用资源（请勿删除）/ 图片|音频|视频|其他文件) so the KB stays tidy. If an
  HTML + local media exceeds the 20MB zip-bundle limit, or when you want local
  media to live in the knowledge base as Lexiang links, use this skill.
  将 HTML 引用的本地图片/音频/视频/附件先上传乐享、改写 src 为乐享链接、再单文件上传 HTML，
  参考文件归档到该 HTML 条目下的分类子目录；含本地媒体且超过 20MB ZIP 限制时使用。
---

# upload-html-assets-to-lexiang

专治「HTML 引用本地媒体 + ZIP bundle 超过乐享 20MB 上限」：**不打包**，改为
「媒体先上乐享 → 改写 HTML 引用为乐享链接 → 单个 HTML 原样上传（可预览）」，
并把参考文件按类别归档到该 HTML 条目下的专用子目录。

与 `upload-html-to-lexiang` 的分工：

| 场景 | 用哪个 |
|------|--------|
| 无本地资源 HTML（纯自包含） | `upload-html-to-lexiang` raw 直传 |
| 有本地资源且 HTML+资源 ≤ 20MB，想省事一次打包 | `upload-html-to-lexiang`（ZIP bundle） |
| **有本地资源且总体积 > 20MB（典型是大视频/大图），或希望媒体作为乐享条目沉淀** | **本 skill** |

## 核心原理（2026-12-14 实测结论）

| 本地引用类型 | 处理方式 | 改写成什么 | 乐享预览里效果 |
|---|---|---|---|
| 图片 png/jpg/jpeg/gif | OpenAPI `POST /cgi-bin/v1/assets`（type=image） | `https://lexiangla.com/assets/<asset_id>`（默认）或 `public_url` | ✅ 内嵌渲染（已截图验证） |
| 图片 webp/bmp/svg/tiff/ico/avif/heic | 先 `sips`（macOS）/`ffmpeg` 转 png，再同上 | 同上 | ✅ 内嵌渲染 |
| 音频 mp3/wav/ogg | OpenAPI 素材上传（type=audio） | `https://lexiangla.com/assets/<asset_id>` | ✅ `<audio>` 播放器可加载 |
| 音频 m4a/aac/flac… | `ffmpeg` 转 mp3 再同上 | 同上 | ✅ |
| 视频 mp4/webm/mov… | 归档为乐享文件条目（VOD 直链需签名，无长期内嵌 URL） | `<video>` 整块替换为「▶ 视频卡片」链接到乐享条目页 | ⚠️ 降级：点击卡片在新标签打开乐享条目（可下载），不能页内播放 |
| 附件类（pdf/zip/txt/csv…，含 `<a href>`） | 归档为乐享文件条目 | `https://lexiangla.com/pages/<entry_id>?company_from=…` | ✅ 点击跳转乐享条目 |
| 本地 CSS（`<link rel=stylesheet>`） | 内联成 `<style>`，其中 `url()` 引用图片照常转素材 | 内联 | ✅ |
| 本地 JS（`<script src>`） | 内联成行内 `<script>` | 内联 | ✅ |
| `srcset` / `poster` / inline `style="url()"` / `<style>` 内 `url()` | 图片转素材并改写 | 素材 URL | ✅ |
| 外链 `http(s)://` / `data:` / `#` | 原样保留 | 不动 | — |
| 本地文件不存在 | 不静默丢弃：媒体标签替换为 `[资源缺失：xxx]` 占位，`<a>` 链接清空 | 占位 | 计入 `missing_resources` |

> ⚠️ **`https://lexiangla.com/pages/<entry_id>` 不能用作 `<img src>` / `<video src>`**（实测返回整页 HTML，图片裂开）；
> 内嵌媒体必须用素材链接 `https://lexiangla.com/assets/<asset_id>`（或 `public_url`）。
> 详证见 `references/lexiang-api-notes.md`。

## 乐享侧目录结构（防乱、防误删）

```
<目标目录>
└── <HTML 标题>                      ← 单文件 .html 条目（可预览）
    └── 引用资源（请勿删除）           ← 自动创建在 HTML 条目下的子目录
        ├── 图片/   hero.png、pic.webp(原文件)
        ├── 音频/   tone.mp3
        ├── 视频/   demo.mp4
        └── 其他文件/ manual.pdf
```

- 子目录名默认 `引用资源（请勿删除）`（`--subdir-name` 可改），只建实际用到的分类目录。
- **误删保护**：HTML 内嵌的图片/音频链接指向乐享**素材库**（assets），不指向这些归档条目 —— 即使有人删了子目录，页面里的图片/音频仍然正常显示；子目录只是给人看的分类归档副本（亦作为视频/附件的跳转目标，删了它们会导致对应卡片/链接失效）。
- 新建条目时子目录先建为同级临时目录（名字带 `<标题>` 前缀防撞名），HTML 条目建成后自动 `entry_move_entry` 挂到该 HTML 条目下并重命名（实测乐享允许在 `file` 条目下建/移入子目录，侧边栏正常显示层级）。

## 硬性规则

1. 只使用乐享官方凭证：MCP `lxmcp_` token（条目/文件夹/文件上传）+ OpenAPI AppKey/AppSecret（**素材管理**权限，上传图片/音频素材）。配置：`config/<profile>/config.json`，默认 `config/default/config.json`，权限 0600，**已 .gitignore**。缺省自动回退：OpenAPI 读 `~/.lexiang/openapi.json`（须同 `company_from`）；MCP 读 `../upload-html-to-lexiang/config/<profile>/config.json`。
2. **不改用户源文件**：改写结果默认写到同目录 `<stem>.lexiang.html`（`--output-html` 可指定路径，`--in-place` 才覆盖源文件）；批量目录模式自动跳过 `*.lexiang.html`（避免重复处理产物）。
3. **默认新建条目；更新已有条目必须带 `--entry-id <entry_id>`**（取自 `/pages/<id>`）。不带 `--entry-id` 重传会在目标目录堆同名条目。更新时子目录自动复用 HTML 条目下已有的 `引用资源（请勿删除）`。
4. 缺省 `embed-mode=assets`（`https://lexiangla.com/assets/<id>`）：需乐享登录态，不外泄公网 CDN 链接；`--embed-mode public` 用素材 `public_url`（公网可开，但官方说明公网地址有防盗链、仅建议乐享站内展示）。
5. 视频无长期内嵌直链 → 降级为链接卡片并在结果里记 `status: degraded` + `degraded_resources`（不假装成功）；`--no-archive` 只跳过图片/音频的归档副本，视频与附件类仍会归档。
6. 幂等：manifest（`manifests/html-media-import.json`，0600）按源文件绝对路径记录 `content_hash = sha256(改写前 HTML + 所有引用资源字节)`，未变更跳过（`--force` 强制）；素材按 `sha256|kind` 全局缓存复用；归档条目按 sha+分类复用（复用前 `entry_describe_entry` 校验仍存在）。
7. stdout 只输出 JSON（`--json` 时），诊断/进度走 stderr；未知异常单文件捕获，不中断批量。
8. 凭证/清单不入库、不打印明文。

## 用法

```bash
SKILL=~/.workbuddy/skills/upload-html-assets-to-lexiang
```

**预检（不上传，看分类/体积/改写计划）**：

```bash
python3 $SKILL/scripts/html_media_upload.py report.html --dry-run --json
```

**上传到默认目标（配置文件 target_space_id 根目录 / target_entry_id）**：

```bash
python3 $SKILL/scripts/html_media_upload.py report.html --json
```

**指定目标目录 / profile**：

```bash
python3 $SKILL/scripts/html_media_upload.py report.html \
  --target-url "https://lexiangla.com/pages/<目录entry_id>?company_from=xxx" \
  --profile default --json
```

**原地更新已有 HTML 条目**：

```bash
python3 $SKILL/scripts/html_media_upload.py report.html \
  --entry-id "<HTML条目entry_id>" --name "<与现条目一致的标题>" --force --json
```

**批量目录**（每个 `.html` 独立条目 + 各自子目录，自动跳过 `.lexiang.html` 与未变更文件）：

```bash
python3 $SKILL/scripts/html_media_upload.py ./html-dir --parent-entry-id <目录entry_id> --json
```

**其他开关**：`--embed-mode public`、`--no-archive`、`--output-html <path>`、`--in-place`、`--subdir-name`、`--dry-run`、`--force`、`--no-incremental`、`--manifest-path`、`--config-file`、`--mcp-base-url`、`--json`。

## 输出（单文件结果关键字段）

```json
{
  "status": "succeed | degraded | skipped | dry_run | error",
  "entry_id": "HTML 条目 id",
  "page_url": "https://lexiangla.com/pages/<entry_id>?company_from=...",
  "rewritten_html": "/abs/path/report.lexiang.html",
  "subdir": {"entry_id": "...", "name": "引用资源（请勿删除）", "under_html_entry": true},
  "resources": [
    {"ref": "assets/hero.png", "kind": "image", "action": "asset",
     "asset_id": "...", "asset_url": "https://lexiangla.com/assets/...",
     "public_url": "https://image-pub...png", "embed_url": "https://lexiangla.com/assets/...",
     "kb_entry_id": "...", "kb_url": "https://lexiangla.com/pages/...", "kb_category": "image"},
    {"ref": "assets/demo.mp4", "kind": "video", "action": "archive+link-card", "kb_url": "..."},
    {"ref": "assets/missing.png", "kind": "missing", "action": "missing"}
  ],
  "degraded_resources": ["assets/demo.mp4"],
  "missing_resources": ["assets/missing.png"]
}
```

`summary`: `total / succeed / skipped / degraded / failed / degraded_resources`。
`degraded` 主要是视频（改为链接卡片）；`missing` 是本地文件不存在（已注入占位）。

## 降级与限制（如实告知用户）

- **视频不能页内播放**：乐享对 API 上传的 HTML 不提供可长期引用的视频直链（VOD 直链需签名、当前租户 MCP 视频上传通道还报 `InvalidAccessKeyId`）。技能会把视频归档并改写为「▶ 视频卡片」→ 点击打开乐享条目（可下载）；如需页内播放，请把视频压缩到可内联体积或用外部可访问视频 URL。
- **图片素材上限**：官方未给出精确数值，超大图上传失败会以错误记录并中止该文件（可先压缩）。
- **素材格式**：png/jpg/jpeg/gif；webp/svg 等依赖本机 `sips`（macOS 自带）或 `ffmpeg` 转 png，都不可用时报错。
- **音频**：mp3/wav/ogg；其他格式依赖 `ffmpeg` 转 mp3。
- 所有内嵌链接指向乐享（`assets` 模式需乐享登录态）；若把改写后的 `.lexiang.html` 拿到乐享站外打开，`assets` 链接会 401，此时可改用 `--embed-mode public`。

## 目录结构（本 skill）

```
upload-html-assets-to-lexiang/
├── SKILL.md
├── scripts/html_media_upload.py      # 主脚本（分析 / 素材上传 / 归档 / 改写 / 单 HTML 上传 / manifest）
├── references/lexiang-api-notes.md   # 2026-12-14 实测证据：接口、渲染矩阵、限制与坑
├── config/default/config.example.json  # 配置模板（config.json 含密钥，已 gitignore）
└── manifests/                        # 幂等/素材缓存状态（已 gitignore）
```

## 修改后自检

```bash
python3 -c "import ast; ast.parse(open('$SKILL/scripts/html_media_upload.py').read()); print('OK')"
python3 $SKILL/scripts/html_media_upload.py <含本地图片/音频的.html> --dry-run --json
```
