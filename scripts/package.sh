#!/usr/bin/env bash
# 打包 xsgent：生成 dist/xsgent-<版本>.tar.gz，内含 wheel、锁定的依赖版本和 install.sh。
#   scripts/package.sh                打包
#   scripts/package.sh --install      打包后直接装到当前用户（可再跟 extras，如 cpp,langs）
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

install=0
case "${1:-}" in
    "") ;;
    --install) install=1 ;;
    *) sed -n '2,4s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac

name="xsgent-$(uv version --short)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
bundle="$work/$name"
mkdir -p "$bundle" dist

uv build --quiet --wheel --out-dir "$bundle"
rm -f "$bundle/.gitignore"  # uv 自动生成，不属于安装包
# 与 uv.lock 相同的依赖版本；锁文件过期时直接报错，不悄悄改动它
uv export --quiet --locked --no-dev --all-extras --no-emit-project --no-hashes --no-header \
    --output-file "$bundle/constraints.txt" >/dev/null
install -m 755 scripts/install.sh "$bundle/install.sh"
tar -C "$work" -czf "dist/$name.tar.gz" "$name"
echo "已生成 dist/$name.tar.gz"

if ((install)); then
    "$bundle/install.sh" "${2:-}"
else
    echo "安装：tar xzf $name.tar.gz && ./$name/install.sh"
fi
