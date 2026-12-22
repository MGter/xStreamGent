#!/usr/bin/env bash
# 安装（或升级）xsgent 到当前用户，不需要 root。配置与会话在 ~/.xsgent，不受影响。
#   ./install.sh              基本安装
#   ./install.sh cpp,langs    同时安装可选组件（cpp、web、langs：各语言的语法解析）
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

if ! command -v uv >/dev/null; then
    echo "需要先安装 uv：https://docs.astral.sh/uv/getting-started/installation/" >&2
    exit 1
fi
wheels=(xsgent-*.whl)
if [[ ! -f "${wheels[0]}" ]]; then
    echo "找不到 wheel：请在解压后的安装包里运行，或在仓库里用 scripts/package.sh --install" >&2
    exit 1
fi
extras="${1:+[$1]}"
# 版本号可能没变但内容变了：--reinstall 确保装的是这个包里的代码
uv tool install --force --reinstall --python '>=3.12' --constraints constraints.txt \
    "./${wheels[0]}$extras"

bin="$(uv tool dir --bin)"
"$bin/xsgent" --help >/dev/null
echo "已安装：$bin/xsgent"
[[ ":$PATH:" == *":$bin:"* ]] || echo "提示：$bin 不在 PATH 里，执行 uv tool update-shell 后重新打开终端"
if command -v systemctl >/dev/null && systemctl --user is-active --quiet xsgent-web 2>/dev/null; then
    echo "Web 服务仍在运行旧代码，空闲时执行：systemctl --user restart xsgent-web"
fi
