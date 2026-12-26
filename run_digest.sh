#!/bin/bash
# AI Daily Digest：爬取 → 按需启 Ubuntu/LLM → 生成日报和/或公司博客 → 关机 → 发飞书
#   bash run_digest.sh           两者都跑
#   bash run_digest.sh --daily   只跑 AI 日报（先启动 Ubuntu）
#   bash run_digest.sh --blogs   只跑 AI 公司博客（先启动 Ubuntu）
#   bash run_digest.sh --titles  只把已保存博客的英文标题译成中文（先启动 Ubuntu）
#   bash run_digest.sh --clippings  只翻译日报剪藏里的英文标题和未译正文（先启动 Ubuntu）
set -euo pipefail

# .zshrc removed: causes unbound variable errors under set -euo pipefail
# Environment is set up explicitly below instead
export PATH="$HOME/.local/bin:$HOME/.bun/bin:$PATH"

# 加载 .zshrc 中的环境变量（临时关闭 unbound variable 检查）
if [ -f "$HOME/.zshrc" ]; then
  set +u
  source "$HOME/.zshrc"
  set -u
fi

PIPELINE_DIR="${PIPELINE_DIR:-$HOME/Documents/PycharmProject/Video-Article-Generator}"
DIGEST_DIR="/Users/zhou/Documents/PycharmProject/ai-daily-digest"
UBUNTU_HOST="${AI_UBUNTU_HOST:-192.168.110.38}"

# 云端千问读 OPENAI_*，七牛云读 QINIUYUN_*。交互式 shell 没带上时，从 ~/.zshrc 补齐。
_zshrc_assign() {
  local name="$1" line
  [ -f "$HOME/.zshrc" ] || return 0
  line=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${name}=" "$HOME/.zshrc" | tail -1 || true)
  [ -n "$line" ] || return 0
  printf '%s' "$line" | sed -E "s/^[^=]*=//; s/^[[:space:]]*//; s/[[:space:]]*$//; s/^[\"']//; s/[\"']$//"
}
[ -n "${OPENAI_API_KEY:-}" ] || OPENAI_API_KEY="$(_zshrc_assign OPENAI_API_KEY)"
[ -n "${OPENAI_API_BASE:-}" ] || OPENAI_API_BASE="$(_zshrc_assign OPENAI_API_BASE)"
[ -n "${OPENAI_MODEL:-}" ] || OPENAI_MODEL="$(_zshrc_assign OPENAI_MODEL)"
[ -n "${QINIUYUN_API_KEY:-}" ] || QINIUYUN_API_KEY="$(_zshrc_assign QINIUYUN_API_KEY)"
[ -n "${QINIUYUN_API_BASE:-}" ] || QINIUYUN_API_BASE="$(_zshrc_assign QINIUYUN_API_BASE)"
[ -n "${QINIUYUN_MODEL:-}" ] || QINIUYUN_MODEL="$(_zshrc_assign QINIUYUN_MODEL)"
export OPENAI_API_KEY OPENAI_API_BASE OPENAI_MODEL
export QINIUYUN_API_KEY QINIUYUN_API_BASE QINIUYUN_MODEL
_cloud_key="$OPENAI_API_KEY"
_cloud_base="$OPENAI_API_BASE"
_cloud_model="$OPENAI_MODEL"
_qiniu_key="$QINIUYUN_API_KEY"
_qiniu_base="$QINIUYUN_API_BASE"
_qiniu_model="$QINIUYUN_MODEL"

if [ -f "$PIPELINE_DIR/mac/.env" ]; then
  # shellcheck disable=SC1091
  set -a; source "$PIPELINE_DIR/mac/.env"; set +a
  KEY=$(grep '^LITELLM_MASTER_KEY=' "$PIPELINE_DIR/mac/.env" | cut -d= -f2- || true)
