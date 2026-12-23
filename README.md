# upload-html-assets-to-lexiang

把 **HTML 文件或目录（HTML + 本地图片 / 音频 / 视频 / PDF / Office 附件）** 上传到乐享知识库，得到一个可以直接预览的 HTML 条目。

默认**只用 MCP**（条目/文件上传），**不依赖 OpenAPI 素材接口**；只有「上传包压缩后仍超出乐享限制」时才会用到 OpenAPI 素材接口，并在那一步提示配置凭证。

> 版本 0.6.0 · 适用于乐享公有云（`lexiangla.com`）

---

## 阈值配置（`config/default/limits.json`）

所有阈值都抽到了配置文件，**与脚本代码分离**：乐享后台调整上传限制时只改 JSON，不用改代码。

- 默认配置：`config/default/limits.json`（随仓库发布、入库）
- 按 profile 覆盖：`config/<profile>/limits.json`（只写要改的字段，浅合并；`layout` 按键合并）
- 临时覆盖：`--limits-file <path>`（在默认配置之上叠加，同样只需写要改的字段）
- 命令行显式参数（`--max-html-mb` / `--max-zip-mb` / `--inline-min-mb`）优先级最高
- 加载顺序：内置兜底（`scripts/limits.py` `BUILTIN_DEFAULTS`，仅防文件缺失）→ `config/default/limits.json` → `config/<profile>/limits.json` → `--limits-file`
- 输出 JSON 的 `limits` 字段会记录本次生效的阈值、版本与来源文件；`hash` 包含全部阈值与 layout，**改配置会自动触发一次重传**

当前默认值（2026-12 乐享后台统一调整后）：

| 字段 | 默认 | 含义 |
|---|---|---|
| `max_html_mb` | 20 | 单个 HTML 文件上限（MB） |
| `max_zip_mb` | 200 | HTML ZIP bundle（压缩包）上限（MB） |
| `max_unzipped_mb` | 1024 | ZIP 解压后总量上限（1GB） |
| `proxied_max_file_mb` | 20 | 服务端代理资源**单文件**上限（MB） |
| `proxied_max_total_mb` | 20 | 服务端代理资源**合计**上限（MB） |
| `proxied_exclude_exts` | 图片/音视频/字体等 | 这些文件直接 302 到 COS，**不计入**代理资源；其余文件（CSS / JS / JSON / PDF / Office / 其它）计入。HTML 本身按 `max_html_mb` 单独限制，也不计入 |
| `inline_min_mb` / `inline_image_floor_mb` | 1 / 0.125 | 内嵌 base64 图片提取阈值及其自动下调下限（MB） |
| `image_compress_exts` / `compress_tiers` | `.jpg .jpeg .png` / 4 档 | 逐档压缩：q82@2560 → q72@2048 → q62@1600 → q50@1280 |
| `layout.*` | 500/480/900/320/25/30/200、44×48、20、25/30 | 视频 iframe 布局（播放器 min-height / 最小理想宽 / 最大最小底宽 / 内边距 / 内容最小宽）与全屏透明点击层几何 |
| `subdir_name` / `image_subdir_name` | 引用资源 / 图片 | 乐享侧资源子目录名 |
| `manifest_path` | `manifests/html-media-import.json` | 幂等状态文件（相对 skill 根目录） |
| `pipeline_version` | `v7-html20-zip200` | 改写逻辑版本号，变更强制重传 |

字段说明也写在 JSON 顶部的 `_comment` / `_字段说明` / `_覆盖方式` 里（以 `_` 开头的键会被忽略）。

---

## 处理策略（一句话版）

乐享的后台限制（默认值，改 `limits.json` 适配）：**单个 HTML ≤ 20MB**、**ZIP bundle ≤ 200MB**、**解压后总量 ≤ 1GB**、**服务端代理资源（包内除音视频/图片/字体外的文件）单文件 ≤ 20MB 且合计 ≤ 20MB**。每一步都用 `_fit_check()` 校验这四项，不通过时 `steps` 会写明具体原因（如 `服务端代理资源合计 25.00MB > 20MB`）。脚本按下面顺序自动选路：

1. **单个 HTML ≤ 20MB 且无本地引用** → 直接上传 HTML（raw）
   - 单个 HTML 有本地相对引用（如 `assets/a.png`）时不能直传，先尝试 ZIP 打包
