# 第三方组件

Arca 打包进 `Arca.app/Contents/Resources/app/vendor/` 的二进制与对应许可证：

| 文件 | 组件 | 版本 | 许可证 | 许可证文件 |
| --- | --- | --- | --- | --- |
| `7zz` | 7-Zip（Igor Pavlov） | 26.06 | LGPL-2.1+ / unRAR 限制条款 | `7-Zip-License.txt` |
| `zstd` | Zstandard 命令行（Meta） | 1.5.7 | 命令行工具为 GPL-2.0，库部分为 BSD-3-Clause | `GPL-2.0.txt`、`zstd-LICENSE.txt` |
| `par2` | par2cmdline（Peter Brian Clements 等） | 2.1.0 | GPL-2.0 | `GPL-2.0.txt`；cxxopts 另见 `Resources/licenses/cxxopts.txt` |

`7zz` 由上游 26.06 的官方 `arm64` 与 `x86_64` 预编译二进制合并为通用二进制。
`zstd` 与 `par2` 由本项目用 `scripts/build_thirdparty.py` 从上游 tag 源码直接编译为
`arm64 + x86_64` 通用二进制，未做代码修改（zstd 仅关闭 x86-64 汇编路径：
`-DZSTD_DISABLE_ASM`，因为该汇编符号在 universal 构建下无法解析）。

对应源码地址：

- https://github.com/ip7z/7zip （26.06 官方资产 `7z2606-mac.tar.xz` 与 `7z2606-mac-x64.tar.xz`）。随附 `Resources/sources/7z2606-src.tar.xz`、`provenance.json`；构建见 `DOC/readme.txt`，目标 `CPP/7zip/Bundles/Alone2`。禁止使用 unRAR 源码重建专有 RAR 压缩算法。
- https://github.com/facebook/zstd/releases/tag/v1.5.7 ，随附 `Resources/sources/zstd-1.5.7.tar.gz`，编译参数见同目录 `build_thirdparty.py`。
- https://github.com/Parchive/par2cmdline/releases/tag/v2.1.0
  原始发行源码见 `Resources/sources/par2cmdline-2.1.0.tar.gz`，SHA-256：`058addde4a28cf2ec5a010e997a47ffe4872bfcf0812b2fbd27c1762762f2ea6`。
  随附 `Resources/sources/build_thirdparty.py` 与 `_paths.py`，在空目录下将两者放入 `scripts/`，运行 `python3 -SEB scripts/build_thirdparty.py par2`（Python 3.13、Apple 命令行工具）。离线重建可预先将源码包放入 `build/thirdparty/par2-2.1.0/`。

GPL 组件的完整对应源码可从上述地址获取；如需与 Arca 一同分发修改版本，
请遵循 GPL-2.0 的源码提供义务。
