# DictaScript 独立版第三方声明

本项目自有代码和沿用的 DictaScript / Free-RPA 代码遵循 Apache License 2.0，见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。本版将桌面助手独立出来，调整设置、密钥保护、交互、执行与回放、语音识别和构建方式。此说明面向本机使用和核查，不是对外分发授权或法律意见。

## 独立运行环境

- CPython 3.12、Tcl/Tk：运行时、标准库及界面支持；适用 PSF 及各组件自有许可。
- 原生版：Rust / Tauri 2、Wry、Tao、Serde、Tokio、Windows 绑定等，依赖版本见 `src-tauri/Cargo.lock`。使用 [tauri-plugin-py-runtime](https://github.com/InfernalAzazel/tauri-plugin-py-runtime) 及 Python SDK v0.3.0（作者 kylin，MIT OR Apache-2.0），含其 Nuitka 加固插件。项目内副本选取运行/构建源码与许可，不含示例和测试。SDK 使用 Pydantic、pydantic-core、annotated-types、typing-inspection 和 typing-extensions。
- 兼容版：pywebview、bottle、proxy-tools、pythonnet、clr-loader、typing-extensions。两版的 Microsoft WebView2 Runtime 均由系统提供，SDK、加载器及相关 Microsoft 组件遵循相应微软条款。
- uiautomation、comtypes、pywin32、Pillow：Windows 控件、系统接口和图像处理，包括相应的原生库。Pillow 与其内置编解码库适用各自许可。
- NumPy、sherpa-onnx、sherpa-onnx-core、ONNX Runtime、sounddevice、PortAudio、webrtcvad-wheels、CFFI 和 pycparser：本机语音处理、音频和原生接口。各包及其捆绑组件的许可分别适用。
- SenseVoiceSmall / FunASR、Silero VAD 的模型及词表不纳入源码版本控制，也不自动下载。原生发布包内的模型文件及其声明位于 `third-party-models/`：SenseVoiceSmall int8 ONNX 来自 FunAudioLLM/SenseVoice（经 sherpa-onnx 导出），受 FunASR 模型开源协议 v1.1 约束，须保留来源、作者与模型名称；Silero VAD 受 MIT 许可约束。模型权利独立于推理框架，不随项目 Apache-2.0 许可重新授权。

## macOS 构建新增组件

macOS 分支（`feat/macos-support`）使用以下额外组件，许可各自适用：

- **PyObjC**（MIT）：`requirements-macos.txt` 锁定并引用以下 8 个包（`pyobjc-core` 及 7 个 framework 包）——
  `pyobjc-core`、`pyobjc-framework-Cocoa`、`pyobjc-framework-Quartz`、
  `pyobjc-framework-ApplicationServices`、`pyobjc-framework-CoreText`、
  `pyobjc-framework-Security`（Keychain 主密钥 `SecItemAdd`/`SecItemCopyMatching`）、
  `pyobjc-framework-UniformTypeIdentifiers` 与 `pyobjc-framework-WebKit`。
  用于 AXUIElement、CGWindowList、CGEvent、NSRunningApplication 等原生桥接及 Keychain 访问。
- **python-docx**（MIT）与 **lxml**（BSD-3-Clause）、**et-xmlfile**（MIT）：macOS Office 读写。
- **openpyxl**（MIT）：Excel 工作簿读写（替代 Windows COM）。
- **sherpa-onnx** 与本地 SenseVoice/Silero 模型：与 Windows 版同源，模型许可见
  `third-party-models/`（FunASR 模型开源协议 v1.1、Silero VAD MIT）。
- 打包：PyInstaller（GPL 及 bootloader 例外条款）。产物为 **arm64 单架构**。

`requirements-macos.txt` 为带 `--hash` 的锁定文件（由 uv pip compile 生成，
`pip install --require-hashes` 可校验）。打包脚本会把 `LICENSE`、`NOTICE`、
`THIRD-PARTY-NOTICES.md` 及模型许可文本一起放入 `.app` 的 `Resources/licenses/`。

## 工具与核查范围

- 原生版使用 Nuitka（AGPLv3 及适用的 Nuitka Runtime Library Exception），兼容版使用 PyInstaller（GPL 及 bootloader 等指定部分的例外条款）。Playwright 和 Node 只用于开发回归，不是产品运行依赖。
- 源码根目录的 `requirements.txt`、`requirements-native.txt` 和 `requirements-build.txt` 提供锁定版本。打包时从本地已安装 wheel 复制可找到的许可文本到包内 `licenses`，并列出清单 `inventory.txt`；原生版还会收集可用的 Rust crate 根许可文件。缺少文件不表示无需履行许可义务。此清单不穷尽原生依赖和传递依赖。
- 公开分发时仍须核对实际产物所包含的 Microsoft SDK、音频与图像组件、PyInstaller 及所有二进制和源文件的许可和署名义务，并补齐许可文本。接入第三方服务请遵守各服务的数据和账户条款。
