#!/usr/bin/env bash
# 安装（或升级）xsgent 到当前用户，不需要 root。配置与会话在 ~/.xsgent，不受影响。
#   ./install.sh                    保留兼容的 legacy 安装（当前稳定路径）
#   ./install.sh --managed [extras] 实验性独立新装；不迁移已有安装
#   ./install.sh --legacy  [extras] 使用旧版 uv tool install 模式
#   ./install.sh cpp,langs          同时安装可选组件（cpp、web、langs）
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

mode="legacy"
offline_check_only=0
extras_raw=""
allow_remote=0
migrate=0

while (($# > 0)); do
    case "$1" in
        --managed) mode="managed"; shift ;;
        --legacy) mode="legacy"; shift ;;
        --allow-remote-update) allow_remote=1; shift ;;
        --migrate) migrate=1; mode="managed"; shift ;;
        --offline-check-only) offline_check_only=1; shift ;;
        --help|-h)
            sed -n '2,6s/^# \{0,1\}//p' "$0"
            exit 0
            ;;
        *)
            extras_raw="$1"
            shift
            ;;
    esac
done

wheels=(xsgent-*.whl)
if [[ ! -f "${wheels[0]}" ]]; then
    echo "找不到 wheel：请在解压后的安装包里运行，或在仓库里用 scripts/package.sh --install" >&2
    exit 1
fi
wheel_file="${wheels[0]}"

if [[ "$mode" == "legacy" ]]; then
    if ! command -v uv >/dev/null; then
        echo "需要先安装 uv：https://docs.astral.sh/uv/getting-started/installation/" >&2
        exit 1
    fi
    extras="${extras_raw:+[$extras_raw]}"
    uv tool install --force --reinstall --python '>=3.12' --constraints constraints.txt \
        "./${wheel_file}${extras}"
    bin="$(uv tool dir --bin)"
    "$bin/xsgent" --help >/dev/null
    echo "已安装（legacy）：$bin/xsgent"
    [[ ":$PATH:" == *":$bin:"* ]] || echo "提示：$bin 不在 PATH 里，执行 uv tool update-shell 后重新打开终端"
    if command -v systemctl >/dev/null && systemctl --user is-active --quiet xsgent-web 2>/dev/null; then
        echo "Web 服务仍在运行旧代码，空闲时执行：systemctl --user restart xsgent-web"
    fi
    exit 0
fi

