---
name: upload-html-assets-to-lexiang
description: >-
  Upload an HTML file or a directory (HTML + local images / videos / PDF / Office attachments)
  to a Tencent Lexiang knowledge base as ONE previewable entry. Size-aware strategy, MCP-only by
  default (raw HTML / ZIP bundle with index.html / split heavy media out / compress images);
  OpenAPI assets are used ONLY when the bundle still exceeds the backend limits after image
  compression. Videos are embedded via their Lexiang player iframe; PDF/Office attachments become
  KB entries linked from the HTML. Use when uploading HTML near or above Lexiang's limits
  (default: 20MB single HTML, 200MB ZIP bundle, 20MB server-proxied resources). 将 HTML 文件或
  目录上传乐享知识库：默认只走 MCP，按体积自动选择直传 / ZIP 打包 / 拆分视频附件 / 压缩图片，
  最后才在必要时走 OpenAPI 素材；视频 iframe 内嵌，附件引用。阈值在 config/default/limits.json。
---

# upload-html-assets-to-lexiang

HTML（单文件或目录）上传乐享的**体积自适应策略**：**默认不依赖 OpenAPI**，只用 MCP 的条目/文件上传能力；只有在「HTML + 图片压缩后仍超出乐享限制」时才需要 OpenAPI 素材接口。

## 阈值配置（代码与配置分离）

所有阈值都在 **`config/default/limits.json`**（随 skill 版本发布），乐享后台调整限制时**只改这个 JSON，不动脚本**。脚本侧由 `scripts/limits.py` 加载，`config/<profile>/limits.json` 可只写要覆盖的字段（浅合并，`layout` 按键合并），`--limits-file <path>` 可临时指定。

当前默认值（2026-12 后台统一调整后）：

| 配置字段 | 默认值 | 含义 |
|---|---|---|
| `max_html_mb` | **20** | 单个 HTML 文件上限（`--max-html-mb` 可临时覆盖） |
| `max_zip_mb` | **200** | HTML ZIP bundle（压缩包）上限（`--max-zip-mb` 可临时覆盖） |
| `max_unzipped_mb` | **1024** | ZIP 解压后总量上限（1GB） |
| `proxied_max_file_mb` | **20** | 服务端代理资源**单文件**上限 |
| `proxied_max_total_mb` | **20** | 服务端代理资源**合计**上限 |
| `proxied_exclude_exts` | 图片/音视频/字体等扩展名 | 这些文件直接 302 到 COS，**不计入**代理资源（HTML 本身也按 `max_html_mb` 单独限制、不计入）；其余文件（CSS/JS/JSON/其它）计入代理资源 |
| `inline_min_mb` / `inline_image_floor_mb` | 1 / 0.125 | 内嵌 base64 图片提取阈值及其自动下调下限 |
| `compress_tiers` / `image_compress_exts` | 4 档（q82→50，2560→1280px） | 图片逐档压缩 |
| `layout.*` | 500/480/900/30/25/44×48 … | 视频 iframe 布局与全屏点击层几何（px）；见下方「要点」 |
| `subdir_name` / `image_subdir_name` / `manifest_path` | 引用资源 / 图片 / manifests/… | 目录名与 manifest 位置 |
| `pipeline_version` | `v7-html20-zip200` | 变更会强制重传（幂等 hash 也含全部阈值与 layout，改配置即触发重传） |

下文所有 "20MB / 200MB / 20MB 代理资源 / 0.125MB" 均为**默认配置**下的数值；实际以 `limits.json` 为准，脚本输出（`steps`、错误信息）里的数字都取自配置。

## 策略（按顺序判断）

限制（默认）：单个 HTML ≤ 20MB，ZIP ≤ 200MB，解压后总量 ≤ 1GB，服务端代理资源单文件 ≤ 20MB 且合计 ≤ 20MB；ZIP 包内主文件统一改名 `index.html`。每一步都用 `_fit_check()` 校验这些限制，未通过时 `steps` 会写明原因（如 `服务端代理资源合计 25.00MB > 20MB`）。

