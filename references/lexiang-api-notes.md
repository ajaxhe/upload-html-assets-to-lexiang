# 乐享接口实测笔记（company_from=e6c565… / 个人知识库）

`upload-html-assets-to-lexiang` 依赖的实测结论。环境：MCP `https://mcp.lexiang-app.com/mcp?preset=all`（`lxmcp_` token）；
OpenAPI `https://lxapi.lexiangla.com`（AppKey 来自 `~/.lexiang/openapi.json`，`staff_id=LX001`）。最后核验：2026-12-14。

## 1. HTML 预览的运行环境

- 上传的单文件 HTML 在条目页里以 iframe 渲染，真实地址是 `https://<hash>.html-sandbox.lexiang-app.com/t/<jwt>`（与 `lexiangla.com` **不同源**）。
- 页内脚本 `fetch('https://lexiangla.com/api/…', {credentials:'include'})` → `TypeError: Failed to fetch`（跨域被拦）。**不能在 HTML 里运行时取视频签名直链。**
- 但沙箱里请求 `lexiangla.com` 的 `<img>/<audio>/<iframe>` 会带登录态，能正常加载。

| 写法 | 结果 |
|---|---|
| `<img src="https://lexiangla.com/assets/<asset_id>">` / 素材 `public_url` | ✅ 显示 |
| `<img src="https://lexiangla.com/pages/<entry_id>">` | ❌ 裂图（返回整页 HTML） |
| `<audio src="https://lexiangla.com/assets/<asset_id>">` / `public_url` | ✅ 可播 |
| `<a href="https://lexiangla.com/pages/<entry_id>">` | ✅ 跳转 |
| `<iframe src="https://lexiangla.com/pages/<视频条目id>?company_from=…">` | ✅ 可播，但显示完整条目页（标题栏、AI 侧栏） |
| `<iframe src="https://lexiangla.com/pages/<视频条目id>/iframe?ui_page_topbar=0&ui_ai_panel=0&ui_page_footer=0&ui_space_sidebar=0&company_from=…">` | ✅ **采用**：乐享嵌入专用页（来自乐享同事林书径），去掉顶栏/页脚/空间侧栏；800px 宽、16:10 时只剩播放器并可播。窗口很宽时右侧仍会出现「知识点/文稿」面板。条目已删除时显示「页面不存在」 |

## 2. 素材接口（图片 / 音频）

`POST {api_base}/cgi-bin/v1/assets`，`Authorization: Bearer <access_token>` + `x-staff-id`，multipart：`type`（image|audio）、`file`、`is_public`（1 返回 `public_url`）。
返回 `{asset_id, url: "https://lexiangla.com/assets/<asset_id>", public_url}`。
- image：png/jpg/gif ✅，webp ❌（先 `sips -s format png` 转）；audio：mp3/wav/ogg。
- 视频不支持（`type=video` 报「选定的 type 是无效的」）。
- token：`POST /cgi-bin/token`（client_credentials），7200s；过期 401 需重换。
- `asset_id` ≠ `file_id`，`/assets/<file_id>` 返回「资源不存在」。

## 3. KB 文件上传的两条通道（重点）

`file_apply_upload(parent_entry_id, name, size, mime_type, extension, upload_type=PRE_SIGNED_URL)` 按 MIME 分流：

| MIME | 返回 | PUT 方式 | 生成的条目 |
|---|---|---|---|
| 文档/图片/html… | `data.session`（`session_id` + `objects[0].upload_url`） | 直接 PUT 预签名 URL（只带 `Content-Type`） | `entry_type=file` |
| `video/*`、`audio/*` | `data.client_upload_session`（`filesystem=vod`、`session_id`、`object{key,upload_url,headers,auth{Authorization,XCosSecurityToken}}`、`options{bucket,region}`） | **PUT `upload_url` 时必须带 `x-cos-security-token: <auth.XCosSecurityToken>`**（临时密钥），否则 403 `InvalidAccessKeyId`；备选：PUT `https://<bucket>.cos.<region>.myqcloud.com/<key>` + `Authorization` + `x-cos-security-token` | `entry_type=video` / `audio`，乐享原生播放器 |

之后统一 `file_commit_upload(session_id)`。原地更新：`file_id=<条目 target_id>` + `parent_entry_id=<该条目自己的 entry_id>`。

