#!/bin/sh
# Flow Expert - macOS/Linux one-click deployment and guided onboarding.
# The only user-facing macOS/Linux script. It prompts for the host, installs
# missing Python/Pillow via official channels into user/private locations,
# downloads the GitHub Release, verifies SHA256, then calls the package's own
# onboard.py. It never modifies, stops or restarts host main programs/configs.
set -eu
PYTHONUTF8=1
PYTHONIOENCODING=utf-8
export PYTHONUTF8 PYTHONIOENCODING
VERSION=${FLOW_EXPERT_VERSION:-0.2.1}
TARGET=${FLOW_EXPERT_TARGET:-}
ASSET="flow-expert-${VERSION}.zip"
SHA256=${FLOW_EXPERT_SHA256:-}
ARTIFACT_MANIFEST_NAME=${FLOW_EXPERT_ARTIFACT_MANIFEST_NAME:-}
ARTIFACT_MANIFEST_SHA256=${FLOW_EXPERT_ARTIFACT_MANIFEST_SHA256:-}
URL=${FLOW_EXPERT_PACKAGE_URL:-"https://github.com/Eagle-Yin/flow-expert/releases/download/v${VERSION}/${ASSET}"}
REPO=${FLOW_EXPERT_GITHUB_REPO:-Eagle-Yin/flow-expert}
OS_NAME=${FLOW_EXPERT_OS_NAME:-$(uname -s 2>/dev/null || echo unknown)}
BREW_PREFIX=""
if command -v brew >/dev/null 2>&1; then
  BREW_PREFIX=$(CDPATH= cd -- "$(dirname -- "$(command -v brew)")/.." 2>/dev/null && pwd || true)
fi
TMP=$(mktemp -d "${TMPDIR:-/tmp}/flow-expert-bootstrap.XXXXXX")
trap 'rm -rf "$TMP"' EXIT HUP INT TERM

download_file() {
  url=$1
  out=$2
  n=1
  while [ "$n" -le 5 ]; do
    if command -v curl >/dev/null 2>&1; then
      if curl -fsSL --http1.1 --connect-timeout 20 --max-time 300 --retry 2 --retry-delay 2 -o "$out" "$url"; then
        return 0
      fi
    else
      pybin=${RUNPY:-${PY:-python3}}
      if "$pybin" -c 'import sys,urllib.request; urllib.request.urlretrieve(sys.argv[1],sys.argv[2])' "$url" "$out"; then
        return 0
      fi
    fi
    echo "[下载] 第$n次下载失败，2秒后重试：$url" >&2
    n=$((n+1))
    sleep 2
  done
  return 1
}

echo ""
echo "================================================================"
echo "  流程专家 Flow Expert - macOS/Linux 一键安装 + 自检 + 屏幕引导"
echo "  本脚本只写流程专家自身目录和临时目录，不修改任何宿主主程序。"
echo "================================================================"
if [ -z "$TARGET" ]; then
  if [ -r /dev/tty ]; then
    {
      echo ""
      echo "请选择要部署的宿主环境（输入数字后回车）："
      echo "  [1] 飞书客户端内置“豆包工作”模块（在线文档推荐；不要独立豆包桌面App）"
      echo "  [2] DSH"
      echo "  [3] Hermes"
      printf "请输入 1、2 或 3: "
    } > /dev/tty
    IFS= read -r choice < /dev/tty || choice=""
    case "$choice" in
      1) TARGET=doubao ;;
      2) TARGET=dsh ;;
      3) TARGET=hermes ;;
      *) echo "[ERROR] 无效选择，请重新运行并输入 1、2 或 3。" >&2; exit 2 ;;
    esac
  else
    echo "[ERROR] 非交互环境请在命令前设置 FLOW_EXPERT_TARGET=doubao|dsh|hermes" >&2
    exit 2
  fi
fi
case "$TARGET" in dsh|hermes|doubao) ;; *) echo "FLOW_EXPERT_TARGET must be dsh|hermes|doubao" >&2; exit 2;; esac

find_python() {
  for c in \
    "${FLOW_EXPERT_PYTHON:-}" \
    "${BREW_PREFIX:+$BREW_PREFIX/bin/python3.13}" \
    "${BREW_PREFIX:+$BREW_PREFIX/bin/python3}" \
    "${BREW_PREFIX:+$BREW_PREFIX/opt/python@3.13/bin/python3.13}" \
    /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3 \
    /opt/homebrew/opt/python@3.13/bin/python3.13 \
    /usr/local/bin/python3.13 /usr/local/bin/python3 \
    /usr/local/opt/python@3.13/bin/python3.13 \
    /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
    python3 python; do
    [ -n "$c" ] || continue
    if [ -x "$c" ] || command -v "$c" >/dev/null 2>&1; then
      if "$c" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' >/dev/null 2>&1; then
        printf '%s\n' "$c"; return 0
      fi
    fi
  done
  return 1
}