2. **目录且 HTML ≤ 20MB、整目录 ZIP 通过体积校验** → 整目录打 ZIP（主 HTML 改名 `index.html`）上传
3. **HTML > 20MB（或上传包未通过体积校验）** → 把内嵌 base64 的 **图片（≥1MB）、全部视频、全部 PDF/Office 附件** 提取成本地文件；若 HTML 还 > 20MB，自动逐档调低图片阈值继续提取（**下限 0.125MB**，再低会把大量 icon 图拆出来）
4. **处理后 HTML ≤ 20MB**：
   - 整个 ZIP（HTML + 全部资源）通过体积校验 → **ZIP 上传**
   - 否则只把 **HTML + 图片/CSS/JS** 打 ZIP；**视频**单独传乐享视频条目，用 **iframe** 嵌入回 HTML；**PDF/Office** 传文件条目，用**链接引用**。通过体积校验 → 上传
5. **仍未通过校验** → 同格式**压缩图片**（`sips`/`ffmpeg`，逐档降质量/尺寸），通过 → ZIP 上传；若超限项本身是服务端代理资源（压缩图片无帮助）会直接跳到步骤6
6. **还是不行** → **图片走 OpenAPI 素材**（`POST /cgi-bin/v1/assets` → `https://lexiangla.com/assets/<id>`），HTML 改写后直传；同时把图片副本单独存到 HTML 条目下的子目录「图片」（`--image-subdir-name`）。**只有这一步需要 OpenAPI 三项凭证**
7. **单个 HTML 处理后仍 > 20MB，或剩余代理资源仍超 20MB** → 如实报错 `HTML_TOO_LARGE`，给出超限原因与建议（拆分 HTML / 精简内联 CSS·JS / 大资源改外链）

预检时 `upload_strategy` 会明确告诉你走了哪条路：
`raw_html` / `zip_bundle` / `zip_bundle_split` / `zip_bundle_compressed` / `openapi_assets`，`steps` 里是每一步的决策记录和体积数字。

---

## 快速开始

### 1. 配置凭证（只需一次）

```bash
cd ~/.workbuddy/skills/upload-html-assets-to-lexiang
cp config/default/config.example.json config/default/config.json
chmod 600 config/default/config.json
```

| 字段 | 说明 | 从哪里拿 |
|---|---|---|
| `mcp_token` | 乐享 MCP 凭证（`lxmcp_` 开头） | https://lexiangla.com/ai/claw |
| `company_from` | 企业标识 | 同上 |
| `target_space_id` | 默认上传到哪个知识库（根目录） | 知识库链接 `/spaces/<id>` |
| `target_entry_id` | 可选：默认上传到哪个目录 | 目录链接 `/pages/<id>` |
| `openapi_app_key` / `openapi_app_secret` / `openapi_staff_id` | **仅步骤6**（图片走素材库）需要，需「素材管理」权限 | 乐享管理后台 → 开发 → 接口凭证管理 |

- 默认流程（步骤1~5）**不读 OpenAPI 凭证**，不填也能跑。
- 需要时（步骤6）才校验；缺失会报 `OPENAPI_REQUIRED` 并提示填这三项，且**不会先上传视频/附件**（无半成品副作用）。
- 省事办法：OpenAPI 字段缺失时自动从 `~/.lexiang/openapi.json`、`~/.config/lexiang-upload/`；MCP 字段缺失时自动从 `../upload-html-to-lexiang/config/<profile>/config.json` 读取。配置文件已 gitignore。

### 2. 先预检（不上传）

```bash
SKILL=~/.workbuddy/skills/upload-html-assets-to-lexiang/scripts
python3 $SKILL/html_media_upload.py 报告.html --dry-run --json
python3 $SKILL/html_media_upload.py ./站点目录 --dry-run --json
```

结果给出策略、每一步体积、是否 `requires_openapi`、会提取/上传哪些文件、每个引用的 `action`，以及本次生效的 `limits`（含来源文件）。

### 3. 上传

```bash
# 单文件，上传到配置里的默认位置
python3 $SKILL/html_media_upload.py 报告.html --json

# 目录（一个条目：index.html 或目录下唯一的 .html 为入口）
python3 $SKILL/html_media_upload.py ./site --json

# 上传到指定目录
python3 $SKILL/html_media_upload.py 报告.html \
  --target-url "https://lexiangla.com/pages/<目录id>?company_from=xxx" --json

# 改了 HTML 后更新已有条目（不加 --entry-id 会再新建一个同名条目）
python3 $SKILL/html_media_upload.py 报告.html --entry-id <HTML条目id> --json
```