⚠️ 旧版踩坑（已废弃）：误以为 VOD 通道不可用，把 mp4/mp3 伪装成 `application/zip + extension=zip` 上传 → 条目 `extension=pkg`、`status=failed / extension_not_support`，**乐享里无法预览播放**。根因只是 PUT 少了 `x-cos-security-token`。

条目 status 不等于能否播放：VOD 视频/音频条目常为 `failed / video_content_empty`（侧栏显示「AI未能识别到语音内容」），GIF 文件条目为 `failed / extension_not_support`，**实测都能正常播放/预览**。

OpenAPI 版 `POST /cgi-bin/v1/kb/files/upload-params`（`media_type=video`）返回同构的 VOD 凭证，同样要带 token 头；但 `POST /kb/entries?state=` 需要 AppKey 身份对目标知识库有权限（个人知识库报「无资源所在知识库权限」），所以本 skill 统一走 MCP。

## 4. 条目 / 目录操作

- `entry_create_entry(entry_type=folder, parent_entry_id=<file 条目>)` ✅：file 条目下可建子目录。
- `entry_move_entry(entry_id, parent_id)` ✅（参数名是 `parent_id`）；`entry_rename_entry(entry_id, name)` ✅。
- `entry_delete_entry(entry_id)` ✅，删目录连同子条目。
- `entry_list_children(parent_id, limit, page_token)` → `entries` + `next_page_token`。
- `file_download_file` 的签名直链最长 24h，不能写进 HTML 做长期引用。

## 5. 对照：ZIP bundle（upload-html-to-lexiang）

2026-12-14 复测 bundle 管道已恢复（此前报 50090009）：`<标题>.zip` + `extension=html` 上传后条目 `extension=html`，预览时服务端托管 zip 内资源，`<video>/<audio>` 原生可播、相对路径 `<a href>` 也可用；`file_download_file` 下载回来仍是原 zip。限制为单 HTML 20MB / ZIP 200MB / 解压后 1GB / 服务端代理资源 20MB（见第 9 节），且资源不会成为可检索的乐享条目——这正是本 skill 的适用场景。

## 6. 其它

- MCP 客户端保留网关兜底：业务工具返回 `tool is not allowed`（未带 `preset=all`）时改走 `call_tool`；元工具不能经 `call_tool` 转发。
- 含 `os.system` 等敏感片段的正文可能被 WAF 拦截（沿用 upload-html-to-lexiang 经验）。

## 7. 大 HTML：内嵌 base64 媒体（2026-12-15）

- WBP 导出的演示 deck 会把素材全塞进 `<script id="assets" type="application/json">{key: "data:image/png;base64,…"}</script>`（145 个键，69.7 MB），页面里 `<img data-asset>`/`<video data-asset data-poster>` 不带 src，
  由水合脚本 `el.src = ASSETS[el.dataset.asset]` 填。另有 3 处直接写在 `src=`/`poster=` 里的 base64。
- 处理办法：按 `data:(mime);base64,` 全文扫描 → 只挑 ≥1MB 的图片/视频解码落盘（小图、音频保持内联，否则会拆出上百个碎文件）→ 原文替换成相对路径；`data-asset` 有键但缺 src 的元素补上 src/poster（键值表取自同一段 JSON）。
  实测 74.95 MB → 2.44 MB，135 张图 + 4 个视频（39 MB）。
- 这类 deck 还会引用 `/page/page_comm/inject.js`（服务器绝对路径，本地没有）：**不能当本地资源**，否则会被替换成「资源缺失」注释而删掉 script 标签。根路径一律按外链保留。
- 补齐 src 后，`<video>` 会被正常识别并按 iframe 方案改写；原 `width`/`height` 属性用来决定 iframe 的 aspect-ratio。
- **iframe 不要加 `loading="lazy"`**：deck 常给 `.slide` 套 `transform: translate(-50%,-50%) scale(var(--scale))`，惰性 iframe 在这种容器里可能永远不加载。
- 嵌入页参数实测（2026-12-15，视频条目）：`ui_page_topbar=0`/`ui_page_footer=0`/`ui_space_sidebar=0` 生效；**`ui_ai_panel=0` 不生效**，另试 `ui_right_panel`/`ui_ai_sidebar`/`ui_transcript_panel`/`ui_panel` 也都无效。窄 iframe（约 ≤ 800px）里面板会自动收起，所以嵌入场景影响不大，直接开宽窗口才会看到「知识点/文稿」。
- 这次 4 个视频条目 `status=finished`（此前样例是 `failed/video_content_empty`），嵌入页里点播放正常（0:10/1:12）。再次说明 status 不等于能否播放。

