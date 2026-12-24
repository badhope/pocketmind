#!/usr/bin/env python3
"""版本一致性门禁：所有对外版本号必须同源，且不得低于 CHANGELOG 最新版。

历史上出现过两类真实事故：
  1. APK versionName 停在 1.0.0，后端/前端已是 1.2.0 —— 装到手机上的包
     和服务的版本对不上，出问题无法定位。
  2. 代码在合并后倒退到 1.6.2，而 CHANGELOG 已写到 1.9.2 —— 门禁只比较
     “三处是否相等”，三处一起错也能通过。

检查项：
  - 根 VERSION
  - agentd/main.py 的 VERSION
  - agentd/web/package.json 的 version
  - termux/apk-shell/gradle.properties 的 POCKET_VERSION_NAME / CODE
  - CHANGELOG.md 最新版本（代码不得低于它）
  - versionCode 必须由 versionName 推导（major*100 + minor*10 + patch）

用法：python tests/check_version.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
CHANGELOG_HEADING = re.compile(r"^##\s*\[(\d+\.\d+\.\d+)\]", re.M)


def _semver_key(v: str) -> tuple[int, int, int]:
    major, minor, patch = (int(x) for x in v.split("."))
    return major, minor, patch


def _version_code(v: str) -> int:
    major, minor, patch = _semver_key(v)
    # 与仓库既有约定一致：1.9.2 -> 192，1.5.2 -> 152。
    return major * 100 + minor * 10 + patch


def main() -> int:
    versions: dict[str, str] = {}
    failed: list[str] = []

    root_version = ROOT / "VERSION"
    versions["VERSION"] = root_version.read_text(encoding="utf-8").strip()

    main_py = ROOT / "agentd" / "main.py"
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', main_py.read_text(encoding="utf-8"), re.M)
    versions["agentd/main.py"] = m.group(1) if m else "<missing>"

    pkg = ROOT / "agentd" / "web" / "package.json"
    versions["agentd/web/package.json"] = json.loads(pkg.read_text(encoding="utf-8")).get(
        "version", "<missing>"
    )

    props = ROOT / "termux" / "apk-shell" / "gradle.properties"
    props_text = props.read_text(encoding="utf-8")
    m2 = re.search(r"^POCKET_VERSION_NAME=(.+)$", props_text, re.M)
    versions["POCKET_VERSION_NAME"] = m2.group(1).strip() if m2 else "<missing>"
    m3 = re.search(r"^POCKET_VERSION_CODE=(.+)$", props_text, re.M)
    raw_code = m3.group(1).strip() if m3 else "<missing>"

    changelog = ROOT / "CHANGELOG.md"
    released = CHANGELOG_HEADING.findall(changelog.read_text(encoding="utf-8"))
    latest_release = max(released, key=_semver_key) if released else "<missing>"

    print("== 版本一致性 ==")
    for k, v in versions.items():
        ok = bool(SEMVER.match(v))
        print(f"  {'OK ' if ok else 'BAD'} {k}: {v}")

    for k, v in versions.items():
        if not SEMVER.match(v):
            failed.append(f"{k} 不是合法 semver: {v}")

    unique = set(versions.values())
    if len(unique) != 1:
        detail = "；".join(f"{k}={v}" for k, v in versions.items())
        failed.append(f"版本号不一致（{detail}）")

    current = versions["agentd/main.py"]
    print(f"  {'OK ' if latest_release != '<missing>' else 'BAD'} CHANGELOG 最新版: {latest_release}")

    if SEMVER.match(current) and latest_release != "<missing>":
        if _semver_key(current) < _semver_key(latest_release):
            failed.append(
                f"代码版本 {current} 低于 CHANGELOG 最新版 {latest_release}（版本倒退）"
            )
        elif _semver_key(current) > _semver_key(latest_release):
            print(f"  WARN CHANGELOG 尚未记录 {current}（发布前必须补条目）")

    if SEMVER.match(current):
        expected_code = _version_code(current)
        if not raw_code.isdigit():
            failed.append(f"POCKET_VERSION_CODE 不是整数: {raw_code}")
        elif int(raw_code) != expected_code:
            failed.append(
                f"POCKET_VERSION_CODE={raw_code} 与 {current} 推导值 {expected_code} 不一致"
            )
        else:
            print(f"  OK  POCKET_VERSION_CODE: {raw_code}（由 {current} 推导）")

    if failed:
        print("\n失败：")
        for f in failed:
            print(f"  - {f}")
        return 1
    print(f"\n结果: 版本单源一致（{current} / {raw_code}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
