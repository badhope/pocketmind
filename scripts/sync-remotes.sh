#!/usr/bin/env bash
# 把当前仓库同步到三个平台并核对 main 一致性。
#
# 用法：
#   bash scripts/sync-remotes.sh                 # 推 main 到 GitHub / Gitee / GitCode
#   bash scripts/sync-remotes.sh --tags          # 同时推 tags
#   bash scripts/sync-remotes.sh --dry-run       # 只打印将要执行的命令
#
# 前置：本机凭据库已注入。URL 里不要写 token。
# 退出码：0 = 三个远程都推成功且 main 指向同一 commit；1 = 有失败或漂移。
set -uo pipefail
cd "$(dirname "$0")/.."

PUSH_TAGS=0
DRY=0
for arg in "$@"; do
  case "$arg" in
    --tags) PUSH_TAGS=1 ;;
    --dry-run) DRY=1 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "未知参数：$arg" >&2; exit 2 ;;
  esac
done

# 字段：名称|URL|推送模式（plain = 只允许快进；mirror = 允许 force-with-lease）
# GitHub 是唯一主平台：origin 必须指向 badhope，main 以它为准。
# Gitee / GitCode 是镜像：历史可能与 GitHub 不同源，用 force-with-lease 收敛；
# lease 语义保证别人在此期间推了新提交时本次失败，而不是盲目覆盖。
REMOTES=(
  "origin|https://github.com/badhope/pocketmind.git|plain"
  "gitee|https://gitee.com/badhope/pocketmind.git|mirror"
  "gitcode|https://gitcode.com/badhope/pocketmind.git|mirror"
)

run() {
  if [ "$DRY" = 1 ]; then
    echo "  [dry-run] $*"
  else
    "$@"
  fi
}

echo "== 本地 HEAD =="
LOCAL_SHA="$(git rev-parse HEAD)"
LOCAL_TREE="$(git rev-parse HEAD^{tree})"
echo "commit $LOCAL_SHA"
echo "tree   $LOCAL_TREE"

FAILED=0
for entry in "${REMOTES[@]}"; do
  name="${entry%%|*}"
  rest="${entry#*|}"
  url="${rest%%|*}"
  mode="${rest#*|}"
  echo ""
  echo "== $name =="
  if ! git remote get-url "$name" >/dev/null 2>&1; then
    echo "  添加远程 $url"
    run git remote add "$name" "$url" || { FAILED=1; continue; }
  else
    # 远程地址漂移会让「推了但推错地方」很难发现，显式纠正
    current="$(git remote get-url "$name")"
    if [ "$current" != "$url" ]; then
      echo "  远程地址从 $current 纠正为 $url"
      run git remote set-url "$name" "$url" || { FAILED=1; continue; }
    fi
  fi
  push_args=("$name" "HEAD:main")
  if [ "$mode" = "mirror" ]; then
    push_args=(--force-with-lease "$name" "HEAD:main")
  fi
  if ! run git push "${push_args[@]}"; then
    echo "  ✗ 推送失败"
    FAILED=1
    continue
  fi
  if [ "$PUSH_TAGS" = 1 ]; then
    run git push "$name" --tags || echo "  （tags 推送失败，通常是无新 tag，忽略）"
  fi
  if [ "$DRY" = 1 ]; then continue; fi
  remote_sha="$(git ls-remote --heads "$name" main 2>/dev/null | awk '{print $1}')"
  if [ "$remote_sha" = "$LOCAL_SHA" ]; then
    echo "  ✓ main 已同步（$remote_sha）"
  else
    echo "  ✗ main 未同步：remote=$remote_sha local=$LOCAL_SHA"
    FAILED=1
  fi
done

echo ""
if [ "$FAILED" = 1 ]; then
  echo "结果：存在失败项（见上）"
  exit 1
fi
if [ "$DRY" = 1 ]; then
  echo "结果：dry-run 完成（未实际推送；上面列出的命令即真实执行内容）"
  exit 0
fi
echo "结果：三个平台的 main 已同步到 $LOCAL_SHA"