> 目录模式语义已变化：现在整个目录是**一个条目**（ZIP bundle / 拆分），不再把目录下每个 html 各传一个。目录下有多个 `.html` 又没有 `index.html` 时会报错，请直接指定入口 HTML 文件。

---

## 内嵌 base64 媒体怎么提取

很多工具导出的 HTML 把图片、视频直接 base64 塞进文件（`src="data:image/png;base64,..."` 或 `<script id="assets">{"k":"data:video/mp4;base64,..."}</script>` 水合），动辄几十 MB。

只有在 HTML > 20MB 或上传包未通过体积校验时才会提取（`--no-extract-inline` 可禁用）：

- **视频**：无条件提取（后续可单独传乐享视频条目 iframe 嵌入）
- **PDF / Office 附件**：无条件提取（后续单独传乐享文件条目，链接引用）
- **图片**：默认只提取 ≥ 1MB 的（`--inline-min-mb`）；**HTML 提取后仍 > 20MB 时自动逐档降低阈值**（1 → 0.5 → 0.25 → 0.125），**下限 0.125MB**，到下限仍超 20MB 就如实报 `HTML_TOO_LARGE`（再小的多是 icon，拆出来收益低、文件数爆炸）
- 音频、字体等其它类型保持内联不动

```
WorkBuddy方案.html              71.5 MB
WorkBuddy方案_embedded/          ← 自动生成
├── video-01…04.mp4              4 个视频（全部提取）
├── image-01…25.png              25 张图（阈值按需下调，最低 0.125MB）
└── file-01.pdf                  内嵌的 PDF 附件
```

历史实测（75MB 那份 HTML，旧 20MB ZIP 上限时期）：提取 29 个文件后 HTML 71.48MB → 6.8MB；ZIP（HTML+全部资源）49MB → 视频单独上传；剩余 ZIP（HTML+图片）12.56MB → `zip_bundle_split`，**全程不需要 OpenAPI**。新限制（ZIP 200MB）下这类包通常整包直传即可。

细节：
- 文件名按类型编号（`image-NN.*`、`video-NN.*`、`file-NN.*`），同内容只存一份；编号从目录已有最大序号继续，不会覆盖；下次运行只清理自己生成且不再使用的旧文件。
- 提取目录默认 `<HTML 文件名>_embedded/`（`--inline-dir` 可改，但必须在 HTML 所在目录内，保证 ZIP 相对路径成立）。

## 每种资源怎么处理

| 引用 | 常规（整包通过体积校验） | 拆分/素材路径 | 页面效果 |
|---|---|---|---|
| 图片 png/jpg/gif（webp/svg… 先转换） | 留在 ZIP 内，相对路径；**不计入代理资源** | 进「HTML+图片」ZIP；仍超先压缩；再不行走 OpenAPI 素材 `assets/<id>` | ✅ 显示 |
| 音频 mp3/wav/ogg | 留在 ZIP 内 | 留在 ZIP；步骤6 走素材 | ✅ `<audio>` 可播 |
| 视频 mp4/mov/webm… | 留在 ZIP 内，浏览器原生播放 | 传**视频条目** → `<video>` 整块换成纯播放器 iframe | ✅ 页内可播 + 页面内全屏 |
| PDF / Office 文档 | 留在 ZIP 内（**计入代理资源**：合计 ≤20MB） | 传**文件条目** → `<a href>` 改成条目页链接 | ✅ 点击预览/下载 |
| 其它（zip、字体…） | 留在 ZIP 内（字体不计入代理资源，其它计入） | 留在 ZIP；步骤6 若还有非图片本地文件，随 HTML 再打一个 ZIP | — |
| 本地 CSS / JS | 留在 ZIP 内（保留 `<link>`/`<script src>`）；**计入代理资源** | 拆分包保留为文件；步骤6 内联进 HTML | ✅ |
| 外链 / `data:` / `#` | 不动 | 不动 | — |
| 引用了但文件不存在 | 不改，结果 `missing_resources` 列出 | 红框占位「资源缺失」 | 提示 |

除 `<img>` `<audio>` `<video>` `<a>` 外，还识别：`srcset`、`poster`、`style="background:url(...)"`、`<style>` 内 `url()`、`<link rel="icon">`、`<object>`、`<embed>`。

