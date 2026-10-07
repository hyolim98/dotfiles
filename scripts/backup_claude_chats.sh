#!/bin/bash
# Claude 세션 상태와 Redmine 작업 파일을 백업한다.
# 새 서버에서는 restore_claude_chats.sh <이 서버 IP> 로 복원한다.

set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/root/claude-backups}"
mkdir -p "$BACKUP_DIR"

TS=$(date +%Y%m%d-%H%M%S)
CLAUDE_OUT="$BACKUP_DIR/claude-$TS.tar.gz"
REDMINE_OUT="$BACKUP_DIR/redmine-$TS.tar.gz"

cd /root

# 재생성 가능한 캐시와, 다른 도구가 원본을 들고 있는 것은 제외한다.
#   skills      PIE 의 setup-skills.sh 가 원본
#   jobs        작업 산출물 캐시 (80MB+)
#   file-history, daemon.log  로컬 이력·로그
status=0
tar -czf "$CLAUDE_OUT" \
    --exclude='.claude/cache' \
    --exclude='.claude/paste-cache' \
    --exclude='.claude/shell-snapshots' \
    --exclude='.claude/telemetry' \
    --exclude='.claude/statsig' \
    --exclude='.claude/ide' \
    --exclude='.claude/session-env' \
    --exclude='.claude/plugins' \
    --exclude='.claude/backups' \
    --exclude='.claude/.last-cleanup' \
    --exclude='.claude/skills' \
    --exclude='.claude/jobs' \
    --exclude='.claude/file-history' \
    --exclude='.claude/daemon.log' \
    --warning=no-file-changed \
    .claude .claude.json || status=$?

# Claude Code 가 돌고 있으면 .claude 아래 파일이 읽는 중에 바뀐다. tar 는 이때
# exit 1 을 내지만 아카이브 자체는 온전하다. exit 2 이상만 실패로 본다.
if [ "$status" -gt 1 ]; then
    echo "[ERR] Claude 백업 실패 (tar exit $status)" >&2
    exit "$status"
fi
if [ "$status" -eq 1 ]; then
    echo "[warn] 백업 중 일부 파일이 변경됨 (Claude 실행 중) — 아카이브는 사용 가능"
fi

echo "Claude:  $CLAUDE_OUT ($(du -h "$CLAUDE_OUT" | cut -f1))"

# 일감 산출물은 두 곳에 있다. /data/redmine 은 옛 평면 구조, /data/pie/redmine 은
# 현재 쓰는 일감별 디렉터리 구조다. 둘 다 git 밖에 있어 백업이 유일한 사본이다.
# /data 기준 상대경로로 묶어 restore 쪽에서 tar -C /data 한 번으로 풀리게 한다.
redmine_paths=()
for rel in redmine pie/redmine; do
    if [ -d "/data/$rel" ] && [ -n "$(ls -A "/data/$rel" 2>/dev/null)" ]; then
        redmine_paths+=("$rel")
    fi
done

if [ "${#redmine_paths[@]}" -gt 0 ]; then
    status=0
    tar -czf "$REDMINE_OUT" --warning=no-file-changed \
        -C /data "${redmine_paths[@]}" || status=$?
    if [ "$status" -gt 1 ]; then
        echo "[ERR] Redmine 백업 실패 (tar exit $status)" >&2
        exit "$status"
    fi
    echo "Redmine: $REDMINE_OUT ($(du -h "$REDMINE_OUT" | cut -f1)) — ${redmine_paths[*]}"
else
    echo "Redmine: [skip] /data/redmine, /data/pie/redmine 모두 비어있음"
fi

cat <<EOF

복원: 새 서버에서
  bash ~/dotfiles/scripts/restore_claude_chats.sh $(hostname -I 2>/dev/null | awk '{print $1}')
EOF
