# upload-html-assets-to-lexiang

把**引用了本地图片、音频、视频、附件的 HTML** 上传到乐享知识库：上传后是一个可以直接预览的 HTML 条目，页面里的图片能显示，音频、视频能播放，附件能点开。

> 版本 0.3.0 · 适用于乐享公有云（`lexiangla.com`）

---

## 它解决什么问题

一个 HTML 往往这样引用本地资源：

```html
<img src="assets/cover.png">
<audio src="assets/bgm.mp3"></audio>
<video><source src="assets/demo.mp4"></video>
<a href="assets/使用说明.pdf">使用说明</a>
```

只上传这个 HTML，相对路径在乐享里都找不到。打成 ZIP 包上传又有 **20MB 上限**，视频稍大一点就超了。

本 skill 的做法是**不打包**，分三步：

1. **资源先进乐享**：每个本地文件都上传到乐享。
2. **改写 HTML**：把引用的本地路径替换成对应的乐享地址。
3. **上传单个 HTML**：改写后的 HTML 以单文件形式上传，可直接预览。

## 该用哪个 skill

| 你的情况 | 推荐 |
|---|---|
| HTML 不引用任何本地文件 | `upload-html-to-lexiang`（直传；用本 skill 也行） |
| 有本地资源，总大小 ≤ 20MB，只想原样展示 | `upload-html-to-lexiang`（ZIP 打包，视频是浏览器原生播放器） |
| **总大小 > 20MB**（通常是有视频），或者希望资源作为乐享条目沉淀，可以单独搜索、下载 | **本 skill** |

---

## 快速开始

### 1. 配置凭证（只需一次）

```bash
cd ~/.workbuddy/skills/upload-html-assets-to-lexiang
cp config/default/config.example.json config/default/config.json
chmod 600 config/default/config.json
```

编辑 `config/default/config.json`：

| 字段 | 说明 | 从哪里拿 |
|---|---|---|
| `mcp_token` | 乐享 MCP 凭证（`lxmcp_` 开头） | https://lexiangla.com/ai/claw |
| `company_from` | 企业标识 | 同上 |
| `target_space_id` | 默认上传到哪个知识库（根目录） | 知识库链接 `/spaces/<id>` |
| `target_entry_id` | 可选：默认上传到哪个目录 | 目录链接 `/pages/<id>` |
| `openapi_app_key` / `openapi_app_secret` / `openapi_staff_id` | 上传图片、音频素材用，需要「素材管理」权限 | 乐享管理后台 → 开发 → 接口凭证管理 |

> 省事的办法：这些字段缺失时会自动从两个地方读取——`~/.lexiang/openapi.json`（必须是同一个企业）和 `upload-html-to-lexiang` 的配置。配置文件已加入 `.gitignore`，不会进仓库。

### 2. 先预检（不上传）

```bash
SKILL=~/.workbuddy/skills/upload-html-assets-to-lexiang/scripts
python3 $SKILL/html_media_upload.py 报告.html --dry-run --json
```

结果会列出每个引用的类型（`kind`）和处理方式（`action`）。不存在的文件会标成 `missing`。

### 3. 上传

```bash
# 上传到配置里的默认位置
python3 $SKILL/html_media_upload.py 报告.html --json

# 上传到指定目录
python3 $SKILL/html_media_upload.py 报告.html \
  --target-url "https://lexiangla.com/pages/<目录id>?company_from=xxx" --json

# 改了 HTML 后，更新已有条目（不加 --entry-id 会再新建一个同名条目）
python3 $SKILL/html_media_upload.py 报告.html --entry-id <HTML条目id> --json

# 批量上传一个目录下的所有 .html
python3 $SKILL/html_media_upload.py ./html目录 --parent-entry-id <目录id> --json
```

成功后结果里的 `page_url` 就是乐享里的页面地址。

---

## 内嵌 base64 的大文件

很多工具导出的 HTML 会把图片、视频直接以 base64 塞进文件里（`src="data:image/png;base64,..."`，或者塞在一段 `<script id="assets">{"key":"data:video/mp4;base64,..."}</script>` 里，页面加载时再用脚本填进 `src`）。这种文件动辄几十 MB，直接上传又慢又容易失败。

本 skill 只把**大块头**拿出来：**图片和视频，单个不小于 1 MB**（`--inline-min-mb` 可调）。音频、其它格式、以及 1 MB 以下的文件保持内联，不动。

```
WorkBuddy方案.html                      74.9 MB
WorkBuddy方案_embedded/                 ← 自动生成，提取出来的大文件
├── video-01.mp4 … video-04.mp4         4 个视频，38 MB
└── image-01.png image-02.png           2 张超过 1 MB 的图
```