PY=$(find_python || true)
if [ -z "$PY" ]; then
  echo "[依赖] 未检测到 Python 3.10+（流程专家运行必需），正在引导安装官方 Python..."
  if [ "$OS_NAME" = "Darwin" ]; then
    if command -v brew >/dev/null 2>&1; then
      echo "[依赖] 检测到 Homebrew，优先安装成熟版本 python@3.13"
      if ! brew install python@3.13; then
        echo "[依赖] python@3.13 安装未成功，尝试 Homebrew 当前官方 python..."
        brew install python || echo "[依赖] Homebrew 安装未成功，将改用 python.org 官方安装器。"
      fi
      hash -r 2>/dev/null || true
      if [ -n "$BREW_PREFIX" ]; then PATH="$BREW_PREFIX/bin:$PATH"; export PATH; fi
      PY=$(find_python || true)
    fi
    if [ -z "$PY" ]; then
      PKG_URL="https://www.python.org/ftp/python/3.13.1/python-3.13.1-macos11.pkg"
      PKG="$TMP/Python-3.13.1.pkg"
      echo "[依赖] 下载 python.org 官方安装器：$PKG_URL"
      download_file "$PKG_URL" "$PKG" || { echo "[DEPENDENCY_MISSING] 官方Python安装器下载失败，请检查网络后重试，或访问 https://www.python.org/downloads/macos/ 手动安装 Python 3.10+。" >&2; exit 2; }
      echo "[依赖] 即将打开官方Python安装包，请在官方安装器中完成安装（不会修改宿主主程序）。"
      open "$PKG" || true
      if [ -r /dev/tty ]; then
        printf "完成官方Python安装后，回到本终端按 Enter 重试..." > /dev/tty
        IFS= read -r _dummy < /dev/tty || true
      else
        echo "[DEPENDENCY_MISSING] 请先完成官方Python安装，然后重新运行本脚本。" >&2; exit 2
      fi
      PY=$(find_python || true)
    fi
  fi
fi
if [ -z "$PY" ]; then
  echo "[DEPENDENCY_MISSING] 仍无法找到 Python 3.10+。macOS请从 https://www.python.org/downloads/macos/ 安装官方 Python（或 brew install python），然后重新运行本脚本。" >&2
  exit 2
fi
echo "[依赖] Python 3.10+ 可用：$PY"

# Private environment owned by Flow Expert; never installs into host main apps.
VENV=${FLOW_EXPERT_VENV:-$HOME/.flow-expert/python-env}
RUNPY="$PY"
if [ "$OS_NAME" = "Darwin" ] || [ "$OS_NAME" = "Linux" ]; then
  if [ ! -x "$VENV/bin/python" ]; then
    echo "[依赖] 创建流程专家私有Python环境：$VENV"
    "$PY" -m venv --system-site-packages "$VENV" 2>/dev/null || true
  fi
  if [ -x "$VENV/bin/python" ]; then RUNPY="$VENV/bin/python"; fi
fi
if ! "$RUNPY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' >/dev/null 2>&1; then
  echo "[DEPENDENCY_MISSING] 流程专家私有Python环境不可用。请删除后重试：rm -rf \"$VENV\"" >&2; exit 2
fi
if ! "$RUNPY" -c 'import PIL' >/dev/null 2>&1; then
  echo "[依赖] 缺少 Pillow（流程图渲染必需），正在安装到流程专家Python环境..."
  if [ "$RUNPY" = "$VENV/bin/python" ]; then
    "$RUNPY" -m pip install --upgrade --disable-pip-version-check "Pillow>=9.0" || true
  else
    "$RUNPY" -m pip install --user --upgrade --disable-pip-version-check "Pillow>=9.0" || true
  fi
  if ! "$RUNPY" -c 'import PIL' >/dev/null 2>&1; then
    echo "[DEPENDENCY_MISSING] Pillow 自动安装失败。请检查网络后重跑，或执行：'$RUNPY' -m pip install --upgrade Pillow" >&2
    exit 3
  fi
fi
echo "[依赖] Pillow 可用；流程专家使用Python：$RUNPY"

