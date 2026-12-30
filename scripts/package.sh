#!/usr/bin/env bash
# 打包 xsgent：生成 dist/xsgent-<版本>.tar.gz，内含 wheel、带哈希锁定依赖、bootstrap 与 install.sh。
#   scripts/package.sh                打包
#   scripts/package.sh --install      打包后直接装到当前用户（可再跟 extras，如 cpp,langs）
#   scripts/package.sh --managed      打包后按受管目录模式安装到当前用户
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

install_mode=""
case "${1:-}" in
    "") ;;
    --install) install_mode="legacy" ;;
    --managed) install_mode="managed" ;;
    *) sed -n '2,5s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac
if [[ -n "$install_mode" ]]; then shift; fi

version="$(uv version --short)"
name="xsgent-${version}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
bundle="$work/$name"
mkdir -p "$bundle" dist

uv build --quiet --wheel --out-dir "$bundle"
rm -f "$bundle/.gitignore"  # uv 自动生成，不属于安装包

# 1. 兼容旧版 install.sh 的 constraints.txt（无哈希）
uv export --quiet --locked --no-dev --all-extras --no-emit-project --no-hashes --no-header \
    --output-file "$bundle/constraints.txt" >/dev/null

# 2. 0046 受管安装与在线更新使用的按 profile 带哈希锁定依赖文件
uv export --quiet --locked --no-dev --no-emit-project --no-header \
    --output-file "$bundle/requirements-base.txt" >/dev/null
uv export --quiet --locked --no-dev --extra cpp --extra langs --no-emit-project --no-header \
    --output-file "$bundle/requirements-cpp-langs.txt" >/dev/null
uv export --quiet --locked --no-dev --extra web --extra cpp --extra langs --no-emit-project --no-header \
    --output-file "$bundle/requirements-web-cpp-langs.txt" >/dev/null

# 3. 打包 bootstrap 资产（launcher、updater.py、trusted_keys.json、xsgent-updater.service）
if [[ -d packaging/bootstrap ]]; then
    mkdir -p "$bundle/bootstrap"
    install -m 755 packaging/bootstrap/launcher "$bundle/bootstrap/launcher"
    install -m 755 packaging/bootstrap/updater.py "$bundle/bootstrap/updater.py"
    install -m 755 packaging/bootstrap/supervisor.py "$bundle/bootstrap/supervisor.py"
    install -m 644 packaging/bootstrap/trusted_keys.json "$bundle/bootstrap/trusted_keys.json"
    install -m 644 packaging/bootstrap/xsgent-updater.service "$bundle/bootstrap/xsgent-updater.service"
    # A clean checkout's commit is included in the bundle digest. Never label
    # a dirty development build as an exact published commit.
    if command -v git >/dev/null && [[ -d .git || -f .git ]] && \
       [[ -z "$(git status --porcelain)" ]]; then
        build_sha="$(git rev-parse HEAD)"
        if [[ "$build_sha" =~ ^[0-9a-f]{40}$ ]]; then
            printf '%s\n' "$build_sha" > "$bundle/bootstrap/source-commit.txt"
        fi
    fi
fi

# 4. 轮子/哈希预检（若脚本可用）
if [[ -f scripts/release_manifest.py ]]; then
    uv run --no-project --python 3.12 python scripts/release_manifest.py preflight-wheels \
        "$bundle/requirements-base.txt" \
        "$bundle/requirements-cpp-langs.txt" \
        "$bundle/requirements-web-cpp-langs.txt" >/dev/null
fi

install -m 755 scripts/install.sh "$bundle/install.sh"
tar -C "$work" -czf "dist/$name.tar.gz" "$name"
echo "已生成 dist/$name.tar.gz"

if [[ "$install_mode" == "legacy" ]]; then
    "$bundle/install.sh" --legacy "$@"
elif [[ "$install_mode" == "managed" ]]; then
    "$bundle/install.sh" --managed "$@"
else
    echo "安装：tar xzf $name.tar.gz && ./$name/install.sh"
fi
