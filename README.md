# macos-portable-python-probe

只做一件事：验证 [miniagent](https://github.com/) 的 macOS 便携 CPython
（python-build-standalone，`cpython-3.12.16`）在真 Mac 上能否下载、校验、解压并**真实运行**。

miniagent 的 mac 适配是在手机上开发的，当时只能做 Mach-O 静态校验
（检查 Mach-O 数量、签名、软链），运行时导入自检必须真机 ——
这里用 GitHub Actions 的 `macos-14`（arm64）与 `macos-13`（x86_64）补上这一段。

## 跑法

Actions → `macos-portable-python` → Run workflow。

## 期望

- 两个 job 都绿
- 日志里出现 `RUNTIME-OK`，`pointer bits` 与 runner 架构一致（arm64 → 64）
- `--verify-only` 与真实运行都不报错

## 范围

- 只含 `selfhost/fetch_portable_python.py` 一个脚本（纯标准库）与这份 workflow
- 不打包引擎、不跑 miniagent 业务测试
