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

2026-12-14 复测 bundle 管道已恢复（此前报 50090009）：`<标题>.zip` + `extension=html` 上传后条目 `extension=html`，预览时服务端托管 zip 内资源，`<video>/<audio>` 原生可播、相对路径 `<a href>` 也可用；`file_download_file` 下载回来仍是原 zip。限制是 20MB，且资源不会成为可检索的乐享条目——这正是本 skill 的适用场景。

## 6. 其它

- MCP 客户端保留网关兜底：业务工具返回 `tool is not allowed`（未带 `preset=all`）时改走 `call_tool`；元工具不能经 `call_tool` 转发。
- 含 `os.system` 等敏感片段的正文可能被 WAF 拦截（沿用 upload-html-to-lexiang 经验）。
