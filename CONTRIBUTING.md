# 参与贡献

感谢你愿意改进 DictaScript。本项目是 Windows 本地优先的桌面助手，会真实读取屏幕、操作键鼠、编译脚本并保存用户文件，因此 **可靠性、隐私与安全边界优先于功能数量**。

## 适合贡献的方向

- 语音识别、自然端点、持续对话与任务中语音/文字追加交互；
- 安全确认、凭据保护、票据、停止与急停边界；
- Windows UIA、浏览器、Office/WPS、微信等工具链的兼容性与稳定性；
- 可复现的测试、文档、安装包与无障碍/窄屏体验；
- 冷启动、内存和 CPU 优化，前提是不削弱安全校验与用户确认。

较大的功能或行为变化请先开 Issue 对齐目标与边界，再提交实现。

## 隐私与合规底线（必读）

- 不要提交真实的 `settings.json`、API Key、令牌、个人路径或用户名、公司/群名、聊天内容、录音、截图或表格数据；测试必须使用合成数据、`example.invalid` 域名、回环地址和占位凭据。
- 提交日志、截图、测试夹具前请脱敏；不要为了“方便复现”附带真实配置或导出文件。
- 不要在公开 Issue/PR 中披露未修复的安全漏洞；见 [SECURITY.md](SECURITY.md)。
- 不要提交语音模型权重、安装包或其他本仓库未跟踪的二进制文件。新增第三方依赖或资产时，必须同步更新 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)、[NOTICE](NOTICE) 和相应许可说明，并确认许可兼容 Apache-2.0。
- `scripts/build_installer.py` 的发布隐私扫描从本地未跟踪文件 `.qa/private-patterns.txt` 或 `DICTASCRIPT_PRIVATE_PATTERNS` 读取部署专用标记；不要把真实标记写进公开源码。

## 开发环境

- Windows 10/11 x64，CPython 3.12 x64（包含 Tcl/Tk）。
- 运行测试：安装 `requirements.txt`；构建原生版另需 `requirements-native.txt` 及 Rust/MinGW/Nuitka 工具链，详见 [README.md](README.md) 的“开发与验证”一节。
- 页面交互检查需要 Node 和 Playwright：在仓库根目录执行 `npm install`，并确保本机有可用的 Chromium/Edge。`package.json` 的 Playwright 只是测试工具，不是运行时依赖。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -I -m pip install -r requirements.txt
```

## 测试与验证

- 完整 Python 回归：`.\.venv\Scripts\python.exe -B -m unittest discover -s desktop-agent/tests -p 'test_*.py'`。完整套件会触及本机 WPS/Office、微信/Edge、桌面 UIA 和窗口生命周期；在无这些环境的机器上请运行与改动相关的定向测试，并在 PR 中说明未运行项。
- 单一或少量测试：`.\.venv\Scripts\python.exe -B -m unittest desktop-agent.tests.test_voice_queue_followup -v`（模块名按实际文件替换）。
- 页面与无障碍契约：`node scripts/check-solo-ux.mjs desktop-agent/web/index.html`、`node scripts/check-voice-ux.mjs` 等；详见脚本顶部说明。
- 原生构建与发布校验：见 [README.md](README.md)，包括 `scripts/build_native.py`、`scripts/check_native_ipc.py` 与 `scripts/build_installer.py`。
- 涉及安装包/发布流程的改动，请使用自己的本地环境验证；不要把测试生成的密钥、临时配置或包含个人标记的文件提交到仓库。

## 提交 Pull Request

1. 从 `main` 创建分支；每个 PR 聚焦一个主题，避免顺手混入无关重构。
2. 行为修复请附带回归测试；无法自动化的桌面场景请提供脱敏的复现步骤和验证结果。
3. 运行与改动相关的测试，填写 [PR 模板](.github/PULL_REQUEST_TEMPLATE.md) 中的验证与隐私检查。
4. 保持提交历史可读；维护者可能使用 squash merge 合并。
5. 提交即表示你同意按 **Apache License 2.0** 授权你的贡献（inbound = outbound），无需额外 CLA。

## 报告问题

请使用仓库的 Issue 模板，提供版本号、Windows 版本、安装方式、复现步骤、预期与实际结果，以及脱敏后的错误信息。语音、模型和桌面自动化问题请说明路线（本机 SenseVoice / 云端 / 本地兼容）、是否开启持续对话或任务中语音排队，以及是否为全新配置复现。
