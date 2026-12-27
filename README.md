<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="Arca：macOS 上的压缩与解压，拖进去、看清楚、再开始。">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/macOS-27%2B-0b0d14?style=flat-square&logo=apple&logoColor=white" alt="macOS 27+">
  <img src="https://img.shields.io/badge/release-v1.4.0-6d6df8?style=flat-square" alt="v1.4.0">
  <img src="https://img.shields.io/badge/7--Zip-26.06-38bdf8?style=flat-square" alt="7-Zip 26.06">
  <img src="https://img.shields.io/badge/license-Apache--2.0-0b0d14?style=flat-square" alt="Apache-2.0">
  <img src="https://img.shields.io/badge/%E6%96%87%E4%BB%B6-%E4%B8%8D%E4%B8%8A%E4%BC%A0-10a35a?style=flat-square" alt="文件不上传">
</p>

**Arca 是为 macOS 打造的原生压缩、解压与文件保护工具。** 拖入压缩包，先看目录树，只取需要的文件。处理重要资料时，可以在受保护工作区里操作副本，核对后再导出。文件处理在本机完成，不上传文件。

**Apple Silicon · macOS 27.0 或更高版本**　｜　[完整更新日志](https://github.com/WatsonInside/arca/releases/tag/v1.4.0) · [SHA-256 校验清单](https://github.com/WatsonInside/arca/releases/download/v1.4.0/SHA256SUMS)

<p align="center">
  <a href="https://github.com/WatsonInside/arca/releases/download/v1.4.0/Arca-1.4.0.dmg"><img src="https://img.shields.io/badge/下载_DMG-拖放安装-5757cc?style=for-the-badge" alt="下载 DMG · 拖放安装"></a>
  <a href="https://github.com/WatsonInside/arca/releases/download/v1.4.0/Arca-1.4.0.pkg"><img src="https://img.shields.io/badge/下载_PKG-安装器-146e90?style=for-the-badge" alt="下载 PKG · 安装器"></a>
</p>

> 两种安装包选一个即可。未使用 Developer ID 发行签名，未做 Apple 公证。若 macOS 阻止安装或打开，请停止操作，不要关闭系统保护。

<p align="center">
  <img src="./assets/readme/section-install.svg" width="100%" alt="01 装一个，右键就能用">
</p>

## 下载与安装

从 1.3.0 升级到 1.4.0 请**手动安装**。Intel Mac 或 macOS 26 及更早系统请保留原版。旧版更新器不会检查新的系统要求，所以本次不提供应用内更新包；看到「缺少唯一的应用更新资产」时无需重试。

1. 退出 Arca，先独立备份应用和资料。两种安装方式都可能替换已有应用。
2. 在[发行页](https://github.com/WatsonInside/arca/releases/latest)选择 **DMG** 或 **PKG**。在终端运行下面对应的一行，与校验清单里的同名条目对照。摘要不同请勿安装；摘要相同只说明文件一致，不能证明发布者身份。
3. 打开 DMG 将 **Arca** 拖到「应用程序」，或双击 PKG 按安装器提示操作。

```bash
shasum -a 256 ~/Downloads/Arca-1.4.0.dmg
shasum -a 256 ~/Downloads/Arca-1.4.0.pkg
```

## 1.4.0 有什么新变化？

| 你想做什么 | 这次的变化 |
| --- | --- |
| 整理重要资料，不改原件 | 新增[受保护工作区](#受保护工作区)，在副本上操作，支持备份、恢复和故障检查。 |
| 用新压缩包替换旧包 | 替换前核对归档；排队时源文件消失或目标被占用，不再默默漏掉文件或覆盖新目标。 |
| 批量解压或制作分卷 | 开始执行前复查目标盘空间，改进部分 Windows ZIP 的中文文件名识别，收紧失败后的清理范围。 |
| 修复损坏的资料 | 内置 par2cmdline 2.1.0，支持并行加载恢复分卷，优化损坏文件扫描。 |

[阅读完整变更与测试范围](docs/RELEASE-1.4.0.md) · [查看历次发布](https://github.com/WatsonInside/arca/releases)

### 界面预览

日常模式：压缩、解压、深色外观与设置。受保护工作区的界面见下方独立章节。

<p align="center">
  <img src="./assets/shots/01-compress.png" width="49%" alt="压缩页：格式、级别、分卷、密码，渐进披露">
  <img src="./assets/shots/02-extract.png" width="49%" alt="解压页：先看目录树，再决定解到哪">
</p>
<p align="center">
  <img src="./assets/shots/04-dark.png" width="49%" alt="深色主题：跟随系统或手动指定">
  <img src="./assets/shots/05-settings.png" width="49%" alt="设置：常规 / 系统集成 / 更新与密码，一屏可见">
</p>

---

<p align="center">
  <img src="./assets/readme/section-formats.svg" width="100%" alt="02 四种格式，能力边界写在界面上">
</p>

## 日常模式：格式与功能

内置 **7-Zip 26.06、zstd 1.5.7、par2cmdline 2.1.0**。解压 RAR 不需要额外安装工具；创建 RAR 则需另行配置 WinRAR 命令行工具。

| 能力 | 7Z | ZIP | TAR.ZST | RAR |
| --- | --- | --- | --- | --- |
| 创建 | ✅ lzma2 / lzma / ppmd / bzip2 | ✅ deflate / bzip2 / lzma | ✅ zstd 1–19 | ⚠️ 需 WinRAR 命令行 |
| 解压 | ✅ | ✅ | ✅（含裸 `.zst`） | ✅ RAR4 / RAR5 |
| 只解压选中条目 | ✅ | ✅ | — 单流格式 | ✅ 有引擎时 |
| 分卷 | ✅ | ✅ | — 流格式不支持 | ✅ 有引擎时 |
| AES-256 加密 | ✅ | ✅ | — 流格式不支持 | ✅ 有引擎时 |
| 隐藏文件名 | ✅ `-mhe=on` | — 格式限制 | — | ✅ 有引擎时 |
| PAR2 恢复记录 | ✅ 可选 | ✅ 可选 | ✅ 可选 | ⚠️ 需 WinRAR |

- **选择性解压**：在目录树中勾选文件或子目录，确认选中项数量后再解压。TAR.ZST 是单流格式，不支持选择性解压、分卷或加密。
- **中文文件名**：自动识别常见的 GBK 编码 ZIP，减少在 Windows 与 Mac 间传递文件时的乱码。
- **加密归档**：目录也被加密时，先输入密码才能看到内容。需要隐藏文件名时可选 7Z。

## 受保护工作区

比如要从一批客户资料里整理出交付件，可以先导入副本，解压、筛选并核对目录结构，最后只导出确认过的结果。日常模式的设置、历史记录和密码不会自动迁入。

1. 在菜单栏选择 **工作区 → 新建受保护工作区…**，使用本地 APFS 磁盘上的空目录。
2. 在工作区窗口选择 **从本机导入…**。只处理主动导入的副本；点开头的隐藏项目会跳过，不支持链接和文件包。
3. 选择已导入的内容，压缩或解压后按 `⇧⌘R` 查看本次输出。核对后用 **导出结果…** 交付，保留文件夹层级，不覆盖已有同名文件。

<p align="center">
  <img src="./assets/shots/16-workspace.png" width="90%" alt="Arca 受保护工作区：选择已导入的项目，保存到本次输出">
  <br><sub>1.4.0 空白工作区的前端实拍。原生窗口另有本机导入与结果导出按钮。</sub>
</p>

### 文件安全与恢复

| 情况 | 怎么处理 |
| --- | --- |
| 想在操作前留一个备份点 | 退出工作区窗口，选择 **工作区 → 备份工作区…**，预览后建立备份点。 |
| 需要恢复以前的状态 | 选择 **打开工作区或恢复备份…**，恢复到新的空白工作区。完整性校验失败时会停止，恢复后不会自动重跑历史任务。 |
| 工作区任务异常中断 | 通过 **检查与处理故障…** 查看中断阶段、文件和摘要，另存现场副本。不能确认文件归属时先保留现场。 |
| 日常模式里覆盖压缩被中断 | 重新启动时会核对原归档与暂存文件。只有归属明确才继续处理；遇到冲突会保留现场，不凭名称猜测删除。 |

**工作区不是加密保险箱，备份点也不能代替异地或独立介质上的备份。** 日常模式和工作区的功能范围不同，上方格式表仅适用于日常模式。

### PAR2 能修复什么？

制作归档时可选 3%、5%、10% 或 15% 的冗余数据。例如为一组分卷生成 PAR2 后，若有分卷缺失或部分数据损坏，可以先校验，再尝试用恢复数据重建。**能否修复取决于可用恢复块是否足够**，请同时保留归档和对应的 PAR2 文件。

## Finder 与快捷键

1. **拖进窗口** —— 压缩页拖文件，解压页拖归档；拖进来就能看到目录树。
2. **Finder 右键** —— 选中文件（可多选）→ 快速操作 → 「用 Arca 压缩 / 解压」。
   默认先到参数页，想一键直压可在设置里打开「右键后直接开始压缩」。
3. **双击归档** —— 设置里一键把 ZIP / 7Z / RAR 等 **九种格式**交给 Arca，随时可恢复系统默认。

快捷键：`⌘1` 压缩 · `⌘2` 解压 · `⌘3` 任务 · `⌘O` 选择文件 · `⌘↵` 开始 · `Esc` 关闭面板。

## 隐私与更新

**本机处理**：归档、解压和修复不上传你的文件。日常模式可以联网检查和下载更新；匿名使用统计另行征求同意。

**匿名使用统计**：为估算安装量与活跃设备，首次启动与每日首次启动各发送一条记录。不收集
文件名、路径、压缩内容或密码；为区分安装与每日活跃，会在本机保存一个随机标识，并随
App 版本、macOS 大版本与架构一起发送。首次启动时先询问（允许/不允许），未做选择前不
发送；之后可随时在「设置 → 更新来源与隐私」中修改或查看发送内容。聚合口径与对外数据
接口见 [docs/STATS-API.md](docs/STATS-API.md)。

**应用更新**：对于提供应用内更新包的版本，确认下载后会校验 SHA-256，并在替换前核对系统要求。正在处理任务或工作区尚未退出时，请先完成操作再更新。**1.3.0 → 1.4.0 仅限手动安装。**

## 质量与可靠性

1.4.0 发布前通过 **42 套本地隔离回归测试**，包括压缩与解压、菜单操作、任务中断和更新流程。另用合成资料验证了 1.3.0 与 1.4.0 之间的升级回退、工作区备份恢复、损坏备份拒绝恢复和 PAR2 双向修复。未测试真实个人资料迁移、真实钥匙串操作或系统级安装。

[测试套件定义](scripts/all_test.py) · [发布核对清单](docs/RELEASE-CHECKLIST.md) · [构建与预检](docs/BUILD-PREFLIGHT.md)

---

<p align="center">
  <img src="./assets/readme/section-deep.svg" width="100%" alt="03 深水区：为什么这么做">
</p>

## 技术架构与源码构建

原生窗口负责文件选择、菜单和系统集成，WKWebView 展示目录树、任务进度和参数。C 启动器加载内嵌 CPython，日常模式与受保护工作区分进程运行。设计取舍见[工程笔记](docs/ENGINEERING-NOTES.md)。

<details>
<summary>查看应用目录与模块分工</summary>

```
Arca.app/Contents/
├── MacOS/Arca                  C 启动器（dlopen libpython，进程保持 MacOS/Arca）
├── Resources/python/           内嵌 CPython 3.13 + pyobjc
├── Resources/protected/        受保护工作区的独立前端与后端
└── Resources/app/
    ├── arca/engine.py          7-Zip 封装：命令、进度解析、错误文案
    ├── arca/zst.py             .tar.zst 流式压缩 / 解压
    ├── arca/par2.py            PAR2 生成、校验、修复
    ├── arca/jobs.py            任务队列：可取消、进度/ETA、历史
    ├── arca/archtxn.py         覆盖压缩与中断恢复
    ├── arca/workspaces.py      工作区管理与启动
    ├── arca/appupdate.py       GitHub Releases 自更新
    ├── arca/server.py          本地 HTTP API（随机端口 + token）
    ├── arca/web/               前端（无框架：状态渲染 + 右键菜单）
    └── vendor/                 7zz · zstd · par2 与许可
```

</details>

按照[构建预检](docs/BUILD-PREFLIGHT.md)准备独立运行时，使用全新的构建目录：

```bash
export ARCA_BUILD_DIR="$(mktemp -d)"
make setup  # 使用 CPython 3.13.12
# 按 docs/BUILD-PREFLIGHT.md 准备独立的可嵌入运行时并设置 ARCA_PYTHON
make bundle
```

## 已知限制

1. **未做 Developer ID 签名及公证**：首次打开可能被阻止。Touch ID 保护密码暂时不可用
   （钥匙串 ACL 需要签名 entitlement）。
2. **RAR 创建**依赖本机 WinRAR 命令行；解压开箱可用。
3. **`.tar.zst` 不支持加密与分卷**：zstd 是流格式，需要保密或分卷请用 7Z / ZIP。
4. **组件更新需要本机编译器**（Xcode Command Line Tools）：zstd 与 par2 在本机编译安装。
5. **中断后不会自动重跑整个任务**：可通过「重试」预填安全参数，确认后重新提交，加密任务需重新输入密码。覆盖压缩的中断恢复只处理文件替换阶段。

更多说明见[工程笔记中的已知限制](docs/ENGINEERING-NOTES.md#已知限制)。

## 开源许可

许可说明见 [`NOTICE`](NOTICE) 与 [`vendor/THIRD-PARTY.md`](vendor/THIRD-PARTY.md)：
应用本体 Apache-2.0，内置的 7-Zip（LGPL-2.1 + unRAR 限制）、zstd（GPL-2.0 / BSD-3-Clause）、
par2cmdline（GPL-2.0）各自随包附带许可证。
