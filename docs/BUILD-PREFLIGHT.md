# 构建输入与发行预检

本机 Phase 2.6 内嵌解释器报告 CPython 3.13.12、`objc.__version__` 12.2.2。
`.python-version` 是 CI 和本地 `make setup` 的共同版本；`requirements-build.txt` 将
PyObjC 桥和相关框架统一锁定到同版。框架版本是安装目标，并非从旧包的 dist-info 还原。
这不是 wheel 哈希锁，也不保证两次签名或打包得到相同字节。

使用原生 Apple Silicon 环境，配置全新的 `ARCA_BUILD_DIR`，让 `python3` 指向锁定版本。
`make setup` 会创建 venv，从 pip 配置的索引安装依赖。另行提供可嵌入的 CPython 根目录
`ARCA_PYTHON`（默认 `$ARCA_BUILD_DIR/python-runtime`，需有 `bin/python3.13`、
`lib/libpython3.13.dylib`、标准库）；`ARCA_SITE` 可显式指定桥接模块位置。
组装时运行隔离探针，检查复制后的实际解释器和 PyObjC 核心版本及关键框架导入。
旧测试包同步不依赖新环境；同步成功不能替代干净环境重建验证。

## 可选的外部分发门禁

在另行授权完成签名、公证、装订和发行资产准备后，指定本次干净工作树的**全量**测试摘要：

```sh
"$ARCA_BUILD_DIR/venv/bin/python" -SEB scripts/release_check.py \
  --summary "$SUMMARY" --app "$APP" --dist "$DIST" --distribution-team "$TEAM_ID" --json
```

默认检查仍允许本地测试包；`--require-signed` 只强制完整性，接受 ad-hoc。
`--distribution-team` 强制完整性，另核对应用标识、Developer ID Application、预期 Team ID、
主程序 Hardened Runtime、应用装订票据及 Gatekeeper 的 Notarized Developer ID 结论。
系统信任服务可能联网；缺工具、超时或无法确认时按失败处理。此命令不提交公证、不重签、不上传。

严格模式还会将应用源码资源与本地工作树逐项比较，并在 JSON 的 `app-resources.sha256` 下
记录内嵌 Python、动态库及三个引擎的摘要，供对照留档。签名可能改变二进制字节；摘要不是
上游来源证明。测试摘要的套件范围需人工确认，应用预检不代表已校验 DMG/PKG 的签名、
公证或载荷一致性，也不能替代干净机器上的首次启动验收。