| 步骤 | 条件 | 动作 | 需要 OpenAPI？ |
|---|---|---|---|
| 1 | 单个 HTML ≤ 20MB 且无本地引用 | **直传 HTML**（raw） | ❌ |
| 1' | 单个 HTML ≤ 20MB 但有本地相对引用 | 走 ZIP 打包（html + 引用文件）；通过体积校验 → 步骤2，否则走下面的拆分流程 | ❌ |
| 2 | 目录，入口 HTML ≤ 20MB，整目录 ZIP 通过体积校验 | **ZIP bundle 上传**（整目录打包，主 HTML 改名 `index.html`） | ❌ |
| 3 | HTML > 20MB（或上传包未通过体积校验） | 把内嵌 base64 的**图片（≥1MB）**、**全部视频**、**全部 PDF/Office 附件**提取成本地文件；若 HTML 仍 > 20MB，自动逐档降低图片阈值（下限 **0.125MB**，再低会把大量 icon 图都拆出来）继续提取 | ❌ |
| 4a | 步骤3 后 HTML ≤ 20MB 且 ZIP（HTML+全部资源）通过体积校验 | **ZIP bundle 上传** | ❌ |
| 4b | HTML ≤ 20MB 但 ZIP 未通过校验 | 只把 **HTML + 图片/CSS/JS 等**打进 ZIP（通过校验时上传）；**视频**单独传乐享视频条目并改写为 iframe 嵌入，**PDF/Office 附件**传乐享文件条目并改写为引用链接（PDF/Office 计入代理资源，拆出去能降低代理资源合计） | ❌ |
| 5 | 4b 的 ZIP 仍未通过校验（超限项不是代理资源时） | **压缩图片**（同格式，`sips`/`ffmpeg`，逐档降质量/尺寸）；压后通过校验 → ZIP 上传。若超限项本身就是代理资源（压缩图片无帮助）会直接跳过本步 | ❌ |
| 6 | 压缩后仍未通过校验 | **图片走 OpenAPI 素材** `POST /cgi-bin/v1/assets`，HTML 里改写为 `https://lexiangla.com/assets/<id>` 并直传；**同时把图片副本单独存到 HTML 条目下的子目录**（默认「图片」，`--image-subdir-name`），避免图片多了以后视频/附件不好找；**此时才要求配置/提示 OpenAPI 三项凭证** | ✅ |
| 7 | 上述处理后单个 HTML 仍 > 20MB，或剩余代理资源仍超 20MB | 诚实报错 `HTML_TOO_LARGE`：系统暂不支持，并给出超限原因与建议（拆分 HTML / 精简内联 CSS·JS / 大资源改外链） | — |

关键约定：
- 目录模式 = **一个条目**：入口取 `index.html`/`index.htm`，没有则要求目录根下唯一的 `.html`；多个又无 index 时报错让你指定入口。旧版"目录下每个 html 各传一个"的批量语义已取消。
- 单个 HTML 有本地相对引用时不能 raw 直传（预览会裂图），所以先试 ZIP bundle；无引用且 ≤20MB 才是严格意义的步骤1。
- 只有进入步骤3 / 上传包未通过体积校验才会做内嵌媒体提取和改写；小 HTML / 小目录原样打包，不动内容。
- 拆分后 `引用资源` 目录里只放**单独上传的视频和 PDF/Office 附件**（页面依赖这些条目）；图片在 ZIP 里或（步骤6）走素材链接，不再在 `引用资源` 里留副本（`--no-archive` 已废弃，仅保留兼容）。
- 步骤6（`openapi_assets`）时图片副本（KB 文件条目）单独存放在 **HTML 条目下的子目录**「图片」（`--image-subdir-name` 可改）；新建时先建临时目录 `〈标题〉·图片`，HTML 条目建好后移入并改名，失败自动清理。页面里图片用的是 `assets/<id>` 素材链接，不依赖这个子目录，删了不影响显示（只是目录里的参考副本）。
- 提取到本地的文件默认放 `<HTML 文件名>_embedded/`（含 `image-NN` / `video-NN` / `file-NN`），改写后的 HTML 另存 `<stem>.lexiang.html`（`--in-place` 才覆盖源文件）。