## 8. 视频嵌入页的全屏按钮（2026-12-17）

- 预览沙箱里播放器控制条自带的全屏按钮点了没反应：嵌套 iframe 调 Fullscreen API 被上层权限策略拒绝（我们的 iframe 已带 `allow="autoplay; fullscreen; picture-in-picture" allowfullscreen` 也没用），且跨域无法改播放器 DOM 隐藏它。
- 可行方案（0.5.0）：在 iframe 右下角原全屏按钮位置盖一个透明 `<a class="lx-video-fs-hit">`（小盒子按内容缩放比例算尺寸/贴 wrapper 右下角；大盒子 iframe 铺满时让出 `.video-container` 的 `right:25px;bottom:30px;width:44px;height:48px`）。
  点击（JS 捕获）给 wrapper 加 `.lx-video-expanded`：`position:fixed; inset:0; width:100vw; height:100vh; z-index:2147483647` 铺满预览视口，iframe 重置 `transform:none; width:100%; height:100%`；展开后点击层 CSS 改为 `right:25px; bottom:30px; width:44px; height:48px`（盖住播放器右下角全屏箭头原位），再点一次收起（Esc 也可），不额外加浮层按钮（与现网播放器交互一致）；只改 CSS 类不重载 iframe，播放不中断。
- 实测（2026-12-17，乐享预览）：内联 `<script>` 正常执行；`position:fixed` 能正常铺满预览区域（当前导出 deck 的 `.slide` 是 `position:relative; overflow:clip` 但无 transform，fixed 不受 overflow 裁剪）；展开后视频铺满预览区且不出现右侧「知识点/文稿」面板（预览区宽度约 900–1100px）。无 JS 时点击层就是视频条目页链接（`target="_blank"`）作为降级。

## 9. 后台 HTML 上传限制调整（2026-12-21）+ 阈值配置化

- 林书径（frankslin）在企业微信同步的乐享后台新限制原文：
  「统一调整 HTML 上传大小限制: 单 HTML 文件 20MB，HTML ZIP 200MB、解压后总量 1GB、服务端代理资源单文件上限和合计上限均为 20MB（除去音视频、图片、字体等直接 302 到 COS 剩余的文件总大小）」。
- 含义拆解：
  - 单 HTML 文件 ≤ 20MB（原 10MB）；
  - HTML ZIP bundle ≤ 200MB（原 20MB）；
  - ZIP 解压后总量 ≤ 1GB；
  - 「服务端代理资源」= bundle 里**除音视频、图片、字体（这些 302 到 COS）之外**的剩余文件（CSS/JS/PDF/Office/JSON/其它），**单文件 ≤ 20MB 且合计 ≤ 20MB**。HTML 本身按单 HTML 规则单独限制。
- 对本 skill 的影响：旧的 20MB ZIP 上限不再是最紧的约束，图片/视频通常都能留在 ZIP 里直传；新的约束主要在非媒体文件合计（代理资源）上。
  `Uploader._fit_check()` 统一校验四项（HTML / ZIP / 解压总量 / 代理资源单文件与合计），steps 里写明未通过原因。
  步骤5 压缩图片只对 ZIP/解压总量超限有效，若超限项是代理资源则跳过压缩直接进步骤6；步骤6 还会预估素材化后剩余的本地非媒体资源能否通过代理资源校验。
- 配置化（0.6.0）：
  - 所有阈值/布局参数放 `config/default/limits.json`（入库，权威数据源）；`scripts/limits.py` 负责分层合并（内置兜底 → default → `config/<profile>/limits.json` → `--limits-file`）、类型校验、未知字段提示；
  - `html_refs.py` 的 iframe 布局与全屏点击层几何（`_LAYOUT`，`configure_layout()`）也改由 `limits.json` 的 `layout` 节注入，`#lx-video-fs-style` 里的 `25px/30px/44px/48px` 由配置生成；
  - `compute_hash` 纳入全部阈值与 `layout`，`pipeline_version` 升为 `v7-html20-zip200`；输出记录新增 `limits` 摘要（含 sources）；
  - `--max-html-mb` / `--max-zip-mb` / `--inline-min-mb` 默认改为 None，未显式传时取配置值；help 文本里的默认值也从配置读取。