fi
# mac/.env 里的 OPENAI_API_KEY 是本地 LiteLLM，云端配置以启动前的 OPENAI_* / QINIUYUN_* 为准
[ -n "$_cloud_key" ] && export OPENAI_API_KEY="$_cloud_key"
[ -n "$_cloud_base" ] && export OPENAI_API_BASE="$_cloud_base"
[ -n "$_cloud_model" ] && export OPENAI_MODEL="$_cloud_model"
[ -n "$_qiniu_key" ] && export QINIUYUN_API_KEY="$_qiniu_key"
[ -n "$_qiniu_base" ] && export QINIUYUN_API_BASE="$_qiniu_base"
[ -n "$_qiniu_model" ] && export QINIUYUN_MODEL="$_qiniu_model"
unset _cloud_key _cloud_base _cloud_model _qiniu_key _qiniu_base _qiniu_model

# 本地翻译模型单独配置。博客翻译走 Hy-MT2 1.8B（:8010），不覆盖云端 OPENAI_*。
export LOCAL_LLM_MODEL="hy-mt2-1.8b"
export LOCAL_LLM_API_KEY="${KEY:-${LITELLM_MASTER_KEY:-sk-litellm-local}}"

# .env 里空值不覆盖默认
export AI_UBUNTU_HOST="${AI_UBUNTU_HOST:-$UBUNTU_HOST}"
export AI_UBUNTU_USER="${AI_UBUNTU_USER:-zhou}"
export AI_PC_MAC_ADDRESS="${AI_PC_MAC_ADDRESS:-74:56:3c:3f:2a:4d}"
[ -z "$AI_PC_MAC_ADDRESS" ] && export AI_PC_MAC_ADDRESS="74:56:3c:3f:2a:4d"
UBUNTU_HOST="$AI_UBUNTU_HOST"
export LOCAL_LLM_API_BASE="http://${UBUNTU_HOST}:8010/v1"
_channels="本地翻译 ${LOCAL_LLM_MODEL}"
if [ -n "${OPENAI_API_KEY:-}" ] && [ -n "${OPENAI_API_BASE:-}" ]; then
  _channels="${_channels} + 云端评分 ${OPENAI_MODEL:-qwen} (${OPENAI_API_BASE})"
fi
if [ -n "${QINIUYUN_API_KEY:-}" ] && [ -n "${QINIUYUN_API_BASE:-}" ] && [ -n "${QINIUYUN_MODEL:-}" ]; then
  _channels="${_channels} + 七牛云翻译 ${QINIUYUN_MODEL} (${QINIUYUN_API_BASE})"
fi
echo "[digest] 模型通道: ${_channels}"
unset _channels

REMOTE_GPU="$PIPELINE_DIR/mac/scripts/remote-gpu.sh"
REMOTE_POWER="$PIPELINE_DIR/mac/scripts/remote-power.sh"
LLM_HEALTH="http://${UBUNTU_HOST}:8010/health"
LLM_MODELS="http://${UBUNTU_HOST}:8010/v1/models"
LLM_MODEL_NAME="${LOCAL_LLM_MODEL}"

llm_ready() {
  [ "$(curl -sS --connect-timeout 2 --max-time 5 -o /dev/null -w '%{http_code}' "$LLM_HEALTH" 2>/dev/null || true)" = "200" ] || return 1
  local n
  n=$(curl -sS --connect-timeout 2 --max-time 5 "$LLM_MODELS" 2>/dev/null | python3 -c "import sys,json; print(len(json.load(sys.stdin).get('data',[])))" 2>/dev/null || echo 0)
  [ "${n:-0}" -gt 0 ]
}