## 每类引用怎么处理

| 引用类型 | 常规路径（整包通过体积校验） | 拆分/素材路径 | 乐享预览效果 |
|---|---|---|---|
| 图片（png/jpg/gif，webp/svg 先转换） | 留在 ZIP 内（相对路径）；图片不计入代理资源，只吃 ZIP/解压总量 | 拆到 ZIP 的"HTML+图片"包；ZIP 仍超 200MB 先压缩；再不行走 OpenAPI 素材 `assets/<id>` | ✅ 显示 |
| 音频（mp3/wav/ogg） | 留在 ZIP 内 | 留在 ZIP；步骤6 走素材（同图片） | ✅ `<audio>` 可播 |
| 视频（mp4/mov/webm…） | 留在 ZIP 内 | 传**乐享视频条目** → `<video>` 整块换成播放器 iframe（`--video-embed card` 改为链接卡片） | ✅ 页内可播 + 页面内全屏 |
| PDF / Office（pdf/doc/docx/xls/xlsx/ppt/pptx…） | 留在 ZIP 内（**计入代理资源**：合计 ≤20MB） | 传**乐享文件条目** → `<a href>` 改写为条目页链接 | ✅ 点击预览/下载 |
| 其它文件（zip、字体等） | 留在 ZIP 内（字体不计入代理资源，其它计入） | 留在 ZIP；步骤6 若剩非图片本地文件则随 HTML 再打一个 ZIP | — |
| 本地 CSS / JS | 留在 ZIP 内（保持 `<link>`/`<script src>`）；**计入代理资源** | 拆分包保留为文件；步骤6 直接内联进 HTML（内联后体积计入 HTML 的 20MB） | ✅ |
| `srcset` / `poster` / `style="url()"` / `<style>` `url()` / `<link rel=icon>` / `<object>` / `<embed>` | 随分析识别处理 | 同左 | ✅ |
| 外链 http(s) / `data:` / `#` | 不动 | 不动 | — |
| 本地文件缺失 | 不改写，结果里 `missing_resources` 列出 | 红框占位 `[资源缺失：xxx]` | 提示 |
| **内嵌 base64 媒体**（`src="data:..."` / `<script id="assets">` 水合） | 小于阈值不提取，保持内联 | 视频、PDF/Office 附件**无条件提取**；图片 ≥ `--inline-min-mb`（默认1MB）提取，HTML 仍超 20MB 时自动降低阈值（下限 0.125MB） | 同左 |

要点（证据见 `references/lexiang-api-notes.md`）：
- 视频 iframe 之所以可行：`/pages/<id>/iframe?ui_page_topbar=0&ui_ai_panel=0&ui_page_footer=0&ui_space_sidebar=0` 是纯播放器嵌入页，播放器自己签名；乐享 HTML 预览在 `*.html-sandbox.lexiang-app.com` 沙箱里，带登录态能加载。播放器 `.video-container` 有 `min-height:500px`、`padding:0 25px 30px`，原 `<video>` 盒子小时按 `_embed_inner_style()` 规则等比缩放并裁掉白边（原 style 放 wrapper，不追加边框/背景）；这些布局数值在 `limits.json` 的 `layout` 节（`iframe_min_height` / `iframe_ideal_min_width` / `iframe_pad_x` / `iframe_pad_bottom` …）。
- **页面内全屏**：乐享预览沙箱里播放器自带的全屏按钮点了没反应（嵌套 iframe 的 Fullscreen API 被上层权限策略拒绝，且跨域改不了播放器 DOM）。skill 会在 iframe 右下角原全屏按钮位置盖一个透明点击层（`lx-video-fs-hit`，几何取自 `layout.fullscreen_hit_*`，小盒子按内容缩放比例、大盒子让出播放器 25px/30px 内边距）：点击把 wrapper 切到「页面内全屏」（`position:fixed` 铺满预览视口，视频不重载、播放不中断），展开后点击层挪到播放器右下角全屏箭头原位，再点一次（或按 Esc）收起，不额外加浮层按钮；HTML 末尾只注入一份 `#lx-video-fs-style` + `#lx-video-fs-js`（样式里的点击层坐标由 `layout` 生成）。脚本被禁用时点击层本身就是视频条目页链接，会新窗口打开视频（降级）。
- `<img>/<audio>` 不能用条目页链接（会裂图）；素材直链只有 OpenAPI assets 能给，这正是步骤6 才需要 OpenAPI 的原因。
- 视频/音频条目状态可能是 `failed / video_content_empty`（AI 没识别到语音），不影响播放；判断以页面实测为准。