> 代理资源提示：本地 CSS/JS（以及 PDF/Office/JSON 等非媒体文件）受 **20MB 合计 / 20MB 单文件**限制。超过时脚本会优先把 PDF/Office 附件拆成乐享条目、把 CSS/JS 内联进 HTML（内联后计入 HTML 的 20MB）或按 200MB ZIP 重新打包；仍不行会明确报错并建议把大体积 CSS/JS/字体改为外链。

### 视频为什么用 iframe

`<video src>` 需要长期直链，乐享目前给不了（素材库不收视频；视频地址要播放器签名；下载链接 ≤24h 过期；HTML 预览在沙箱域名，脚本不能跨域取签名地址）。所以视频先传成乐享视频条目，再把 `<video>` 换成条目的纯播放器嵌入页：

```html
<iframe src="https://lexiangla.com/pages/<视频条目id>/iframe?ui_page_topbar=0&ui_ai_panel=0&ui_page_footer=0&ui_space_sidebar=0&company_from=…"></iframe>
```

- 原 `<video>` 有内联 `style`（如绝对定位幻灯片）→ 外层 wrapper 原样沿用该 style（不追加边框/背景）。
- 乐享播放器 `.video-container` 有 `min-height:500px`、`padding:0 25px 30px`：小盒子时 iframe 按 500px 高同比例渲染再 `transform: scale()` 缩进盒子，并用负向平移 + wrapper `overflow:hidden` 裁掉白边（这些数值在 `limits.json` → `layout`）。
- **全屏**：乐享预览在沙箱 iframe 里，播放器自带的全屏按钮调浏览器 Fullscreen API 会被上层拒绝（点了没反应）。skill 在播放器全屏按钮的位置盖一个透明点击层（几何取自 `limits.json` → `layout.fullscreen_hit_*`）：点它会把视频容器切到**页面内全屏**（铺满乐享预览区域），展开后点同一位置（播放器右下角全屏箭头）或按 Esc 收起，不加额外浮层按钮，视频不重载、播放不中断；脚本被禁用时这个点击层是视频条目页链接，新窗口打开视频单独看（降级）。会在 HTML 末尾注入一份 `#lx-video-fs-style` / `#lx-video-fs-js`（样式坐标由配置生成）。
- 想改成点击跳转卡片：`--video-embed card`。

---

## 上传后在乐享里的样子

```
目标目录
└── 报告                       ← HTML 条目（.html 或 bundle .zip，条目类型 file）
    ├── 引用资源               ← 只在有视频 / PDF / Office 附件单独上传时出现
    │   ├── demo               （视频条目）
    │   └── 使用说明            （PDF 文件条目）
    └── 图片                   ← 只在步骤6（openapi_assets）出现：图片副本（KB 文件条目，页面不依赖）
        └── image-01           （图片）
```

- 步骤1/2/4a：只有 HTML 条目，没有子目录。
- 步骤4b/5：有视频或附件时才建 `引用资源`（新建时先建临时目录 `〈标题〉·引用资源`，HTML 条目建好后移入改名；失败自动删）。
- 步骤6：再在 HTML 条目下建 `图片` 子目录（默认名，`--image-subdir-name` 可改）存图片副本，同样临时目录建好后移入改名；页面图片走 `assets/<id>` 素材链接，删掉这个子目录不影响显示。
- **不要删**「引用资源」里的视频、附件条目（页面依赖它们）；图片在 ZIP 内或素材链接，不依赖该目录。

---

## 常用参数