# 唤醒 Ubuntu + 启动 LLM（由 digest.ts 在评分前通过 DIGEST_ENSURE_LLM_CMD 调用）
ensure_llm() {
  if llm_ready; then
    echo "[digest] LLM 已就绪，跳过启动"
    return 0
  fi

  echo "[digest] 唤醒 Ubuntu..."
  bash "$REMOTE_POWER" on

  echo "[digest] 等待 Ubuntu 上线..."
  for _ in $(seq 1 12); do
    if bash "$REMOTE_POWER" status 2>/dev/null | grep -qi online; then
      echo "[digest] Ubuntu 已上线"
      break
    fi
    sleep 10
  done
  bash "$REMOTE_POWER" status 2>/dev/null | grep -qi online || {
    echo "[digest] 错误: Ubuntu 未能上线"
    return 1
  }

  echo "[digest] 启动翻译模型 ${LLM_MODEL_NAME}..."
  bash "$REMOTE_GPU" start "$LLM_MODEL_NAME"

  echo "[digest] 等待翻译模型加载..."
  for _ in $(seq 1 18); do
    if llm_ready; then
      echo "[digest] 翻译模型已就绪: ${LLM_MODEL_NAME}"
      return 0
    fi
    sleep 10
  done
  echo "[digest] 错误: 翻译模型加载超时 (${LLM_MODEL_NAME})"
  return 1
}

# 停止 LLM + 关闭 Ubuntu
stop_llm() {
  echo "[digest] 停止 GPU/LLM..."
  bash "$REMOTE_GPU" stop || true
  echo "[digest] 关闭 Ubuntu..."
  bash "$REMOTE_POWER" off || true

  echo "[digest] 等待 Ubuntu 关机..."
  for i in $(seq 1 18); do
    # status 在线打印 online；连不上或 offline 视为已关机
    if ! bash "$REMOTE_POWER" status 2>/dev/null | grep -qi online; then
      echo "[digest] Ubuntu 已关机"
      return 0
    fi
    if [ "$i" -eq 18 ]; then
      echo "[digest] 警告: Ubuntu 可能未完全关机"
      return 0
    fi
    sleep 5
  done
}

# 供 digest.ts 子进程调用：bash run_digest.sh --ensure-llm
# 这个入口不能注册关机陷阱，否则子进程退出会把 Ubuntu 关掉
if [ "${1:-}" = "--ensure-llm" ]; then
  ensure_llm
  exit $?
fi

usage() {
  echo "用法: bash run_digest.sh [--daily | --blogs | --titles | --clippings]"
  echo "  (无参数)  先跑 AI 日报，再跑 AI 公司博客，结束后关机"
  echo "  --daily   只跑 AI 日报。会先启动 Ubuntu 服务，结束后关机"
  echo "  --blogs   只跑 AI 公司博客爬取和翻译。会先启动 Ubuntu 服务，结束后关机"
  echo "  --titles  只扫描已保存的公司博客，把英文标题译成中文。会先启动 Ubuntu 服务，结束后关机"
  echo "  --clippings  只扫描日报剪藏，把英文标题和未译正文一次性译成中文。会先启动 Ubuntu 服务，结束后关机"
}

MODE="${1:-all}"
case "$MODE" in
  --daily|daily) MODE=daily ;;
  --blogs|blogs) MODE=blogs ;;
  --titles|titles) MODE=titles ;;
  --clippings|clippings) MODE=clippings ;;
  --help|-h) usage; exit 0 ;;
  all) ;;
  *)
    echo "[digest] 未知命令: $MODE"
    usage
    exit 1
    ;;
esac

DATE=$(date +%Y%m%d)
OUTPUT_FILE="/tmp/${DATE}-RSS简报.md"
OBSIDIAN_PATH="/Users/zhou/Documents/PycharmProject/my-kb/raw/clippings/${DATE}-RSS简报.md"
export DIGEST_ENSURE_LLM_CMD="bash \"$DIGEST_DIR/run_digest.sh\" --ensure-llm"
DIGEST_STATUS=0
BLOG_STATUS=0
TITLE_STATUS=0
CLIP_STATUS=0

