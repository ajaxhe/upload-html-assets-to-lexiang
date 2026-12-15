---
name: upload-html-assets-to-lexiang
description: >-
  Upload an HTML file that references local images / audio / video / attachments
  to a Tencent Lexiang knowledge base as ONE previewable .html entry, without the
  20MB ZIP-bundle limit. Images & audio go to the Lexiang assets API (inline
  https://lexiangla.com/assets/<id> links); videos become real Lexiang video
  entries embedded via the player-only <iframe> page /pages/<id>/iframe (play inline in the HTML preview); other files
  (pdf/zip/...) become KB file entries the links point to; local CSS/JS are
  inlined. All referenced files live in ONE child folder of the HTML entry
  (引用资源, no per-type sub folders). Use when an HTML with local
  media exceeds the 20MB bundle limit or the media should live in the KB.
  将引用本地图片/音频/视频/附件的 HTML 上传乐享：资源先传乐享、改写引用、单文件上传 HTML；
  视频以乐享视频条目的纯播放器 iframe 内嵌、页内可播；引用文件统一放在 HTML 条目下的一个子目录。
---

# upload-html-assets-to-lexiang

「HTML + 本地资源」上传乐享的**不打包**方案：资源先进乐享 → 改写 HTML 里的引用 → 单个 HTML 原样上传（可预览）。

| 场景 | 用哪个 |
|---|---|
| 无本地资源（自包含 HTML） | `upload-html-to-lexiang` raw 直传（本 skill 也能传，等价） |
| 有本地资源、HTML+资源 ≤ 20MB、只想原样展示 | `upload-html-to-lexiang` ZIP bundle（服务端托管资源，`<video>`/`<audio>` 原生页内播放，2026-12-14 实测已恢复） |
| **总体积 > 20MB（大视频/大图），或希望资源作为乐享条目沉淀、可单独检索/下载** | **本 skill** |

## 每类引用怎么处理

| 本地引用 | 上传到 | HTML 里改写成 | 乐享预览效果 |
|---|---|---|---|
| 图片 png/jpg/jpeg/gif（webp/svg/bmp… 先 `sips`/`ffmpeg` 转 png） | OpenAPI 素材 `POST /cgi-bin/v1/assets` | `https://lexiangla.com/assets/<asset_id>`（`--embed-mode public` 用公网 CDN） | ✅ 内联显示 |
| 音频 mp3/wav/ogg（m4a/aac… 先转 mp3） | 同上（type=audio） | 同上 | ✅ `<audio>` 可播 |
| 视频 mp4/mov/webm… | 乐享**视频条目**（`file_apply_upload` → VOD 通道） | 整个 `<video>` 换成 `<iframe src="lexiangla.com/pages/<视频条目>/iframe?ui_page_topbar=0&ui_ai_panel=0&ui_page_footer=0&ui_space_sidebar=0">`（纯播放器嵌入页） | ✅ 页内乐享播放器可播（`--video-embed card` 改为链接卡片） |
| 其他文件 pdf/zip/docx…（`<a href>`、`<object>`、`<embed>`） | 乐享文件条目 | 条目页 `https://lexiangla.com/pages/<entry_id>` | ✅ 点击跳转预览/下载 |
| 本地 CSS / JS | — | 内联为 `<style>` / `<script>`（其中的 `url()` 照常转素材） | ✅ |
| `srcset` / 行内 `style` / `<style>` 里的 `url()`、`<link rel=icon>` | 素材 | 素材 URL | ✅ |
| 外链 http(s) / `data:` / `#`；只有外链源的 `<video>` | — | 不动（本地 poster 仍改写） | — |
| 本地文件不存在 | — | 红框占位 `[资源缺失：xxx]`，`<a>` 置为 `#` | 计入 `missing_resources` |
| **内嵌 base64 媒体**（`src="data:image/png;base64,…"`、`<script id="assets">{key: data:…}</script>` 水合） | 先提取成本地文件（默认 `<文件名>_embedded/`）再按上面各行处理 | 换成乐享地址 / iframe | 同左 |

要点（证据见 `references/lexiang-api-notes.md`）：
- `<img>/<audio>` **只能**用素材链接；`/pages/<id>` 条目页链接放进 `<img src>` 会裂图。
- 乐享 HTML 预览跑在 `*.html-sandbox.lexiang-app.com` 沙箱 iframe 里：带登录态的 `lexiangla.com` 素材与 iframe 能加载，脚本 `fetch` 乐享接口不行（跨域）——所以视频用 iframe 嵌乐享的嵌入页 `/pages/<id>/iframe?ui_*=0`（隐藏顶栏/AI 面板/页脚/空间侧栏，播放器自己签名），而不是取签名直链。
- 视频/音频条目的 `status` 可能是 `failed / video_content_empty`，GIF 文件条目可能是 `failed / extension_not_support`：实测**都能正常播放/预览**（视频条目侧栏同时显示「AI未能识别到语音内容」，推断该状态反映的是 AI 内容解析，不是转码）。判断能否播放以页面实测为准，别只看 status。

## 乐享侧目录结构

```
<目标目录>
└── <HTML 文件名>               ← 单文件 .html 条目（可预览；条目标题默认取文件名，--name 可覆盖）
    └── 引用资源                ← 所有引用文件平铺在这一个目录里
        demo（视频）  cover  chart  bgm（音频）  使用说明 …
```

- 新建时先在同级建临时目录 `〈标题〉·引用资源` 收资源，HTML 条目建好后移到其下并改名；中途失败会删掉临时目录。
- 图片/音频在页面里走素材链接，删了目录里的副本不影响显示；**视频 iframe 与附件链接指向目录里的条目，删了就失效**。
- `--no-archive`：图片/音频不留副本（视频、被 `<a>` 链接的文件仍会上传）。

## 硬性规则

1. 凭证：MCP `lxmcp_` token（条目/上传）+ OpenAPI AppKey/AppSecret（**素材管理**权限）。配置 `config/<profile>/config.json`（默认 `default`，0600，已 gitignore）；缺省回退 `~/.lexiang/openapi.json`（须同 `company_from`）与 `../upload-html-to-lexiang/config/<profile>/config.json`。
2. 不改源文件：改写结果写到同目录 `<stem>.lexiang.html`（`--output-html` 指定，`--in-place` 才覆盖源）；目录批量模式跳过 `*.lexiang.html`。
3. 默认新建条目；**更新已有条目必须 `--entry-id`**，否则同目录堆同名条目。更新时复用 HTML 条目下已有的资源目录（旧默认名「引用资源（请勿删除）」的目录会自动改名为当前名）。
4. 幂等：HTML 条目在乐享被删掉后，下次运行会自动重新新建，不会误判为跳过。manifest（`manifests/html-media-import.json`）按 HTML+资源+内联 CSS/JS+选项算 hash，未变更跳过（`--force` 强制）；素材按 `sha|kind` 全局缓存；目录里的条目按 sha 复用（须仍在当前资源目录下）。
5. **内嵌 base64 媒体按体积选择性落地**：只把**不小于 `--inline-min-mb`（默认 1MB）的图片和视频**提取成文件再分别上传（含 `<script id="assets">` 键值水合写法），默认目录 `<文件名>_embedded/`；音频、其它格式、小于阈值的文件一律保持内联不动，避免把页面切成一堆碎文件。`--no-extract-inline` 关闭；提取后 HTML 仍超 `--max-html-mb`（默认 10MB）会在结果里告警；下次运行会清掉上次提取、这次不再用的文件。
6. 资源目录里不再被引用的旧条目只在结果 `stale_entries` 里列出；加 `--prune` 才删除（含旧版「图片/音频/视频/其他文件」分类子目录）。
7. `--json` 时 stdout 只有 JSON，进度走 stderr；单文件异常不中断批量。凭证与 manifest 不入库、不打印。

## 用法

```bash
SKILL=~/.workbuddy/skills/upload-html-assets-to-lexiang/scripts
python3 $SKILL/html_media_upload.py report.html --dry-run --json          # 预检：每个资源的 kind / action
python3 $SKILL/html_media_upload.py report.html --json                    # 传到配置的默认目录
python3 $SKILL/html_media_upload.py report.html --target-url "https://lexiangla.com/pages/<目录id>?company_from=xxx" --json
python3 $SKILL/html_media_upload.py report.html --entry-id <HTML条目id> --prune --json   # 原地更新 + 清理旧资源
python3 $SKILL/html_media_upload.py ./html-dir --parent-entry-id <目录id> --json          # 批量
```

其他开关：`--video-embed card`、`--embed-mode public`、`--no-archive`、`--subdir-name`、`--name`、`--profile`、`--config-file`、`--mcp-base-url`、`--output-html`、`--in-place`、`--force`、`--no-incremental`、`--manifest-path`。

## 输出（单文件关键字段）

```json
{"status": "succeed | degraded | skipped | dry_run | error",
 "entry_id": "…", "page_url": "https://lexiangla.com/pages/<id>?company_from=…",
 "rewritten_html": "/abs/report.lexiang.html",
 "html_size_before": 74953736, "html_size_after": 2490719,
 "inline_dir": "/abs/report_embedded", "inline_extracted": [{"name": "video-01.mp4", "kind": "video", "size": 5701857, "mime": "video/mp4"}],
 "folder": {"entry_id": "…", "name": "引用资源", "under_html_entry": true},
 "resources": [{"ref": "assets/demo.mp4", "kind": "video", "action": "video-entry+iframe", "kb_entry_id": "…", "kb_url": "…", "kb_entry_type": "video"},
               {"ref": "assets/a.png", "kind": "image", "action": "asset+archive", "asset_id": "…", "embed_url": "…", "kb_entry_id": "…"}],
 "degraded_resources": [], "missing_resources": [], "stale_entries": [], "pruned_entries": []}
```
`degraded` 只在 `--video-embed card` 时出现（视频不能页内播放）。

## 限制（如实告知用户）

- 视频 iframe 宽度较窄时（默认最大 800px，原 `<video width>` 作参考、最小 480px）只显示播放器；单独在很宽的窗口打开嵌入页时，右侧仍会出现「知识点/文稿」面板（`ui_ai_panel=0` 不隐藏它，2026-12-15 实测）。乐享播放器 `.video-container` 有 `min-height:500px`：原 `<video>` 的盒子低于 500px 时，iframe 会按 500px 高同比例渲染再 `transform: scale()` 缩进原盒子并裁掉播放器 `.video-container` 的 `padding:0 25px 30px` 白边（wrapper 加 `overflow:hidden`），否则控制条会被裁掉或四周空白过多；原 `<video style>` 原样放在外层 wrapper 上，不追加边框/背景。把 `.lexiang.html` 拿到乐享站外打开时 iframe/素材需登录，站外场景用 `--video-embed card --embed-mode public`。
- 素材接口只收 png/jpg/jpeg/gif 与 mp3/wav/ogg，其余格式依赖本机 `sips`/`ffmpeg` 转换，都没有时报错。
- 单个图片素材的大小上限官方未给，超大图失败会以错误返回（先压缩）。

## 目录结构

```
upload-html-assets-to-lexiang/
├── SKILL.md
├── scripts/
│   ├── html_media_upload.py   # CLI + 编排（规划 / 上传 / 改写 / 目录整理 / manifest）
│   ├── html_refs.py           # 纯本地：HTML 扫描、引用分析、改写、iframe/卡片片段
│   └── lexiang_client.py      # 网络：配置、MCP、OpenAPI 素材、双通道文件上传、条目操作
├── references/lexiang-api-notes.md   # 接口实测证据与坑
├── config/default/config.example.json
└── manifests/                 # 幂等状态（gitignore）
```

## 修改后自检

```bash
cd $SKILL && python3 -m py_compile *.py && rm -rf __pycache__
python3 $SKILL/html_media_upload.py <含图片/音频/视频/pdf 的.html> --dry-run --json
```
真实上传后用浏览器打开 `page_url` 核验：图片显示、音频可播、视频 iframe 可播、附件链接可跳转、侧栏只有一个资源目录。
