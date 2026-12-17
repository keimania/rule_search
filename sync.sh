#!/usr/bin/env bash
# 한국거래소 법무포털(rule.krx.co.kr) 수동 동기화 스크립트 (한국 IP 로컬 실행용)
# - 기본 실행: 공개 KRX 규정 전체 최신 개정본을 로컬 SQLite + Supabase에 동기화
# - --push: 동기화 후 regulation_master.db가 변경되었고 90MB 미만이면 해당 파일만 Git 커밋·푸시
# - 그 외 인자는 scripts/crawl_krx.py로 그대로 전달
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
  PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
elif [ -x "$SCRIPT_DIR/venv/bin/python" ]; then
  PYTHON_BIN="$SCRIPT_DIR/venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3)"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python)"
else
  echo "❌ Python3를 찾을 수 없습니다." >&2
  exit 1
fi

DO_PUSH=0
SHOW_HELP=0
HAS_SCOPE=0
HAS_REG=0
HAS_HISTORY=0
HAS_LIST=0
FORWARD_ARGS=()

for arg in "$@"; do
  case "$arg" in
    --push)
      DO_PUSH=1
      ;;
    -h|--help)
      SHOW_HELP=1
      FORWARD_ARGS+=("$arg")
      ;;
    --scope|--scope=*)
      HAS_SCOPE=1
      FORWARD_ARGS+=("$arg")
      ;;
    --reg|--reg=*)
      HAS_REG=1
      FORWARD_ARGS+=("$arg")
      ;;
    --history|--history=*)
      HAS_HISTORY=1
      FORWARD_ARGS+=("$arg")
      ;;
    --list)
      HAS_LIST=1
      FORWARD_ARGS+=("$arg")
      ;;
    *)
      FORWARD_ARGS+=("$arg")
      ;;
  esac
done

if [ "$SHOW_HELP" -eq 1 ]; then
  cat <<'EOF'
사용법: ./sync.sh [--push] [scripts/crawl_krx.py 옵션...]

설명:
  rule.krx.co.kr은 해외 IP를 차단하므로 GitHub Actions 대신 한국 IP 로컬 환경에서
  필요할 때 수동으로 실행합니다. (로컬 SQLite + Supabase 동시 동기화)

예시:
  ./sync.sh                                    # 공개 규정 전체 최신본 동기화 (DB만 갱신)
  ./sync.sh --push                             # 동기화 후 변경된 regulation_master.db 커밋·푸시
  ./sync.sh --list                             # 포털 공개 규정 목록만 확인
  ./sync.sh --scope core --history latest      # 핵심 24개 규정 최신본만 동기화
  ./sync.sh --reg "시장감시규정" --history all  # 특정 규정 과거 전체 연혁 동기화

--- crawl_krx.py 상세 옵션 ---
EOF
  exec "$PYTHON_BIN" scripts/crawl_krx.py --help
fi

CMD=("$PYTHON_BIN" scripts/crawl_krx.py)
if [ "$HAS_SCOPE" -eq 0 ] && [ "$HAS_REG" -eq 0 ]; then
  CMD+=(--scope all)
fi
if [ "$HAS_HISTORY" -eq 0 ] && [ "$HAS_LIST" -eq 0 ]; then
  CMD+=(--history latest)
fi
if [ "${#FORWARD_ARGS[@]}" -gt 0 ]; then
  CMD+=("${FORWARD_ARGS[@]}")
fi

"${CMD[@]}"

if [ "$HAS_LIST" -eq 1 ]; then
  exit 0
fi

if [ -f regulation_master.db ] && ! git diff --quiet HEAD -- regulation_master.db; then
  DB_BYTES="$("$PYTHON_BIN" -c "import os; print(os.path.getsize('regulation_master.db'))")"
  if [ "$DO_PUSH" -eq 1 ]; then
    if [ "$DB_BYTES" -lt 94371840 ]; then
      git add regulation_master.db
      git commit -m "chore: KRX 규정 수동 동기화 DB 반영" -- regulation_master.db
      git push origin main
    else
      echo "⚠️ regulation_master.db (${DB_BYTES} bytes)가 GitHub 90MB 안전 한도를 초과하여 Git 푸시를 건너뜁니다. (Supabase/로컬 DB는 동기화 완료)"
    fi
  else
    echo "💡 regulation_master.db가 갱신되었습니다. GitHub에도 백업을 반영하려면 './sync.sh --push' 또는 git commit/push를 실행하세요."
  fi
elif [ "$DO_PUSH" -eq 1 ]; then
  echo "ℹ️ regulation_master.db 변경 사항이 없어 Git 커밋·푸시를 건너뜁니다."
fi