- 提取后 HTML 74.9 MB → 16.9 MB（剩下的都是 1 MB 以下的小图，留在文件里），页面里的引用换成本地文件名，随后走正常流程上传到乐享。
- 文件名按类型编号（`image-01.png`、`video-01.mp4`），内容相同的重复引用只存一份；下次运行会清掉上次提取、这次不再用的文件。
- 想再瘦一点就调低阈值，例如 `--inline-min-mb 0.3`（300 KB 以上的图也会被拆出来，文件数会明显变多）。
- 不需要这个行为时加 `--no-extract-inline`。
- 上传后如果 HTML 仍超过 10 MB（`--max-html-mb`），结果里会给出体积告警。

> 内嵌 base64 的图片、视频都是从提取出来的文件上传的，本地已经有原文件，所以这类页面可以配合 `--no-archive` 使用：「引用资源」目录里不再重复放副本。

## 每种资源怎么处理

| 本地引用 | 传到乐享哪里 | HTML 里改成 | 页面效果 |
|---|---|---|---|
| 图片（png / jpg / gif；webp、svg 等会先转 png） | 乐享素材库 | `lexiangla.com/assets/<素材id>` | 正常显示 |
| 音频（mp3 / wav / ogg；m4a 等会先转 mp3） | 乐享素材库 | 同上 | `<audio>` 可播放 |
| 视频（mp4 / mov / webm …） | 乐享**视频条目** | 乐享的纯播放器嵌入页（iframe） | 页面内直接播放 |
| 附件（pdf / zip / docx …） | 乐享文件条目 | 条目页链接 | 点击打开预览或下载 |
| 本地 CSS / JS | — | 直接写进 HTML | 样式、脚本照常生效 |
| 外部链接、`data:`、页内锚点 `#` | — | 不改 | — |
| 引用了但文件不存在 | — | 红框提示「资源缺失」 | 结果里会列出 |

除了 `<img>`、`<audio>`、`<video>`、`<a>`，下列写法里的本地引用也会处理：`srcset`、`poster`、`style="background:url(...)"`、`<style>` 里的 `url()`、`<link rel="icon">`、`<object>`、`<embed>`。

### 视频为什么用 iframe

`<video src>` 需要一个长期有效的视频直链，乐享目前给不了：素材库不收视频；视频文件地址必须经播放器签名才能访问；下载链接最多 24 小时就过期。另外，乐享的 HTML 预览运行在独立的沙箱域名里，页面脚本也没法跨域去要签名地址。

所以视频会先上传成乐享的视频条目，再把 HTML 里的 `<video>` 换成这个条目的**纯播放器嵌入页**：

```html
<iframe src="https://lexiangla.com/pages/<视频条目id>/iframe?ui_page_topbar=0&ui_ai_panel=0&ui_page_footer=0&ui_space_sidebar=0&company_from=…"></iframe>
```

播放器由乐享自己签名，观看者处于登录状态就能在页面里直接播放。如果想改成点击跳转的链接卡片，加 `--video-embed card`。

> 原 `<video>` 带内联 `style`（例如绝对定位 `position:absolute; left/top/width/height`，wbp 导出的幻灯片就是这种写法）时，外层 wrapper 原样沿用这段 style（不追加边框/背景），保证播放器落在原来的位置。另外乐享播放器 `.video-container` 有 `min-height:500px`，iframe 直接给得又小又矮时布局会被裁掉（播放/暂停控制条看不到）：所以盒子小于 500px 高（或 <480px 宽）时，iframe 内部先按 500px 高、与盒子同比例的安全尺寸（宽上限 900px，避免右侧出现知识点面板）渲染，再用 `transform: scale()` 等比缩进原盒子，同时把 `.video-container` 的 `padding:0 25px 30px` 白边用负向平移 + wrapper `overflow:hidden` 裁到盒子外，让视频画面铺满原盒子。

---

## 上传后在乐享里的样子

```
目标目录
└── 报告                 ← HTML 条目，点开就是预览页
    └── 引用资源          ← 所有引用的文件平铺在这里，不分子目录
        ├── demo         （视频）
        ├── cover        （图片）
        ├── bgm          （音频）
        └── 使用说明      （PDF）
```

**哪些可以删，哪些不能删**

| 「引用资源」里的条目 | 删了之后 |
|---|---|
| 图片、音频 | 不影响页面：页面用的是素材库里的地址，这里只是一份副本 |
| **视频、附件** | **页面里的视频播放器、附件链接都会失效** |