if [ "$VERSION" = "latest" ] || [ -z "$VERSION" ]; then
  echo "[下载] 解析GitHub最新Release：$REPO"
  RESOLVED=$("$RUNPY" -c 'import json,sys,urllib.request; req=urllib.request.Request("https://api.github.com/repos/"+sys.argv[1]+"/releases/latest",headers={"User-Agent":"flow-expert-bootstrap","Accept":"application/vnd.github+json"}); rel=json.load(urllib.request.urlopen(req,timeout=30)); a=next(x for x in rel["assets"] if str(x.get("name","")).startswith("flow-expert-") and str(x.get("name","")).endswith(".zip")); print(rel["tag_name"]); print(a["name"]); print(a["browser_download_url"])' "$REPO") || { echo "GitHub Release latest resolve failed" >&2; exit 2; }
  TAG=$(printf '%s\n' "$RESOLVED" | sed -n '1p')
  ASSET=$(printf '%s\n' "$RESOLVED" | sed -n '2p')
  URL=$(printf '%s\n' "$RESOLVED" | sed -n '3p')
  case "$TAG" in v*) VERSION=${TAG#v};; *) VERSION=$TAG;; esac
fi
if [ -z "$SHA256" ] || [ "$SHA256" = "RELEASE_SHA256_PLACEHOLDER" ]; then
  SUMS_URL="${URL%/*}/SHA256SUMS.txt"
  echo "[校验] 获取SHA256SUMS：$SUMS_URL"
  SUMS="$TMP/SHA256SUMS.txt"
  download_file "$SUMS_URL" "$SUMS" || { echo "SHA256SUMS下载失败：$SUMS_URL" >&2; exit 2; }
  SHA256=$("$RUNPY" -c 'import sys; name=sys.argv[2]; lines=open(sys.argv[1],encoding="utf-8").read().splitlines(); print(next((p[0] for p in (l.split() for l in lines) if len(p)>=2 and p[1].lstrip("*")==name),""))' "$SUMS" "$ASSET")
fi
if [ -z "$SHA256" ]; then
  echo "Release checksum is not pinned and SHA256SUMS.txt has no digest for $ASSET. Use a published Release whose bootstrap/assets are fixed, or set FLOW_EXPERT_PACKAGE_URL and FLOW_EXPERT_SHA256 to the exact reviewed artifact." >&2
  exit 2
fi
ZIP="$TMP/$ASSET"
echo "[下载] $URL"
download_file "$URL" "$ZIP" || { echo "[下载] 安装包下载失败：$URL" >&2; exit 2; }
ACTUAL=$("$RUNPY" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$ZIP")
if [ "$ACTUAL" != "$SHA256" ]; then echo "SHA256 mismatch: expected $SHA256 actual $ACTUAL" >&2; exit 2; fi
echo "[校验] SHA256通过：$ACTUAL"
# R3 bind input: onboard requires the external R1 manifest next to the ZIP.
# Published installers pin both identity and digest; missing/tampered assets
# fail closed before the onboarding installer can stage any runtime changes.
if [ -n "$ARTIFACT_MANIFEST_NAME" ] || [ -n "$ARTIFACT_MANIFEST_SHA256" ]; then
  case "$ARTIFACT_MANIFEST_NAME" in
    flow-expert-*.artifact.json) ;;
    *) echo "固定制品清单名称无效，拒绝安装" >&2; exit 2 ;;
  esac
  case "$ARTIFACT_MANIFEST_SHA256" in
    *[!0-9a-f]*|"") echo "固定制品清单SHA256无效，拒绝安装" >&2; exit 2 ;;
  esac
  [ "${#ARTIFACT_MANIFEST_SHA256}" -eq 64 ] || { echo "固定制品清单SHA256长度无效，拒绝安装" >&2; exit 2; }
  MANIFEST="$TMP/$ARTIFACT_MANIFEST_NAME"
  MANIFEST_URL="${URL%/*}/$ARTIFACT_MANIFEST_NAME"
  download_file "$MANIFEST_URL" "$MANIFEST" || { echo "制品清单下载失败：$MANIFEST_URL" >&2; exit 2; }
  ACTUAL_MANIFEST=$("$RUNPY" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$MANIFEST")
  if [ "$ACTUAL_MANIFEST" != "$ARTIFACT_MANIFEST_SHA256" ]; then echo "manifest SHA256 mismatch: expected $ARTIFACT_MANIFEST_SHA256 actual $ACTUAL_MANIFEST" >&2; exit 2; fi
  echo "[校验] 制品清单SHA256通过：$ACTUAL_MANIFEST"
fi
"$RUNPY" -c 'import sys,zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' "$ZIP" "$TMP/pkg"
if [ ! -f "$TMP/pkg/deploy/onboard.py" ]; then
  echo "发行包缺少deploy/onboard.py，拒绝绕过统一引导入口" >&2
  exit 2
fi
set +e
INTERACTIVE=0
if [ -t 1 ] && [ -r /dev/tty ] && [ "${FLOW_EXPERT_NO_WAIT:-0}" != "1" ]; then INTERACTIVE=1; fi
if [ "$INTERACTIVE" = "1" ]; then
  FLOW_EXPERT_PREFIX=${FLOW_EXPERT_PREFIX:-"$HOME/.flow-expert/$TARGET"} "$RUNPY" "$TMP/pkg/deploy/onboard.py" --target "$TARGET" --package "$ZIP"
else
  FLOW_EXPERT_PREFIX=${FLOW_EXPERT_PREFIX:-"$HOME/.flow-expert/$TARGET"} "$RUNPY" "$TMP/pkg/deploy/onboard.py" --target "$TARGET" --package "$ZIP" --no-wait
fi
STATUS=$?
set -e
exit "$STATUS"