# 受管安装仅开放独立全新安装。现阶段绝不覆盖正在使用的程序、入口或 service。
umask 077
[[ "$(uname -s)" == Linux ]] || { echo "managed 新装仅支持 Linux" >&2; exit 1; }
[[ "$(id -u)" != 0 ]] || { echo "请以普通用户安装" >&2; exit 1; }
data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
managed_root="${XSGENT_MANAGED_ROOT:-$data_home/xsgent}"
bin_dir="${XSGENT_BIN_DIR:-$HOME/.local/bin}"
[[ "$managed_root" == /* && "$bin_dir" == /* ]] || { echo "安装目录必须为绝对路径" >&2; exit 1; }
version="$(echo "$wheel_file" | sed -E 's/^xsgent-([^-]+)-.*$/\1/')"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "非法版本号" >&2; exit 1; }
wheel_sha="$(sha256sum "$wheel_file" | awk '{print $1}')"
ver_dir_name="${version}-${wheel_sha:0:12}"
ver_dir="${managed_root}/versions/${ver_dir_name}"
case "$extras_raw" in
    "") req_file="requirements-base.txt" ;;
    "cpp,langs"|"langs,cpp") req_file="requirements-cpp-langs.txt" ;;
    "web,cpp,langs"|"cpp,langs,web"|"web,langs,cpp"|"cpp,web,langs"|"langs,cpp,web"|"langs,web,cpp")
        req_file="requirements-web-cpp-langs.txt" ;;
    *) echo "managed 仅支持 base、cpp,langs、web,cpp,langs；请使用 --legacy" >&2; exit 1 ;;
esac
for name in launcher updater.py supervisor.py trusted_keys.json xsgent-updater.service; do
    [[ -f "./bootstrap/$name" ]] || { echo "bootstrap 文件缺失：$name" >&2; exit 1; }
done
[[ -f "$req_file" ]] || { echo "缺少带哈希依赖清单：$req_file" >&2; exit 1; }
if ((offline_check_only)); then
    echo "结构预检通过（未安装、未执行 wheel）"
    exit 0
fi
command -v uv >/dev/null || { echo "需要先安装 uv" >&2; exit 1; }
[[ ! -e "$managed_root" && ! -L "$managed_root" ]] || { echo "已有 managed 目录；暂不支持迁移/覆盖" >&2; exit 1; }
prior_entry=""
if [[ -e "$bin_dir/xsgent" || -L "$bin_dir/xsgent" ]]; then
    ((migrate)) || { echo "已有启动入口；先停止所有旧 xsgent 进程后显式 --migrate" >&2; exit 1; }
    [[ -L "$bin_dir/xsgent" ]] || { echo "已有启动入口不是符号链接；需人工迁移" >&2; exit 1; }
    if command -v systemctl >/dev/null && systemctl --user is-active --quiet xsgent-web 2>/dev/null; then
        echo "请先正常停止 xsgent-web，等任务结束" >&2; exit 1
    fi
    prior_entry="$(readlink "$bin_dir/xsgent")"
fi

# 用 mkdir 作为独立新装排他准入。venv 不移动，shebang 指向真正的最终路径。
mkdir -p "$(dirname "$managed_root")" "$bin_dir"
mkdir "$managed_root"
entry_created=0
cleanup() {
    if ((entry_created)); then
        rm -f "$bin_dir/xsgent"
        if [[ -n "$prior_entry" ]]; then ln -s "$prior_entry" "$bin_dir/xsgent"; fi
    fi
    rm -rf -- "$managed_root"
}
trap cleanup EXIT
mkdir -p "$managed_root/bootstrap" "$managed_root/versions" "$managed_root/update/downloads" "$ver_dir"
for name in launcher updater.py supervisor.py; do install -m 700 "./bootstrap/$name" "$managed_root/bootstrap/$name"; done
for name in trusted_keys.json xsgent-updater.service; do install -m 600 "./bootstrap/$name" "$managed_root/bootstrap/$name"; done
# 不执行未锁定源码构建，不回退旧 constraints。
uv_path="$(command -v uv)"
uv_path="$(readlink -f "$uv_path")"
uv venv --quiet --python 3.12 "$ver_dir/.venv"
uv pip install --quiet --python "$ver_dir/.venv/bin/python" --require-hashes --only-binary=:all: -r "$req_file"
uv pip install --quiet --python "$ver_dir/.venv/bin/python" --no-deps "./$wheel_file"
uv pip check --python "$ver_dir/.venv/bin/python"
test "$("$ver_dir/.venv/bin/python" -I -c 'import xsgent; print(xsgent.__version__)')" = "$version"
"$ver_dir/.venv/bin/python" -I -m xsgent --help >/dev/null
build_sha=""
if [[ -f ./bootstrap/source-commit.txt ]]; then
    build_sha="$(cat ./bootstrap/source-commit.txt)"
    [[ "$build_sha" =~ ^[0-9a-f]{40}$ ]] || { echo "非法包提交 SHA" >&2; exit 1; }
fi
"$ver_dir/.venv/bin/python" -I - "$ver_dir" "$ver_dir_name" "$version" "$wheel_sha" "$extras_raw" "$uv_path" "$build_sha" <<'PYEOF'
import json, sys
from datetime import UTC, datetime
from pathlib import Path
path, name, version, digest, extras, uv_path, commit = sys.argv[1:]
receipt = {"schema_version": 1, "install_mode": "managed", "version": version,
           "version_dir": name, "wheel_sha256": digest, "extras": extras.split(",") if extras else [],
           "uv_path": uv_path, "channel": "stable", "installed_at": datetime.now(UTC).isoformat()}
if commit:
    receipt["commit"] = commit
try:
    from xsgent.app.update_lifecycle import CLI_UPDATE_PROTOCOL
except Exception:
    CLI_UPDATE_PROTOCOL = ""
if CLI_UPDATE_PROTOCOL:
    receipt["cli_update_protocol"] = CLI_UPDATE_PROTOCOL
(Path(path) / "install-receipt.json").write_text(json.dumps(receipt) + "\n", encoding="utf-8")
PYEOF
ln -s "versions/$ver_dir_name" "$managed_root/current"
if [[ -n "$prior_entry" ]]; then
    printf '%s\n' "$prior_entry" > "$managed_root/bootstrap/legacy-entry.txt"
    tmp_link="$bin_dir/.xsgent-managed-$$"
    ln -s "$managed_root/bootstrap/launcher" "$tmp_link"
    mv -Tf "$tmp_link" "$bin_dir/xsgent"
else
    ln -s "$managed_root/bootstrap/launcher" "$bin_dir/xsgent"
fi
entry_created=1
if ((allow_remote)); then printf '{"allow_remote_update":true}\n' > "$managed_root/update/policy.json"; fi
"$bin_dir/xsgent" --help >/dev/null
trap - EXIT
echo "已完成实验性 managed 新装：$bin_dir/xsgent（通过稳定启动器运行 Web；正式签名源可用后支持在线升级）"