## 乐享侧目录结构

```
<目标目录>
└── <标题>                     ← HTML 条目（raw .html 或 HTML bundle .zip，条目类型 file）
    ├── 引用资源                ← 仅拆分上传时的视频 / PDF / Office 附件
    │   ├── demo（视频条目）  使用说明（PDF 文件条目） …
    └── 图片                    ← 仅步骤6（openapi_assets）时的图片副本（KB 文件条目，页面不依赖）
        image-01（图片） …
```

- 步骤1/2/4a 只产生一个 HTML 条目，没有子目录；步骤4b/5 有视频或附件时才建 `引用资源`（新建时先在目标目录下建临时目录 `〈标题〉·引用资源` 收资源，HTML 条目建好后移入并改名；失败自动清理）。
- 步骤6 会再在 HTML 条目下建 `图片` 子目录存图片副本（同样先临时目录再移入改名）；页面图片走 `assets/<id>` 素材链接，不依赖该子目录。
- 目录里的视频/附件条目被删 → 页面视频/附件失效；图片不依赖目录（在 ZIP 里或素材链接）。

## 硬性规则

1. 凭证：只需 MCP `lxmcp_` token（条目/上传）；**OpenAPI 三项（`openapi_app_key` / `openapi_app_secret` / `openapi_staff_id`）仅在步骤6 校验**，缺了只在那一步报错并提示配置。配置 `config/<profile>/config.json`（默认 `default`，0600，gitignore）；MCP 缺省回退 `../upload-html-to-lexiang/config/<profile>/config.json`；OpenAPI 缺省回退 `~/.lexiang/openapi.json`。**阈值配置** `config/default/limits.json`（入库，唯一权威来源）；`config/<profile>/limits.json`、`--limits-file` 可覆盖。
2. ZIP bundle 规则：包内根必须有 `index.html`；`file_apply_upload(name="<标题>.zip", mime_type="application/zip", extension="html")` 才会走乐享 HTML bundle 解包管道（name 用 `.html` 会绕过解包导致预览坏）。
3. 不改源文件：改写结果写 `<stem>.lexiang.html`（`--output-html` / `--in-place`）；目录模式跳过 `*.lexiang.html`、隐藏文件、`*_embedded/` 目录。
4. 默认新建；**更新已有条目必须 `--entry-id`**，否则堆同名条目；更新时 `file_id=entry.target_id` + `parent_entry_id=entry.id`。
5. 幂等：manifest（`manifests/html-media-import.json`，路径可在 `limits.json` 改）按 HTML+引用资源+内联 CSS/JS+选项+全部阈值/layout 算 hash（含 `pipeline_version`），未变更且条目还在则 `skipped`（`--force` 强制）；资源条目按 sha 复用；被删的条目下次自动重传。改 `limits.json` 任一阈值会让 hash 变化并重传一次。
6. 提取目录清理：只清理自己生成的 `image-NN.* / video-NN.* / file-NN.*` 上次残留，不动其它文件；编号从目录里已有最大序号继续，不会覆盖。
7. `--json` 时 stdout 只有 JSON，进度走 stderr；凭证与 manifest 不入库、不打印。

