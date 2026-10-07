# dotfiles

Rocky Linux 서버 초기 셋업용 설정 모음. 모든 스크립트는 여러 번 실행해도 안전하다.

## 구성

| 경로 | 내용 |
|---|---|
| `scripts/setup_rocky.sh` | 패키지 설치, vim/tmux 심링크, bashrc 블록, TMOUT·sshd 설정. 마지막에 Claude 설치 여부를 물어본다 |
| `scripts/setup_claude.sh` | Claude Code 설치(native installer)와 `~/.claude` 설정 심링크, statusLine |
| `scripts/backup_claude_chats.sh` | Claude 세션·크레덴셜·`/data/redmine` 을 `/root/claude-backups` 로 백업 |
| `scripts/restore_claude_chats.sh` | 이전 서버에서 위 백업을 가져와 복원 |
| `claude/CLAUDE.md` | `~/.claude/CLAUDE.md` — 전역 개인 지침 |
| `claude/admin-core/` | `~/.claude/admin-core` — admin-core 디버깅 문서 |
| `claude/statusline-usage.py` | 상태줄 (ctx · 5h · weekly usage) |
| `vimrc`, `tmux.conf` | `~/.vimrc`, `~/.tmux.conf` 심링크 대상 |

## 신규 서버 셋업

```bash
git clone git@github.com:hyolim98/dotfiles.git ~/dotfiles
bash ~/dotfiles/scripts/setup_rocky.sh      # 중간에 Claude 설치 여부를 물어본다
source ~/.bashrc
```

이후 필요한 것만 골라서 실행한다.

```bash
# 이전 서버의 Claude 세션/크레덴셜/Redmine 파일 가져오기
#   (이전 서버에서 먼저: bash ~/dotfiles/scripts/backup_claude_chats.sh)
bash ~/dotfiles/scripts/restore_claude_chats.sh <old-server-ip>

# PIE (POPCON Intelligence Ecosystem) — 스킬·MCP는 PIE 쪽에서 설치한다
bash /data/pie/scripts/setup-skills.sh --agent claude
bash /data/pie/agent/skills/configure-mcp/scripts/setup-mcp.sh --agent claude
```

## 이 repo 가 관리하지 않는 것

- **Claude 스킬** (`~/.claude/skills`) — PIE(`/data/pie/agent/skills`)가 원본이다. `setup-skills.sh` 가 거기로 직접 복사하므로 dotfiles 는 추적하지 않는다.
- **프로젝트 메모리** (`~/.claude/projects/*/memory`) — 각 세션이 직접 관리한다.
- **MCP 서버** — PIE 의 `configure-mcp` 스킬이 담당한다. redmine 외에 kubernetes·openstack·mongodb·mysql·opensearch 등을 에이전트별로 등록하고 POPCON 접속값까지 수집한다.
- **크레덴셜·로컬 상태** (`~/.claude.json`, `.credentials.json`, kubeconfig, SSH key) — 백업 스크립트로만 옮긴다.
