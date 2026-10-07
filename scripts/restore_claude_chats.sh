#!/bin/bash

set -euo pipefail

OLD_SERVER="${1:-${OLD_SERVER:-}}"
if [ -z "$OLD_SERVER" ]; then
	read -r -p "옛 서버 IP: " OLD_SERVER
fi
if [ -z "$OLD_SERVER" ]; then
	echo "[ERR] OLD_SERVER가 비어있음" >&2
	exit 1
fi

REMOTE_DIR="${REMOTE_DIR:-/root/claude-backups}"

echo "restoring Claude state from $OLD_SERVER..."
LATEST=$(ssh -o StrictHostKeyChecking=accept-new root@"$OLD_SERVER" \
	"ls -1t $REMOTE_DIR/claude-*.tar.gz 2>/dev/null | head -1")
if [ -z "$LATEST" ]; then
	echo "  [WARN] no backup found at $OLD_SERVER:$REMOTE_DIR" >&2
	exit 1
fi

scp "root@$OLD_SERVER:$LATEST" /tmp/
tar -xzf "/tmp/$(basename "$LATEST")" -C /root
chmod 600 /root/.claude/.credentials.json 2>/dev/null || true

TS=$(basename "$LATEST" | sed -n 's/claude-\(.*\)\.tar\.gz/\1/p')
REDMINE_REMOTE="$REMOTE_DIR/redmine-$TS.tar.gz"
if ssh root@"$OLD_SERVER" "test -f $REDMINE_REMOTE" 2>/dev/null; then
	scp "root@$OLD_SERVER:$REDMINE_REMOTE" /tmp/
	RT="/tmp/redmine-$TS.tar.gz"
	mkdir -p /data

	# 아카이브는 /data 기준으로 redmine 과 pie/redmine 을 담는다.
	# PIE 가 아직 clone 되지 않았는데 pie/redmine 을 풀면 /data/pie 가
	# 비어있지 않은 디렉터리가 되어 git clone 이 막힌다
	# (fatal: destination path already exists and is not an empty directory).
	# 그래서 PIE checkout 이 있을 때만 제자리에 풀고, 없으면 따로 받아둔다.
	if tar -tzf "$RT" 2>/dev/null | grep -q '^pie/redmine/' && [ ! -d /data/pie/.git ]; then
		tar -xzf "$RT" -C /data redmine 2>/dev/null || true
		STAGE=/data/pie-redmine-restored
		mkdir -p "$STAGE"
		tar -xzf "$RT" -C "$STAGE" --strip-components=1 pie/redmine
		echo "  restored: $(basename "$LATEST") + $(basename "$REDMINE_REMOTE")"
		echo
		echo "  [!] /data/pie 가 PIE checkout 이 아니어서 일감 산출물을 따로 받아뒀습니다."
		echo "      PIE clone 을 막지 않기 위함입니다. clone 후 옮기세요:"
		echo "        git clone ssh://git@gitlab-dev.piolink.com:2222/hci-pilot/pie.git /data/pie"
		echo "        mv $STAGE/redmine /data/pie/redmine && rmdir $STAGE"
	else
		tar -xzf "$RT" -C /data
		echo "  restored: $(basename "$LATEST") + $(basename "$REDMINE_REMOTE")"
	fi
else
	echo "  restored: $(basename "$LATEST")"
fi