| 参数 | 作用 |
|---|---|
| `--dry-run` | 只分析并输出策略/体积，不上传 |
| `--target-url` / `--parent-entry-id` | 上传到哪个目录 |
| `--entry-id` | 原地更新已有 HTML 条目 |
| `--name` | 条目标题（默认取 HTML 文件名；`index.html` 时取所在目录名） |
| `--limits-file` | 阈值配置文件（默认 `config/default/limits.json`，在默认配置之上叠加） |
| `--max-html-mb` | 单个 HTML 上限，默认取配置（20） |
| `--max-zip-mb` | ZIP bundle 上限，默认取配置（200） |
| `--inline-min-mb` | 内嵌图片提取阈值，默认取配置（1；HTML 仍超 20MB 时会自动再降，下限 0.125） |
| `--inline-dir` | 内嵌媒体提取目录（默认 HTML 旁的 `<文件名>_embedded/`，必须在 HTML 同目录内） |
| `--image-subdir-name` | 步骤6 图片副本的子目录名，默认「图片」（挂在 HTML 条目下） |
| `--no-compress-images` | 跳过图片压缩，超限直接进步骤6 |
| `--no-extract-inline` | 不提取内嵌 base64（HTML 超 20MB 通常只能报不支持） |
| `--video-embed card` | 视频改为链接卡片，不页内播放 |
| `--embed-mode public` | 步骤6 素材改用公网 CDN 地址（站外打开场景） |
| `--prune` | 删除「引用资源」/「图片」子目录里已不被当前 HTML 引用的旧条目 |
| `--subdir-name` | 资源目录名（默认「引用资源」） |
| `--force` | 内容没变也强制重传 |
| `--output-html` / `--in-place` | 改写后 HTML 写到哪里（默认 `<stem>.lexiang.html`） |
| `--profile` / `--config-file` | 使用别的账号配置（`--profile` 同时叠加 `config/<profile>/limits.json`） |
| `--mcp-base-url` | 临时覆盖 MCP 地址 |
| `--no-incremental` | 不读写 manifest（不查幂等、不记录状态） |
| `--manifest-path` | manifest 路径（默认取配置：`manifests/html-media-import.json`） |
| `--json` | 只输出 JSON |
| `--no-archive` | 已废弃（不再为图片/音频建目录副本），保留兼容 |

完整列表：`python3 $SKILL/html_media_upload.py --help`

---

## 几个设计约定

- **默认零 OpenAPI**：只有步骤6 才需要 OpenAPI，且缺凭证时在真正上传任何内容前就失败。
- **ZIP 必含 `index.html`**：bundle 上传用 `name=<标题>.zip` + `extension=html` 走乐享解包管道（用 `.html` 名会绕过解包、预览坏）。
- **不改源文件**：改写结果另存 `<stem>.lexiang.html`；目录模式跳过 `*.lexiang.html`、隐藏文件、`*_embedded/`。
- **阈值与代码分离**：所有数值在 `config/default/limits.json`，`scripts/limits.py` 只负责加载与校验；改配置无需改代码。
- **幂等**：HTML+资源+选项+全部阈值/layout hash 未变且条目还在 → `skipped`；改写逻辑升级时通过 `pipeline_version`（当前 `v7-html20-zip200`）让旧记录自动重跑一次；改 `limits.json` 也会让 hash 变化并重传一次；条目被删会自动重传。
- **视频/附件条目按 sha 复用**：带 `--entry-id` 更新时未变化的视频/附件条目复用，不重复上传。
- **旧条目只在 `stale_entries` 列出**，加 `--prune` 才删。

## 已知限制

- 单个 HTML 经剥离后仍 >20MB：直接报不支持，不会强行上传。
- 服务端代理资源（CSS/JS/PDF/Office/JSON 等非媒体文件）单文件与合计均 ≤20MB（默认配置）；超限报错并提示改为外链/拆分 HTML。
- 图片压缩只做**同格式**降质量/缩尺寸（sips 优先、ffmpeg 兜底）；png 不转 jpg（避免改扩展名破坏 CSS 引用）；两个工具都没有时跳过压缩进步骤6。
- 资源在 HTML 所在目录之外（`../xxx`）无法保持相对路径打进 ZIP，会报错提示移到同目录。
- 视频嵌入页在很宽窗口右侧仍有「知识点/文稿」面板（默认最大 800px 时只显示播放器）；页面内全屏是铺满预览区域，不是浏览器级全屏。
- 步骤6 素材仅支持 png/jpg/jpeg/gif 与 mp3/wav/ogg，其它格式依赖 sips/ffmpeg 转换。
- 乐享视频/音频条目状态可能显示 `failed / video_content_empty`（AI 没识别到语音），**不影响播放**。

## 常见问题

**上传后图片裂了？**
先看 `upload_strategy`：`zip_bundle*` 说明图片在 ZIP 里，检查是不是把 ZIP 内资源删了/改名；`openapi_assets` 说明走了素材，检查 OpenAPI 凭证企业是否与 `company_from` 一致、AppKey 有「素材管理」权限。素材上传遇单图超限会自动压缩重试一次。

**提示代理资源超限？**
包里非音视频/图片/字体的文件（CSS / JS / PDF / Office / JSON…）单文件或合计超过 `proxied_max_file_mb` / `proxied_max_total_mb`（默认 20MB / 20MB）。常见处理：把大体积 CSS/JS 外链化、把 PDF/Office 附件交给脚本拆成乐享文件条目，或拆分 HTML；如果只是 `limits.json` 落后于后台，更新配置即可。

