#!/usr/bin/env bash
# 原子热更新 xsgent-web 静态资源包（设计 0050 Phase 0），不重启 xsgent-web.service。
# 用法：
#   scripts/deploy-web-static.sh              # 发布当前仓库 src/xsgent/web/static/
#   scripts/deploy-web-static.sh --rollback   # 原子切回 previous 静态版本
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src_dir="$repo_root/src/xsgent/web/static"
data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
static_root="${XSGENT_WEB_STATIC_ROOT:-$data_home/xsgent/static}"
versions_dir="$static_root/versions"
current_link="$static_root/current"
previous_link="$static_root/previous"

swap_link() {
    local target="$1"
    local link="$2"
    local tmp="${link}.tmp.$$"
    rm -f "$tmp"
    ln -s "$target" "$tmp"
    mv -Tf "$tmp" "$link"
}

if [[ "${1:-}" == "--rollback" ]]; then
    if [[ ! -L "$previous_link" ]]; then
        echo "没有可回滚的 previous 静态版本：$previous_link" >&2
        exit 1
    fi
    prev_target="$(readlink "$previous_link")"
    cur_target=""
    [[ -L "$current_link" ]] && cur_target="$(readlink "$current_link")"
    swap_link "$prev_target" "$current_link"
    [[ -n "$cur_target" ]] && swap_link "$cur_target" "$previous_link"
    echo "已回滚静态资源至：$prev_target（无需重启 xsgent-web）"
    exit 0
fi

[[ -f "$src_dir/index.html" && -f "$src_dir/app.css" ]] || {
    echo "静态资源目录缺少 index.html 或 app.css：$src_dir" >&2
    exit 1
}

commit="$(git -C "$repo_root" rev-parse --short=7 HEAD 2>/dev/null || echo "nogit")"
ts="$(date -u +%Y%m%dT%H%M%SZ)"
rev="${commit}-${ts}"
target_dir="$versions_dir/$rev"

umask 077
mkdir -p "$versions_dir"
chmod 700 "$static_root" "$versions_dir"
tmp_dir="$versions_dir/.staging-${rev}-$$"
trap 'rm -rf "$tmp_dir"' EXIT
cp -a "$src_dir" "$tmp_dir"
python3 - "$tmp_dir" "$rev" "$commit" "$ts" <<'PYEOF'
import json, sys
from pathlib import Path
root, rev, commit, ts = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
(root / "asset-manifest.json").write_text(
    json.dumps({"revision": rev, "commit": commit, "deployed_at": ts}, ensure_ascii=False) + "\n",
    encoding="utf-8",
)
PYEOF
find "$tmp_dir" -type d -exec chmod 700 {} +
find "$tmp_dir" -type f -exec chmod 600 {} +
mv "$tmp_dir" "$target_dir"

if [[ -L "$current_link" ]]; then
    old_target="$(readlink "$current_link")"
    swap_link "$old_target" "$previous_link"
fi
swap_link "versions/$rev" "$current_link"
echo "已原子热更新 Web 静态资源：$rev（无需重启 xsgent-web）"
