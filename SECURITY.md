# 安全策略

## 支持版本

当前维护最新的 1.1.x 正式版本（截至本文件为 1.1.0）。旧版本可能不再获得安全修复；升级前请关闭正在运行的助手并核对 `SHA256SUMS.txt`。

## 私密报告漏洞

请不要在公开 Issue、PR 或讨论中披露安全漏洞、漏洞利用细节、API Key、令牌、真实配置、录音或个人数据。

请通过 GitHub 的私密漏洞报告功能提交：

<https://github.com/Sky01-demon/DictaScript-VoiceAssistant/security/advisories/new>

报告时请尽量包含：

- 受影响的版本或提交、Windows 版本与安装方式（安装包/便携包/源码）；
- 受影响的组件（Rust 宿主、Python 引擎、IPC/权限、语音、UIA/键鼠、脚本库、安装器或发布流程）；
- 最小复现步骤、实际影响和必要的脱敏日志；
- 是否已在全新配置下复现，以及是否涉及本地模型路线或云端服务。

如果报告中涉及已经泄露的真实凭据，请立即在对应服务侧吊销；不要在漏洞报告中附带原始密钥或完整个人数据。

## macOS 说明

macOS 分支（`feat/macos-support`）的凭据与完整性保护不使用 Windows DPAPI，改为：

- **Keychain 主密钥**：通过 Security.framework（`SecItemCopyMatching` / `SecItemAdd`）读写，
  不启动子进程、不经过 TTY/stdin；仅在条目确实不存在（`item not found`）时才创建新主密钥，
  写入后立即回读比对，不一致则删除并报错。其他失败（钥匙串锁定、用户拒绝）或内容无效时
  **直接报错**，不覆盖既有条目。
- **模型下载**：SHA-256 校验默认 fail-closed；空文件/缺失文件同样失败，哈希不匹配即报错
  （`--strict-sha` 仅为兼容保留）。
- **文件路径**：Office 写入受保护根目录限制（`/System`、`/Library`、`/Applications`、`/usr`、
  `/bin`、`/sbin`、`/etc`、`/private/etc`、`/var/db`、`/private/var/db`、`~/.Trash`、
  `~/Library/Keychains`、`~/Library/LaunchAgents`），并按 `realpath` 校验符号链接；
  宏文件说明：`office_sheet_append` 与 `office_doc_read` 会在打开 `.xlsm` / `.xltm` / `.xlam` 前拒绝；`office_sheet_read` 支持以只读方式读取 `.xlsm` / `.xltm` 的单元格内容（不会保存，因此不会改写或剥离宏），不支持 `.xlam`。
- **打开目标**：`app_open` 仅接受 http/https 网址、白名单应用与普通文件，拒绝 `.command`、
  `.sh`、任意 `.app` 包（含 `.APP`、符号链接与 `.app/Contents/MacOS` 内程序）等可执行目标。
- **AX 目标**：hwnd 过期或无法唯一匹配 AXWindow 时 fail-closed 返回空根，不回退到前台应用或
  首个窗口；同名控件多于一个且未显式指定 `index` 时返回 `E_AMBIGUOUS` 而不是盲点第一个。

macOS 相关安全问题请按上方同一渠道报告，并在报告中注明平台为 macOS。

## 安全范围

欢迎报告以下方向的问题：

- 本地进程/窗口身份校验、单实例与权限边界、IPC 参数校验与停止/急停优先级；
- 屏幕读取、键鼠输入、确认票据、敏感操作与永久授权边界；
- API Key/DPAPI 保护、日志/状态泄露、路径穿越、脚本编译与回放安全；
- 语音回退、截断录音审阅、任务中语音排队与智能体追加的安全语义；
- 安装包/便携包的内容、隐私扫描绕过或发布资产完整性问题。

以下通常不在本项目处理范围内：

- 需要已登录用户会话、管理员权限或已被攻陷的本机的攻击；
- 纯第三方模型/依赖本身的问题（请同时报告给上游，并说明对本项目的影响）；
- 发布包未做商业代码签名（这是已知限制，请核对 SHA256 后使用）；
- 社会工程或与产品代码无关的服务配置问题。

## 处理方式

维护者会尽力在确认报告后评估影响、准备修复并协调披露。修复发布前，请在私密报告中沟通复现细节，不要公开传播。

## 一般安全提示

- 本项目发布包没有商业代码签名，Windows SmartScreen 可能提示“未知发布者”；请从 Releases 下载并核对 `SHA256SUMS.txt`。
- 设置、脚本、录音和导出文件可能包含工作内容，请按需清理；不要将它们上传到 Issue 或第三方服务。
- 云端模型/语音路线会把对应文本、截图或录音发送到你配置的服务；内网模式限制的是助手自身发出的端点，不是操作系统级网络沙箱。
- 随包语音模型 SenseVoiceSmall 与 Silero VAD 的许可和来源哈希见 `third-party-models/`。