STOPPED=0
cleanup() {
  [ "$STOPPED" -eq 1 ] && return
  STOPPED=1
  stop_llm
}
trap cleanup EXIT

run_daily() {
  cd "$DIGEST_DIR"
  echo "[digest] 开始生成 AI 日报..."
  set +e
  npx -y bun run scripts/digest.ts --hours 24 --top-n 30 --lang zh --output "$OUTPUT_FILE"
  DIGEST_STATUS=$?
  set -e
}

run_blogs() {
  cd "$DIGEST_DIR"
  echo "[digest] 开始抓取 AI 公司博客..."
  set +e
  (cd "$DIGEST_DIR/company-blogs" && python3 -m digest run)
  BLOG_STATUS=$?
  set -e
  if [ "$BLOG_STATUS" -ne 0 ]; then
    echo "[digest] 警告: 公司博客抓取失败 (exit=$BLOG_STATUS)"
  fi
}

# 分开运行时先把 Ubuntu 和本地模型拉起来。一起跑时仍由日报在评分前启动。
run_py() {
  local label=$1 command=$2
  cd "$DIGEST_DIR"
  echo "[digest] 开始${label}..."
  set +e
  (cd "$DIGEST_DIR/company-blogs" && python3 -m digest "$command")
  local status=$?
  set -e
  if [ "$status" -ne 0 ]; then
    echo "[digest] 警告: ${label}未全部完成 (exit=$status)"
  fi
  return "$status"
}

if [ "$MODE" = "daily" ] || [ "$MODE" = "blogs" ] || [ "$MODE" = "titles" ] || [ "$MODE" = "clippings" ]; then
  ensure_llm
fi

case "$MODE" in
  daily) run_daily ;;
  blogs) run_blogs ;;
  titles) run_py "翻译已保存博客的英文标题" titles || TITLE_STATUS=$? ;;
  clippings) run_py "翻译日报剪藏里的英文标题和正文" clippings || CLIP_STATUS=$? ;;
  all)
    run_daily
    run_blogs
    ;;
esac

# 任务结束后再关机，不因飞书超时拖住 Ubuntu
cleanup
trap - EXIT

send_feishu() {
  local body="$1"
  local target="${HERMES_FEISHU_TARGET:-}"
  if [ -z "$target" ]; then
    echo "[digest] 警告: 未设置 HERMES_FEISHU_TARGET，跳过飞书"
    return 0
  fi
  set +e
  if command -v timeout >/dev/null 2>&1; then
    timeout "${HERMES_SEND_TIMEOUT_SEC:-90}" hermes send --to "$target" "$body" -q
  else
    hermes send --to "$target" "$body" -q
  fi
  local status=$?
  set -e
  return "$status"
}

if [ "$MODE" = "daily" ] || [ "$MODE" = "all" ]; then
  if [ -f "$OUTPUT_FILE" ]; then
    mv "$OUTPUT_FILE" "$OBSIDIAN_PATH"
    content=$(
      sed '/^## 📊 数据概览/,$d; /^|/d; /^```mermaid/,/^```$/d; /<details>/,/<\/details>/d' "$OBSIDIAN_PATH" \
      | head -c 3500
    )
    echo "[digest] 发送飞书（RSS 简报）..."
    if ! send_feishu "${content}

...

*完整报告已保存到 Obsidian: Clippings/${DATE}-RSS简报.md*"; then
      echo "[digest] 警告: RSS 飞书发送失败或超时（报告已在 Obsidian）"
    fi
  elif [ "$DIGEST_STATUS" -ne 0 ]; then
    echo "[digest] 警告: digest 失败 (exit=$DIGEST_STATUS)"
  fi
fi

echo "[digest] 所有任务完成"
case "$MODE" in
  blogs) exit "$BLOG_STATUS" ;;
  titles) exit "$TITLE_STATUS" ;;
  clippings) exit "$CLIP_STATUS" ;;
esac
exit "$DIGEST_STATUS"
