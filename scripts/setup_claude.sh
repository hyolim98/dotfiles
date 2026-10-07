#!/bin/bash
# Claude Code 설치 및 설정. 단독 실행 또는 setup_rocky.sh 에서 호출한다.
# 여러 번 실행해도 안전하다.

set -u

# ---------------------------------------------------------------- 설치
# native installer: Node/npm 의존 없이 ~/.local/bin 에 설치하고 자동 업데이트까지 붙는다.
if command -v claude >/dev/null 2>&1; then
	echo "[ok] Claude Code 이미 설치됨 ($(claude --version 2>/dev/null | head -1))"
	if readlink -f "$(command -v claude)" | grep -q node_modules; then
		echo "     npm 설치본입니다. native 로 바꾸려면:"
		echo "       npm rm -g @anthropic-ai/claude-code && bash ~/dotfiles/scripts/setup_claude.sh"
	fi
else
	echo "Claude Code 설치 중..."
	curl -fsSL https://claude.ai/install.sh | bash || {
		echo "[ERROR] Claude Code 설치 실패" >&2
		exit 1
	}
fi

# installer 가 ~/.local/bin 에 두므로 이번 셸에서도 바로 쓰이게 한다
case ":$PATH:" in
	*":$HOME/.local/bin:"*) ;;
	*) export PATH="$HOME/.local/bin:$PATH" ;;
esac

# ---------------------------------------------------------------- 설정
echo "Claude 설정 심링크..."
mkdir -p ~/.claude
# 심링크가 아닌 기존 실파일은 밀지 않고 건너뛴다 (드리프트된 내용 보호)
if [ -f ~/.claude/CLAUDE.md ] && [ ! -L ~/.claude/CLAUDE.md ]; then
	echo "   기존 ~/.claude/CLAUDE.md 는 실파일입니다 — 건드리지 않고 건너뜁니다."
	echo "   dotfiles 로 통일하려면: mv ~/.claude/CLAUDE.md ~/dotfiles/claude/CLAUDE.md && bash ~/dotfiles/scripts/setup_claude.sh"
else
	ln -sfn ~/dotfiles/claude/CLAUDE.md ~/.claude/CLAUDE.md
fi
ln -sfn ~/dotfiles/claude/admin-core  ~/.claude/admin-core

# statusLine (상태줄: ctx · 5h · weekly usage)
ln -sfn ~/dotfiles/claude/statusline-usage.py ~/.claude/statusline-usage.py
python3 - <<'PY'
import json, os
p = os.path.expanduser("~/.claude/settings.json")
try:
    d = json.load(open(p))
except Exception:
    d = {}
d["statusLine"] = {"type": "command", "command": "python3 $HOME/.claude/statusline-usage.py"}
os.makedirs(os.path.dirname(p), exist_ok=True)
json.dump(d, open(p, "w"), indent=2, ensure_ascii=False)
print("[ok] statusLine 을 ~/.claude/settings.json 에 반영")
PY

# Redmine 작업 디렉터리 (일감 .md 파일 위치)
mkdir -p /data/redmine

cat <<'EOF'

[done] Claude Code 준비 완료.

  다음은 필요할 때 직접 실행하세요 (자동으로 하지 않습니다):
    MCP 등록        bash ~/dotfiles/scripts/setup_mcp.sh
    이전 서버 복원  bash ~/dotfiles/scripts/restore_claude_chats.sh <old-server-ip>
    PIE 스킬/MCP    bash /data/pie/scripts/setup-skills.sh --agent claude
                    bash /data/pie/agent/skills/configure-mcp/scripts/setup-mcp.sh --agent claude
EOF
