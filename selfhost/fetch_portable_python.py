#!/usr/bin/env python3
"""下载便携 CPython（python-build-standalone），供 `pack.py --with-python` 打入引擎包。

目标平台（`--platform` / `--arch`，默认本机；Linux 构建机可显式 `--platform darwin` 预准备 macOS 产物）：

  - linux / x86_64   → 仓库根 `python-linux/`（已 gitignore），供 Linux 引擎包/安装包；
  - darwin / aarch64 → 仓库根 `python-macos/`（Apple Silicon），供 macOS 引擎包/安装包；
  - darwin / x86_64  → 仓库根 `python-macos/`（Intel）。
布局与 Windows 便携 `python/` 对齐：`<dest>/bin/python3` + `lib/...`；
`pack.py` 会按当前平台自动选中它，归档内仍映射为 `python/`。

版本与 ABI 必须和 Cython 编译用的 Python 主次版本一致（当前 3.12.x）：
固定使用 astral-sh/python-build-standalone 的 install_only_stripped 产物，
默认校验 sha256；升级版本时同时改 TARGETS（URL / sha256）与 EXPECTED_MINOR。

解包后会裁剪引擎用不到的开发/图形组件（pip/site-packages、ensurepip、IDLE、tkinter/tcl/tk、
头文件与 pkgconfig 等；引擎零第三方依赖，不需要 pip）。这样做同时避免 pip 自带的
`certifi/cacert.pem` 触发 `pack.py` 的密钥类文件自检。

**非本机平台只做静态校验**：本机平台跑运行时导入自检（ssl/sqlite3/ctypes/hashlib/json/zipfile/zlib）；
跨平台（如在 Linux 上准备 darwin 产物）改跑静态校验：Mach-O 头架构、LC_CODE_SIGNATURE、
dylib 引用（不允许构建机绝对路径、@loader_path/@executable_path 引用须存在）、
软链是否相对且不越界、必需标准库与 lib-dynload 扩展是否在。
静态校验**不能替代真机运行**：运行时自检仍需在 macOS 上执行一次
（`python3 selfhost/fetch_portable_python.py --verify-only`，见 docs/macos-portable-python.md）。

darwin 的 sha256 为空表示尚未固定（不得凭印象填写）：必须从对应 release 的 SHASUMS256.txt
取 `cpython-3.12.16+<日期>-<triple>-install_only_stripped.tar.gz` 那一行写入 TARGETS，
或用 `--sha256` 传入；本地实验确要跳过校验时显式传 `--sha256 ''`。

用法：
  python3 selfhost/fetch_portable_python.py
  python3 selfhost/fetch_portable_python.py --force
  python3 selfhost/fetch_portable_python.py --platform darwin --arch arm64
  python3 selfhost/fetch_portable_python.py --platform darwin --arch arm64 --verify-only
  python3 selfhost/fetch_portable_python.py --dest /path/to/python-linux
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform as platform_mod
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DEST = ROOT / "python-linux"
DEFAULT_DEST_MACOS = ROOT / "python-macos"
EXPECTED_MINOR = (3, 12)


class Target:
    """一个便携解释器目标（平台 + 架构 + 固定 URL / sha256 + 默认落盘目录名）。"""

    __slots__ = ("platform", "arch", "triple", "dest_name", "url", "sha256")

    def __init__(self, platform: str, arch: str, triple: str, dest_name: str, url: str, sha256: str) -> None:
        self.platform = platform
        self.arch = arch
        self.triple = triple
        self.dest_name = dest_name
        self.url = url
        self.sha256 = sha256

    def __repr__(self) -> str:  # 便于调试/测试失败时看清字段
        return (f"Target(platform={self.platform!r}, arch={self.arch!r}, triple={self.triple!r}, "
                f"dest_name={self.dest_name!r}, sha256={self.sha256[:12]!r})")


_RELEASE = "https://github.com/astral-sh/python-build-standalone/releases/download/20261215"
_STEM = "cpython-3.12.16+20261215"

TARGETS: dict[tuple[str, str], Target] = {
    ("linux", "x86_64"): Target(
        "linux", "x86_64", "x86_64-unknown-linux-gnu", "python-linux",
        f"{_RELEASE}/{_STEM}-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz",
        "482ab7e324d42b0701f9ae88a8a86e9591b84a9a89d69e91d760796474609aad",
    ),
    ("darwin", "aarch64"): Target(
        "darwin", "aarch64", "aarch64-apple-darwin", "python-macos",
        f"{_RELEASE}/{_STEM}-aarch64-apple-darwin-install_only_stripped.tar.gz",
        # 取自该 release 的 asset digest（GitHub API；20261215 起 release 不再附 SHASUMS256.txt）
        "608715a9847420a9928bdf8d2fb8138b85fdd688880a5f957c25513160597255",
    ),
    ("darwin", "x86_64"): Target(
        "darwin", "x86_64", "x86_64-apple-darwin", "python-macos",
        f"{_RELEASE}/{_STEM}-x86_64-apple-darwin-install_only_stripped.tar.gz",
        "c6383b7e07bfda82bde259e716b1a66b57e794601bc883c4a60a14d5685fa995",
    ),
}

# 兼容旧引用与文档口径：Linux x86_64 仍是默认目标
DEFAULT_URL = TARGETS[("linux", "x86_64")].url
DEFAULT_SHA256 = TARGETS[("linux", "x86_64")].sha256

_ARCH_ALIASES = {
    "x86_64": "x86_64", "amd64": "x86_64", "x64": "x86_64",
    "aarch64": "aarch64", "arm64": "aarch64",
}

# 引擎运行时用不到、且会显著增大安装包的内容（相对便携解释器根目录；两平台共用的清单）
PRUNE_PATHS = (
    "lib/python3.12/site-packages",
    "lib/python3.12/ensurepip",
    "lib/python3.12/idlelib",
    "lib/python3.12/tkinter",
    "lib/python3.12/turtledemo",
    "lib/python3.12/lib2to3",
    "lib/tcl9",
    "lib/tcl9.0",
    "lib/tk9.0",
    "lib/itcl4.3.9",
    "lib/thread3.0.7",
    "lib/libtcl9.0.so",
    "lib/libtcl9tk9.0.so",
    "lib/pkgconfig",
    "include",
    "share/man",
)
PRUNE_GLOBS = (
    "lib/python3.12/config-*",
    "lib/python3.12/lib-dynload/_tkinter*.so",
    "bin/pip*",
    "bin/idle*",
    "bin/2to3*",
    "bin/pydoc*",
    "bin/python*-config",
)
# macOS（python-build-standalone 的 darwin 布局用 .dylib / 版本化 tcl-tk 目录）
PRUNE_GLOBS_DARWIN = (
    "lib/libtcl*",
    "lib/libtk*",
    "lib/tcl*",
    "lib/tk*",
    "lib/itcl*",
    "lib/thread*",
)

RUNTIME_IMPORT_CHECK = "import sys, ssl, sqlite3, ctypes, hashlib, json, zipfile, zlib; print('%d.%d.%d' % sys.version_info[:3])"

# 静态校验（跨平台准备 darwin 产物时用；见 docs/macos-portable-python.md）
REQUIRED_STDLIB = (
    "lib/python3.12/os.py",
    "lib/python3.12/ssl.py",
    "lib/python3.12/hashlib.py",
    "lib/python3.12/encodings/__init__.py",
    "lib/python3.12/json/__init__.py",
    "lib/python3.12/zipfile/__init__.py",
    "lib/python3.12/sqlite3/__init__.py",
    "lib/python3.12/ctypes/__init__.py",
)
REQUIRED_DYNLOAD = ("_ssl", "_sqlite3", "_ctypes", "_hashlib", "_socket")
# darwin 版 python-build-standalone 把 ssl/hashlib 静态编进解释器：包内确实没有
# _ssl*.so / _hashlib*.so（20261215 aarch64 实测；`import ssl` 正常，OpenSSL 3.5.10）。
# 这两项交给运行时导入自检（RUNTIME_IMPORT_CHECK）兜底，静态阶段按平台豁免。
DYNLOAD_STATIC_ON_DARWIN = ("_ssl", "_hashlib")

_MH_MAGIC_64 = b"\xcf\xfa\xed\xfe"
_MH_MAGIC_32 = b"\xce\xfa\xed\xfe"
_MH_FAT_MAGIC = b"\xca\xfe\xba\xbe"
_CPU_ARCH = {0x01000007: "x86_64", 0x0100000C: "aarch64"}
_LC_CODE_SIGNATURE = 0x1D
_LC_DYLIB_CMDS = {0x0C, 0x80000018, 0x8000001F, 0x20}  # LOAD / WEAK / REEXPORT / LAZY_LOAD
_SYSTEM_DYLIB_PREFIXES = ("/usr/lib/", "/System/Library/", "/Library/Apple/")


def _version_of(python: Path) -> str:
    """执行解释器并返回 `X.Y.Z`；失败返回空串。"""
    try:
        result = subprocess.run(
            [str(python), "-c",
             "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _host_platform() -> str | None:
    """本机平台（只认 Linux/macOS）；Windows 返回 None。"""
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "darwin"
    return None


def _resolve_target(platform_arg: str, arch_arg: str) -> tuple[Target, bool]:
    """解析目标平台/架构，返回 (Target, 是否本机平台)。非法组合抛 ValueError。"""
    host = _host_platform()
    plat = platform_arg if platform_arg != "auto" else host
    if plat is None:
        raise ValueError("当前主机不是 Linux/macOS（Windows 请用仓库根已有的 Windows 便携 python/）。")
    cross = plat != host
    raw_arch = arch_arg if arch_arg != "auto" else (platform_mod.machine() if not cross else "aarch64")
    arch = _ARCH_ALIASES.get(str(raw_arch).lower(), str(raw_arch).lower())
    target = TARGETS.get((plat, arch))
    if target is None:
        options = "、".join(f"{p}/{a}" for p, a in sorted(TARGETS))
        raise ValueError(f"不支持的平台/架构：{plat}/{arch}（可选：{options}）。")
    return target, plat == host


def _prune(dest: Path, platform: str = "linux") -> int:
    """删除引擎用不到的开发/图形组件，返回删除的条目数。"""
    removed = 0
    targets = [dest / rel for rel in PRUNE_PATHS]
    patterns = PRUNE_GLOBS + (PRUNE_GLOBS_DARWIN if platform == "darwin" else ())
    for pattern in patterns:
        targets.extend(dest.glob(pattern))
    for target in targets:
        if not target.exists() and not target.is_symlink():
            continue
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
        removed += 1
    return removed


def _tree_stats(base: Path) -> tuple[int, int]:
    """返回 (文件数, 字节数)；符号链接按链接自身计。"""
    count = 0
    size = 0
    for dirpath, _dirnames, filenames in os.walk(base):
        for name in filenames:
            p = Path(dirpath) / name
            count += 1
            try:
                size += p.stat().st_size if not p.is_symlink() else p.lstat().st_size
            except OSError:
                pass
    return count, size


def _tree_minor(dest: Path) -> int | None:
    """从 `lib/python3.X/` 目录名推断主次版本（跨平台产物无法执行时用）。"""
    lib = dest / "lib"
    if not lib.is_dir():
        return None
    for child in lib.glob("python3.*"):
        tail = child.name.rsplit(".", 1)[-1]
        if child.is_dir() and tail.isdigit():
            return int(tail)
    return None


def _macho_info(path: Path) -> dict | None:
    """解析 Mach-O 头：返回 {archs, signed, dylibs}；不是 Mach-O 返回 None。"""
    try:
        with path.open("rb") as fh:
            magic = fh.read(4)
            if magic == _MH_FAT_MAGIC:
                raw = fh.read(4)
                if len(raw) < 4:
                    return None
                nfat = struct.unpack(">I", raw)[0]
                archs: set[str] = set()
                for _ in range(nfat):
                    ent = fh.read(20)
                    if len(ent) < 20:
                        break
                    cputype = struct.unpack(">I", ent[:4])[0]
                    archs.add(_CPU_ARCH.get(cputype, f"cpu:0x{cputype:x}"))
                return {"archs": archs, "signed": None, "dylibs": []}
            if magic in (_MH_MAGIC_64, _MH_MAGIC_32):
                # mach_header 总长 32(64 位)/28(32 位) 字节，magic 之后还剩 28/24 字节
                header_rest = 28 if magic == _MH_MAGIC_64 else 24
                rest = fh.read(header_rest)
                if len(rest) < header_rest:
                    return None
                cputype, _sub, _ft, ncmds, sizeofcmds = struct.unpack_from("<IIIII", rest, 0)
                load = fh.read(sizeofcmds) if sizeofcmds else b""
                dylibs: list[str] = []
                signed = False
                off = 0
                for _ in range(ncmds):
                    if off + 8 > len(load):
                        break
                    cmd, cmdsize = struct.unpack_from("<II", load, off)
                    if cmdsize < 8 or off + cmdsize > len(load):
                        break
                    if cmd == _LC_CODE_SIGNATURE:
                        signed = True
                    elif cmd in _LC_DYLIB_CMDS and cmdsize >= 24:
                        name_off = struct.unpack_from("<I", load, off + 8)[0]
                        if 0 < name_off < cmdsize:
                            raw_name = load[off + name_off: off + cmdsize].split(b"\0", 1)[0]
                            dylibs.append(raw_name.decode("utf-8", "replace"))
                    off += cmdsize
                arch = _CPU_ARCH.get(cputype)
                return {
                    "archs": {arch} if arch else {f"cpu:0x{cputype:x}"},
                    "signed": signed,
                    "dylibs": dylibs,
                }
            return None
    except OSError:
        return None


def _check_symlinks(dest: Path) -> list[str]:
    """软链必须是相对路径且解析后仍在 dest 内（防止打进构建机路径/死链）。"""
    issues: list[str] = []
    root = dest.resolve()
    for path in sorted(dest.rglob("*")):
        if not path.is_symlink():
            continue
        target = os.readlink(path)
        rel = path.relative_to(dest).as_posix()
        if os.path.isabs(target):
            issues.append(f"绝对软链：{rel} -> {target}")
            continue
        try:
            (path.parent / target).resolve().relative_to(root)
        except ValueError:
            issues.append(f"软链指向包外：{rel} -> {target}")
    return issues


def _verify_static(dest: Path, target: Target) -> tuple[list[str], dict]:
    """对 darwin 便携产物做静态校验（不执行二进制）：返回 (问题列表, 统计)。"""
    issues: list[str] = []
    macho = signed = links = 0
    for path in sorted(dest.rglob("*")):
        if path.is_symlink():
            links += 1
            continue
        if not path.is_file():
            continue
        rel = path.relative_to(dest).as_posix()
        if path.name == ".DS_Store" or path.name.startswith("._"):
            issues.append(f"混入 macOS 杂物文件：{rel}")
            continue
        info = _macho_info(path)
        if info is None:
            continue
        macho += 1
        archs = info["archs"]
        if target.arch not in archs:
            issues.append(f"架构不符（期望 {target.arch}，实际 {'/'.join(sorted(archs))}）：{rel}")
        if info.get("signed"):
            signed += 1
        for ref in info.get("dylibs", []):
            if ref.startswith("/") and not ref.startswith(_SYSTEM_DYLIB_PREFIXES):
                issues.append(f"dylib 引用非系统绝对路径（疑似构建机路径）：{rel} -> {ref}")
            elif ref.startswith("@loader_path/"):
                if not (path.parent / ref[len("@loader_path/"):]).exists():
                    issues.append(f"@loader_path 引用缺失：{rel} -> {ref}")
            elif ref.startswith("@executable_path/"):
                if not (dest / "bin" / ref[len("@executable_path/"):]).exists():
                    issues.append(f"@executable_path 引用缺失：{rel} -> {ref}")
    issues += _check_symlinks(dest)
    py = dest / "bin" / "python3"
    if not py.exists():
        issues.append("缺少 bin/python3")
    else:
        real = py.resolve()
        try:
            real_rel = real.relative_to(dest.resolve()).as_posix()
        except ValueError:
            real_rel = str(real)
        if not os.access(real, os.X_OK):
            issues.append(f"解释器无执行权限（tar 可执行位丢失？）：{real_rel}")
    for rel in REQUIRED_STDLIB:
        if not (dest / rel).is_file():
            issues.append(f"缺少标准库：{rel}")
    dyn = dest / "lib" / "python3.12" / "lib-dynload"
    for name in REQUIRED_DYNLOAD:
        if target.platform == "darwin" and name in DYNLOAD_STATIC_ON_DARWIN:
            continue  # 静态编入解释器，见 DYNLOAD_STATIC_ON_DARWIN 注释
        if not any(dyn.glob(f"{name}*.so")):
            issues.append(f"缺少扩展模块：lib/python3.12/lib-dynload/{name}*.so")
    return issues, {"macho": macho, "signed": signed, "symlinks": links}


def _verify_dest(dest: Path, target: Target, host_is_target: bool) -> int:
    """校验已就绪的便携目录：darwin 先静态校验；本机平台再跑运行时导入自检。"""
    if target.platform == "darwin":
        issues, stats = _verify_static(dest, target)
        if issues:
            print(f"静态校验失败（{target.platform}/{target.arch}，{len(issues)} 个问题）：", file=sys.stderr)
            for item in issues[:10]:
                print(f"  - {item}", file=sys.stderr)
            if len(issues) > 10:
                print(f"  … 另有 {len(issues) - 10} 条", file=sys.stderr)
            return 1
        print(f"静态校验通过（{target.platform}/{target.arch}）：Mach-O {stats['macho']} 个、"
              f"已签名 {stats['signed']} 个、软链 {stats['symlinks']} 条")
    if not host_is_target:
        print("注意：跨平台产物只做了静态校验；运行时导入自检需在目标平台（macOS）上执行："
              "python3 selfhost/fetch_portable_python.py --verify-only")
        return 0
    py = dest / "bin" / "python3"
    try:
        check = subprocess.run([str(py), "-c", RUNTIME_IMPORT_CHECK], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"无法运行 {py}：{exc}", file=sys.stderr)
        return 1
    version = check.stdout.strip() if check.returncode == 0 else ""
    if not version:
        print(f"解包后无法运行 {py}：{check.stderr.strip()}", file=sys.stderr)
        return 1
    major_minor = tuple(int(x) for x in version.split(".")[:2])
    if major_minor != EXPECTED_MINOR:
        print(f"运行时 Python 版本为 {version}，与期望 {EXPECTED_MINOR[0]}.{EXPECTED_MINOR[1]} 不符", file=sys.stderr)
        return 1
    print(f"运行时导入自检通过：Python {version}（ssl/sqlite3/ctypes/hashlib/json/zipfile/zlib）")
    return 0


def _download(url: str, target: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "miniagent-fetch-portable-python"})
    print(f"下载 {url}")
    with urllib.request.urlopen(req, timeout=120) as resp, target.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)


def _extract(archive: Path, dest: Path) -> None:
    """解压到临时目录后原子挪到 dest；先校验再替换，失败不破坏旧目录。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{dest.name}-", dir=str(dest.parent)))
    try:
        with tarfile.open(archive, "r:gz") as tf:
            if hasattr(tarfile, "fully_trusted_filter"):
                tf.extractall(tmp, filter="fully_trusted")
            else:  # 旧 Python 没有 filter 参数
                tf.extractall(tmp)
        src = tmp / "python"
        if not (src / "bin" / "python3").exists():
            candidates = [p for p in tmp.iterdir() if (p / "bin" / "python3").exists()]
            if not candidates:
                raise RuntimeError("压缩包内找不到 python/bin/python3")
            src = candidates[0]
        old = None
        if dest.exists():
            old = dest.with_name(dest.name + ".old")
            shutil.rmtree(old, ignore_errors=True)
            os.replace(dest, old)
        shutil.move(str(src), str(dest))
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="下载便携 CPython（python-build-standalone）到 python-linux/ 或 python-macos/")
    ap.add_argument("--platform", choices=("auto", "linux", "darwin"), default="auto",
                    help="目标平台，默认本机；Linux 构建机可 --platform darwin 预准备 macOS 产物")
    ap.add_argument("--arch", choices=("auto", "x86_64", "aarch64", "arm64"), default="auto",
                    help="目标架构（arm64 与 aarch64 等价；跨平台且 auto 时默认 aarch64 = Apple Silicon）")
    ap.add_argument("--dest", default="", help="目标目录（默认：<仓库根>/python-linux 或 python-macos）")
    ap.add_argument("--url", default="", help="覆盖下载地址（默认取 TARGETS 里固定的 URL）")
    ap.add_argument("--sha256", default=None,
                    help="期望的 sha256（默认取 TARGETS；传空串 '--sha256 \"\"' 显式跳过校验，仅限本地实验）")
    ap.add_argument("--force", action="store_true", help="即使已存在也重新下载")
    ap.add_argument("--verify-only", action="store_true", help="不下载不改动，只复验已有目录")
    args = ap.parse_args(argv)

    try:
        target, host_is_target = _resolve_target(args.platform, args.arch)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    dest = Path(args.dest).resolve() if args.dest else ROOT / target.dest_name
    py = dest / "bin" / "python3"

    if args.verify_only:
        if not dest.is_dir():
            print(f"目录不存在：{dest}", file=sys.stderr)
            return 1
        return _verify_dest(dest, target, host_is_target)

    if not args.force and py.exists():
        if host_is_target:
            version = _version_of(py)
            if version:
                major_minor = tuple(int(x) for x in version.split(".")[:2])
                if major_minor == EXPECTED_MINOR:
                    print(f"已存在便携解释器：{py}（Python {version}），跳过；--force 可重新下载。")
                    return 0
                print(f"已有 {py} 版本为 Python {version}，与期望 {EXPECTED_MINOR[0]}.{EXPECTED_MINOR[1]} 不符；"
                      "请加 --force 重新下载。", file=sys.stderr)
                return 1
        else:
            minor = _tree_minor(dest)
            if minor == EXPECTED_MINOR[1]:
                print(f"已存在便携产物：{dest}（lib/python3.{minor}；跨平台产物无法执行确认版本），"
                      "跳过；--force 可重新下载。")
                return _verify_dest(dest, target, host_is_target)
            if minor is not None:
                print(f"已有 {dest} 为 Python 3.{minor}，与期望 {EXPECTED_MINOR[0]}.{EXPECTED_MINOR[1]} 不符；"
                      "请加 --force 重新下载。", file=sys.stderr)
                return 1

    url = args.url or target.url
    sha = target.sha256 if args.sha256 is None else args.sha256
    if args.sha256 is None and not sha:
        print(f"{target.platform}/{target.arch} 的 sha256 尚未固定：请从该 release 的 SHASUMS256.txt 取"
              f" `{Path(target.url).name}` 一行写入 TARGETS，或用 --sha256 传入"
              "（本地实验确要跳过校验时显式传 --sha256 ''）。", file=sys.stderr)
        return 1

    archive = None
    try:
        with tempfile.NamedTemporaryFile(prefix="pbs-", suffix=".tar.gz", delete=False) as fh:
            archive = Path(fh.name)
        _download(url, archive)
        size = archive.stat().st_size
        if sha:
            digest = _sha256(archive)
            if digest.lower() != sha.lower():
                print(f"sha256 不匹配：期望 {sha}，实际 {digest}", file=sys.stderr)
                return 1
            print(f"sha256 校验通过：{digest[:16]}…（{size / 1024 / 1024:.1f} MB）")
        else:
            print(f"已下载 {size / 1024 / 1024:.1f} MB（未校验 sha256）")

        _extract(archive, dest)
        removed = _prune(dest, target.platform)
        status = _verify_dest(dest, target, host_is_target)
        if status != 0:
            return status
        if host_is_target:
            version = _version_of(py)
        else:
            minor = _tree_minor(dest)
            version = f"{EXPECTED_MINOR[0]}.{minor}.?" if minor is not None else "?"
        count, total = _tree_stats(dest)
        print(f"已就绪：{dest}（Python {version}，{count} 个文件，{total / 1024 / 1024:.1f} MB，裁剪 {removed} 项）")
        print("打包：python3 selfhost/pack.py --engine --with-python --tar --cython --obf on")
        return 0
    finally:
        if archive is not None:
            archive.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