不想保留图片、音频副本，可以加 `--no-archive`。

---

## 常用参数

| 参数 | 作用 |
|---|---|
| `--dry-run` | 只分析、不上传 |
| `--target-url` / `--parent-entry-id` | 上传到哪个目录 |
| `--entry-id` | 原地更新已有的 HTML 条目 |
| `--name` | 条目标题（默认取 HTML 文件名，不含扩展名） |
| `--video-embed card` | 视频改成链接卡片，不在页面里内嵌播放 |
| `--embed-mode public` | 图片、音频改用公网 CDN 地址（HTML 要在乐享以外的地方打开时用） |
| `--no-archive` | 图片、音频不在「引用资源」目录留副本 |
| `--prune` | 删除「引用资源」里已不再被引用的旧条目 |
| `--subdir-name` | 资源目录改名（默认「引用资源」） |
| `--force` | 内容没变也强制重传 |
| `--output-html` / `--in-place` | 改写后的 HTML 写到哪里（默认源文件旁边的 `<文件名>.lexiang.html`） |
| `--profile` / `--config-file` | 使用别的账号配置 |
| `--json` | 只输出 JSON，方便被脚本或 AI 调用 |

完整列表：`python3 $SKILL/html_media_upload.py --help`

---

## 几个设计约定

- **内嵌媒体只提取一次**：`<文件名>_embedded/` 里的文件按内容去重，重复引用只存一份。
- **不改你的源文件**：改写结果另存为 `<文件名>.lexiang.html`。批量模式会自动跳过这类文件。
- **重复运行不会重复上传**：HTML 和资源都没变时直接跳过（`skipped`）；同一张图片全局只传一次。如果条目在乐享里被删了，下次运行会自动重新上传。
- **更新时复用旧资源**：带 `--entry-id` 更新时，没有变化的资源条目会直接复用，不会重复生成。
- **旧条目不会被悄悄删掉**：「引用资源」里不再被引用的条目只会在结果的 `stale_entries` 里列出，加 `--prune` 才会删除。

## 已知限制

- 视频嵌入页在很宽的窗口里，右侧仍会出现「知识点 / 文稿」面板；按默认宽度（最多 800px）嵌入时只显示播放器。
- 观看者必须登录乐享；把 `.lexiang.html` 拿到乐享以外的地方打开时，视频和图片都看不到。这种场景用 `--video-embed card --embed-mode public`。
- 非常用格式的图片、音频需要本机有 `sips`（macOS 自带）或 `ffmpeg` 来转换。
- 乐享里视频、音频条目的状态可能显示「失败（video_content_empty）」：那是 AI 没识别出语音内容，**不影响播放**。

## 常见问题

**上传后图片裂了？**
检查 `config.json` 里 OpenAPI 凭证的企业是否和 `company_from` 一致，以及这个 AppKey 有没有「素材管理」权限。

**乐享里出现了两个同名条目？**
更新时没有加 `--entry-id`。删掉多余的那个，以后更新都带上 `--entry-id`。

**视频嵌入的地方显示「页面不存在」？**
「引用资源」里的视频条目被删了。用 `--entry-id ... --force` 重新上传一次即可。

**上传时提示 HTML 太大 / 传得很慢？**
说明里面内嵌了 base64 媒体。确认没有加 `--no-extract-inline`，正常会自动提取到 `<文件名>_embedded/`。

**提示 401 / 凭证过期？**
到 https://lexiangla.com/ai/claw 重新获取 `mcp_token`，填回配置文件。

---

## 目录结构

```
upload-html-assets-to-lexiang/
├── README.md                    # 本文档（给人看）
├── SKILL.md                     # 给 AI 看的使用说明
├── scripts/
│   ├── html_media_upload.py     # 入口：命令行参数、上传流程、目录整理、幂等记录
│   ├── html_refs.py             # HTML 解析与改写（不联网，可单独测试）
│   └── lexiang_client.py        # 乐享接口：配置、MCP、素材上传、文件和视频上传
├── references/
│   └── lexiang-api-notes.md     # 接口实测记录与踩坑
├── config/default/
│   └── config.example.json      # 配置模板（真正的 config.json 不进仓库）
└── manifests/                   # 上传记录（不进仓库）
```

## 修改后自检

```bash
cd ~/.workbuddy/skills/upload-html-assets-to-lexiang/scripts
python3 -m py_compile *.py && rm -rf __pycache__
python3 html_media_upload.py <测试.html> --dry-run --json
```

上传真实页面后在浏览器里检查五件事：图片能显示、音频能播放、视频能播放、附件链接能打开、「引用资源」目录只有一个。