## 用法

```bash
SKILL=~/.workbuddy/skills/upload-html-assets-to-lexiang/scripts
python3 $SKILL/html_media_upload.py report.html --dry-run --json            # 预检：策略/体积/资源动作
python3 $SKILL/html_media_upload.py report.html --json                      # 单文件上传到默认目录
python3 $SKILL/html_media_upload.py ./site --json                           # 目录模式（一个条目，ZIP/拆分）
python3 $SKILL/html_media_upload.py report.html --target-url "https://lexiangla.com/pages/<目录id>?company_from=xxx" --json
python3 $SKILL/html_media_upload.py report.html --entry-id <条目id> --prune --json   # 原地更新 + 清理旧资源
python3 $SKILL/html_media_upload.py report.html --limits-file ./my-limits.json --dry-run --json   # 临时换阈值
```

其他开关：`--limits-file`（阈值 JSON，默认 `config/default/limits.json`）、`--max-html-mb`（默认 20）、`--max-zip-mb`（默认 200）、`--inline-min-mb`（1，自动下调下限 0.125）、`--image-subdir-name`（图片，步骤6）、`--no-compress-images`、`--no-extract-inline`、`--video-embed card`、`--embed-mode public`、`--subdir-name`、`--name`、`--profile`（同时决定是否叠加 `config/<profile>/limits.json`）、`--config-file`、`--mcp-base-url`、`--output-html`、`--in-place`、`--force`、`--no-incremental`、`--manifest-path`、`--no-archive`（已废弃无效果）。命令行显式给的 `--max-html-mb / --max-zip-mb / --inline-min-mb` 优先于配置。

## 输出（关键字段）

```json
{"status": "succeed | degraded | skipped | dry_run | error",
 "upload_strategy": "raw_html | zip_bundle | zip_bundle_split | zip_bundle_compressed | openapi_assets",
 "strategy_label": "…", "steps": ["决策过程逐条说明…"],
 "entry_id": "…", "page_url": "https://lexiangla.com/pages/<id>?company_from=…",
 "html_size_before": 74953736, "html_size_after": 7135636, "zip_size": 13170995,
 "inline_extracted": [{"name": "video-01.mp4", "kind": "video", "size": 5701857, "mime": "video/mp4"}],
 "inline_dir": "/abs/report_embedded", "inline_threshold_mb": 0.125,
 "compressed_images": [{"rel": "…", "before": 26087773, "after": 3610699, "quality": 82, "max_dim": 2560}],
 "requires_openapi": false,
 "limits": {"version": "2026-12-21", "pipeline_version": "v7-html20-zip200", "max_html_mb": 20.0,
            "max_zip_mb": 200.0, "max_unzipped_mb": 1024.0, "proxied_max_file_mb": 20.0,
            "proxied_max_total_mb": 20.0, "sources": ["builtin", "…/config/default/limits.json"]},
 "folder": {"entry_id": "…", "name": "引用资源", "under_html_entry": true},
 "image_folder": {"entry_id": "…", "name": "图片", "under_html_entry": true},
 "resources": [{"ref": "demo.mp4", "kind": "video", "action": "video-entry+iframe", "kb_entry_id": "…", "kb_url": "…"},
               {"ref": "a.pdf", "kind": "attachment", "action": "kb-entry-ref", "kb_entry_id": "…"},
               {"ref": "a.png", "kind": "image", "action": "in-zip"},
               {"ref": "img/a.png", "kind": "image", "action": "asset-inline+archive", "asset_id": "…",
                "kb_entry_id": "…", "kb_url": "…"}],
 "rewritten_html": "/abs/report.lexiang.html",
 "missing_resources": [], "degraded_resources": [], "stale_entries": [], "pruned_entries": []}
```
- `dry_run` 时 `upload_strategy` / `zip_size` / `planned_heavy` / `planned_zip_files` / `planned_image_folder` / `requires_openapi` 给出完整计划；`error` 时带 `error`、`error_code`（`HTML_TOO_LARGE` / `OPENAPI_REQUIRED`）。`limits` 字段记录本次生效的阈值、版本与来源文件。
- `folder` 只在有视频/附件拆出时出现；`image_folder` 只在 `openapi_assets` 时出现；素材上传超限（如单图超过素材接口大小限制）会自动压到可上传尺寸再重试一次。
- `degraded` 只在 `--video-embed card` 时出现；`openapi_assets` 且缺凭证时返回 `error`（不产生任何上传副作用，视频/附件尚未上传）。

