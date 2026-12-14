# 乐享接口实测笔记（2026-12-14，company_from=e6c565… / 个人知识库）

本文件记录 `upload-html-assets-to-lexiang` 设计所依赖的全部实测结论，供后续维护/排查时直接引用。
环境：MCP `https://mcp.lexiang-app.com/mcp?preset=all`（token 来自 `config/default/config.json`，同 `upload-html-to-lexiang`）；
OpenAPI `https://lxapi.lexiangla.com`（AppKey 来自 `~/.lexiang/openapi.json`，`staff_id=LX001`，与 MCP 同公司）。

## 1. 核心结论：HTML 预览里怎么「内嵌」乐享里的媒体

测试方法：上传单文件 HTML（`file_apply_upload` 三步，`mime_type=text/html`、`name=<标题>.html`、`extension=html`），
在已登录的 Chrome 打开 `/pages/<entry_id>?company_from=e6c565…` 截图核验。

| 写法 | 结果 |
|---|---|
| `<img src="https://image-pub.lexiang-asset.com/...png">`（素材 public_url） | ✅ 显示 |
| `<img src="https://lexiangla.com/assets/<asset_id>">`（素材内部地址） | ✅ 显示（HTML 预览与乐享同源，带登录态） |
| `<img src="https://lexiangla.com/pages/<entry_id>?company_from=…">`（文件条目页） | ❌ 裂图（返回的是整页 HTML） |
| `<a href="https://lexiangla.com/pages/<entry_id>">` | ✅ 正常跳转 |
| `<audio controls src="https://lexiangla.com/assets/<asset_id>">` | ✅ 播放器加载 |
| `<audio controls src="https://file-pub.lexiang-asset.com/...mp3">`（public_url） | ✅ 播放器加载 |

因此：**内嵌媒体只能走素材（assets）链接；KB 文件条目链接只适合做 `<a href>`/卡片跳转。**

## 2. 素材上传接口（OpenAPI，支持图片/音频，不支持视频）

`POST {api_base}/cgi-bin/v1/assets`，`Authorization: Bearer <access_token>` + `x-staff-id`，`multipart/form-data`：
- 字段：`type`（`image` | `audio`）、`file`、`is_public`（1 返回 `public_url`）
- 返回：`{asset_id, url:"https://lexiangla.com/assets/<asset_id>", public_url:"https://image-pub…|https://file-pub…"}`

实测格式（200 成功 / 400 失败）：
- image：`png` ✅、`jpg` ✅、`gif` ✅、`webp` ❌（`file 图片格式不正确`）
- audio：`mp3` ✅；接口报错信息列出允许：`mp3, wav, ogg`
- 视频（mp4）无论 `type=video` / `file` 均 ❌：`选定的 type 是无效的` + `文件必须是以下类型: mp3, wav, ogg`
- `public_url` 用 curl 直接 GET 为 200（无 referer 校验失败的情况），官方文档仍声明「公网地址有防盗链，不得直接用于非乐享站点下展示」。
- webp/svg → png：本机 `sips -s format png in --out out.png` 实测可用；其它环境可用 ffmpeg。
- token：`POST /cgi-bin/token`（`grant_type=client_credentials`，app_key/app_secret），7200s 有效；缓存文件过期后必须重新换取，否则 401 `无效的access_token`。

## 3. 视频为什么只能降级

1. MCP `file_apply_upload`（`mime_type=video/mp4`）返回的不是 `session` 而是 `client_upload_session`（`filesystem=vod`，带 `object.auth{Authorization, XCosSecurityToken}`）；
   PUT 到 `upload_url` 恒 403 `InvalidAccessKeyId`（带不带 auth 头都一样，OpenAPI `upload-params(media_type=video)` 同样 403）→ 当前租户 VOD 直传凭证不可用。
2. 官方 OpenAPI「视频分片上传」链路（`/cgi-bin/v1/videos/upload-signature` → `vod2.qcloud.com ApplyUploadUGC` → COS 临时凭证 PUT → `CommitUploadUGC`）实测能打通，
   返回 `https://video.lexiang-asset.com/...mp4`，但直接 GET 返回 403 `need sign info`（必须由乐享播放器签名，无长期直链）。
   `POST /cgi-bin/v1/videos` 可创建视频实体（返回 id），但 `lexiangla.com/videos/<id>` 不是可访问页面（会跳 AI 页），也无法挂进 KB 目录。
3. 结论：视频归档成 KB 条目，HTML 里改写成链接卡片。归档用 `file_apply_upload(mime_type=application/zip, extension=zip, name=<原文件名.mp4>)`
   可建成 `kb_file`（entry.extension=pkg，条目页「暂不支持预览」但可下载）；`mime_type=video/mp4`、`application/octet-stream + .mp4` 都会进 VOD 通道，`extension=zip + octet-stream` PUT 会 403。

## 4. KB 条目/目录相关实测

- `entry_create_entry(entry_type=folder, parent_entry_id=<file 条目 entry_id>)` ✅ 成功：**file 条目下可以建子目录**，侧边栏显示为该条目子级。
- `entry_move_entry(entry_id=<folder>, parent_id=<file 条目 entry_id>)` ✅ 成功（⚠️ 参数名是 `parent_id`，不是 `target_parent_id`，否则报 `parent_id: value is required`）。
- `entry_delete_entry(entry_id=<folder>)` ✅ 成功，删除目录会连同子条目一起删掉（清理测试目录用）。
- `entry_list_children(parent_id, limit, page_token)` 返回 `entries` + `next_page_token`；`entry_create_entry` 的 `entry_type` 仅 `page/folder`（`smartsheet`、`reference` 亦可），文件类必须走上传。
- 上传文件条目（归档普通文件）：`mime_type=image/png` ✅ 走 `session` 建 `kb_file`（extension=image）；`audio/mpeg`、`video/mp4` 会走 `client_upload_session`(VOD)，需回退为上面第 3 条的 `application/zip + extension=zip` 写法（名称保持原名，含原后缀）。
- 新建 HTML 条目流程（raw 单文件）：`file_apply_upload(parent_entry_id, name="<标题>.html", size, mime_type="text/html", extension="html", upload_type="PRE_SIGNED_URL")` → PUT（`Content-Type: text/html`）→ `file_commit_upload(session_id)`；原地更新加 `file_id=<条目 target_id>` 且 `parent_entry_id=<条目自身 entry_id>`。
- `file_download_file(file_id, expire_seconds)` 返回的是签名 COS 直链，**最长有效期被服务端钳到 86400s（24h）**，不能写入 HTML 作为长期引用（官方文档也明确警告）。

## 5. 其它坑

- MCP 客户端仍保留网关兜底：业务工具若返回 `tool is not allowed`（未带 `preset=all` 时）自动改走 `call_tool` 转发；元工具不能经 `call_tool` 调用，所以只在被拒时触发。
- 乐享对上传 HTML 的 WAF/预览限制沿用 `upload-html-to-lexiang` 的经验（含 `os.system` 等敏感片段的正文可能被 WAF 拦截；HTML 预览可正常加载同源 `/assets/*` 与外链 https 资源）。
- 素材接口 `asset_id` 不等于 `file_id`，`https://lexiangla.com/assets/<file_id>` 会返回「资源不存在」，不要混用。
- 归档副本与内嵌链接解耦：图片/音频 HTML 里用的是 assets 链接，不依赖 KB 子目录条目 → 子目录被误删不影响页面渲染（视频卡片/附件链接除外）。