**视频播放时点全屏图标没反应 / 想全屏看？**
乐享预览在沙箱 iframe 里，播放器原生全屏被上层权限策略拦了。skill 已在播放器右下角全屏图标位置盖了透明点击层：点一下切「页面内全屏」（铺满乐享预览区域），再点同一位置（或按 `Esc`）收起；不加额外浮层按钮，视频不重载、播放不中断。需要浏览器级全屏时可单独打开视频条目页。若脚本被禁用，点击层会作为链接新窗口打开视频条目页。

**提示 `HTML_TOO_LARGE`？**
按 `error` 里的具体原因：单个 HTML 经剥离后仍 >20MB（多半是超大内联文本/脚本或太多无法再拆的内容），或剩余代理资源超限。拆分 HTML、精简内联内容或把大资源改外链后再传。

**提示 `OPENAPI_REQUIRED`？**
图片无法继续打包（超出当前限制）需要 OpenAPI 素材；按提示填 `openapi_app_key / openapi_app_secret / openapi_staff_id` 后重试。

**乐享里出现两个同名条目？**
更新没加 `--entry-id`。删掉多余的那个，以后更新都带上。

**提示 401 / 凭证过期？**
到 https://lexiangla.com/ai/claw 重新获取 `mcp_token`。

---

## 版本要点

- **0.6.0**：按乐享后台 2026-12 新限制更新默认阈值（单 HTML 20MB、ZIP 200MB、解压后 1GB、服务端代理资源单文件/合计 20MB）；所有阈值与布局参数抽到 `config/default/limits.json`，新增 `scripts/limits.py` 加载器（支持 `config/<profile>/limits.json` 与 `--limits-file` 覆盖），代码与配置分离；`_fit_check()` 统一校验四类限制；hash 纳入全部阈值与 layout；`pipeline_version` 升到 `v7-html20-zip200`。
- **0.5.1**：去掉页面内全屏时右上角「退出全屏」浮层，改为再点播放器右下角全屏箭头收起（与现网播放器交互一致）；`PIPELINE_VERSION` 升到 `v6-video-fullscreen`。
- **0.5.0**：视频 iframe 增加页面内全屏（透明点击层铺满预览视口，Esc 或再点全屏箭头收起，无 JS 时新窗口打开视频条目页）。
- **0.4.1**：内嵌图片阈值自适应下限由 0.25MB 降到 0.125MB（75MB deck 可默认走 `zip_bundle_split`）。
- **0.4.0**：默认纯 MCP 的体积自适应策略（直传 HTML / ZIP bundle / 拆分视频附件 / 压缩图片 / 最后才 OpenAPI 素材）；目录模式=一个条目；`openapi_assets` 图片副本存子目录「图片」。

---

## 目录结构

```
upload-html-assets-to-lexiang/
├── README.md                    # 本文档（给人看）
├── SKILL.md                     # 给 AI 看的使用说明
├── scripts/
│   ├── html_media_upload.py     # 入口：策略决策 / 打包 / 压缩 / 上传 / manifest
│   ├── html_refs.py             # HTML 解析、内嵌媒体提取、改写（不联网）
│   ├── lexiang_client.py        # 乐享接口：配置、MCP、素材上传、文件和视频上传
│   └── limits.py                # 阈值配置加载（limits.json 分层合并 + 校验）
├── references/
│   └── lexiang-api-notes.md     # 接口实测记录与踩坑
├── config/default/
│   ├── config.example.json      # 凭证模板（复制成 config.json，不入库）
│   └── limits.json              # 阈值配置（入库；改这里调整策略，不用改代码）
└── manifests/                   # 幂等状态（不进仓库）
```

## 修改后自检

```bash
cd ~/.workbuddy/skills/upload-html-assets-to-lexiang/scripts
python3 -m py_compile *.py && rm -rf __pycache__
python3 html_media_upload.py <测试.html> --dry-run --json
python3 html_media_upload.py <测试目录> --dry-run --json
```

真实上传后在浏览器检查：图片显示、视频 iframe 可播且点右下角全屏图标能铺满预览区/再点收起、附件链接可跳转；只有存在视频/附件单独上传时「引用资源」目录才出现；`openapi_assets` 时 HTML 条目下有「图片」子目录、页面图片走 `assets/<id>`。