## 限制（如实告知用户）

- 单个 HTML 剥离视频/图片/附件后仍 > 20MB：不支持，直接报错，不会硬传。
- 乐享后台限制（默认值，改 `config/default/limits.json` 适配）：单个 HTML ≤ 20MB、ZIP ≤ 200MB、解压后总量 ≤ 1GB、服务端代理资源（包内除音视频/图片/字体外的文件，如 CSS/JS/PDF/Office/JSON/其它）单文件 ≤ 20MB 且合计 ≤ 20MB。压缩只做**同格式**降质量/缩尺寸（sips 优先，其次 ffmpeg），png 不支持转 jpg（避免改扩展名破坏 CSS 引用）；无 sips/ffmpeg 时跳过压缩直接进入步骤6。
- 提取阈值会"自适应下调"：HTML 超 20MB 且降低到 1MB 以下仍有大量内嵌图片时，会继续提取更大的剩余图片直到 HTML ≤20MB；**下限 0.125MB**（再小的多为 icon，拆出来文件数爆炸且收益低），到下限仍超 20MB 就如实报 `HTML_TOO_LARGE`，不再继续拆小图。
- 步骤6 要求 OpenAPI 凭证（素材管理权限）；只支持 png/jpg/jpeg/gif 与 mp3/wav/ogg，其它格式依赖 sips/ffmpeg 转换。
- 视频 iframe 布局细节同 0.3.0（小盒子缩放、裁播放器白边、原 style 放 wrapper 不加边框/背景；数值在 `limits.json` 的 `layout` 节）；页面内全屏是铺满乐享预览区域（不是浏览器级全屏），浏览器级全屏请单独打开视频条目页；站外打开需 `--video-embed card --embed-mode public`。
- 资源文件位于 HTML 所在目录之外（如 `../shared/a.png`）时无法保持相对路径打进 ZIP，会报错提示移到同目录。

## 目录结构

```
upload-html-assets-to-lexiang/
├── SKILL.md
├── scripts/
│   ├── html_media_upload.py   # CLI + 策略决策 / 打包 / 压缩 / 上传 / manifest
│   ├── html_refs.py           # 纯本地：扫描、引用分析、提取内嵌媒体、改写、iframe 片段
│   ├── lexiang_client.py      # 网络：配置、MCP、OpenAPI 素材、双通道文件上传、条目操作
│   └── limits.py              # 阈值配置加载（config/default/limits.json + profile/--limits-file 覆盖）
├── references/lexiang-api-notes.md
├── config/default/config.example.json   # 凭证模板
├── config/default/limits.json           # 阈值配置（入库，改这里即可）
└── manifests/                 # 幂等状态（gitignore）
```

## 修改后自检

```bash
cd $SKILL && python3 -m py_compile *.py && rm -rf __pycache__
python3 $SKILL/html_media_upload.py <含图片/视频/pdf 的.html> --dry-run --json
python3 $SKILL/html_media_upload.py <含 index.html 的目录> --dry-run --json
```
真实上传后用浏览器打开 `page_url` 核验：ZIP/拆分后图片、视频 iframe、附件链接都能显示/打开；「引用资源」目录只在有视频/附件时出现；`openapi_assets` 时 HTML 条目下应有「图片」子目录且页面图片走 `assets/<id>`。
