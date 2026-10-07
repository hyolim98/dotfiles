#!/bin/bash
# Rocky Linux 신규 서버 초기 셋업. 여러 번 실행해도 안전하다.
# 사용: bash scripts/setup_rocky.sh

set -u

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---------------------------------------------------------------- 패키지
echo "== repo 활성화"
dnf install -y epel-release
dnf makecache

echo "== 패키지 설치 (git tmux vim gcc fd ctags)"
dnf install -y git tmux vim gcc fd-find ctags || true

# Node.js 20: MCP 서버가 npx 로 돌고 global fetch 가 필요하다 (Node 18+)
if ! command -v node >/dev/null 2>&1; then
	echo "== Node.js 20 설치"
	dnf module reset  -y nodejs
	dnf module enable -y nodejs:20
	dnf module install -y nodejs:20/common
else
	echo "[ok] Node.js 이미 설치됨 ($(node -v))"
fi

# ---------------------------------------------------------------- dotfiles 심링크
echo "== dotfiles 심링크"
for pair in "vimrc:.vimrc" "tmux.conf:.tmux.conf"; do
	src="${pair%%:*}"
	dst="${pair##*:}"
	# 심링크가 아닌 기존 실파일만 백업한다 (재실행 시 심링크를 밀지 않도록)
	if [ -f "$HOME/$dst" ] && [ ! -L "$HOME/$dst" ]; then
		echo "   기존 $dst 백업 -> $dst.bak"
		mv "$HOME/$dst" "$HOME/$dst.bak"
	fi
	ln -sfn "$HOME/dotfiles/$src" "$HOME/$dst"
done

# dotfiles remote 를 SSH 로 맞춘다 (git push 가 SSH key 를 쓰게)
if [ -d "$HOME/dotfiles/.git" ]; then
	git -C "$HOME/dotfiles" remote set-url origin git@github.com:hyolim98/dotfiles.git
fi

# ---------------------------------------------------------------- bashrc
# 마커로 감싸 재실행 시 중복 append 되지 않게 한다
if grep -qF '# >>> dotfiles >>>' "$HOME/.bashrc" 2>/dev/null; then
	echo "[ok] .bashrc 블록 이미 있음"
else
	echo "== .bashrc 블록 추가"
	cat >> "$HOME/.bashrc" <<'EOF'

# >>> dotfiles >>>
case ":$PATH:" in
	*":$HOME/.local/bin:"*) ;;
	*) export PATH="$HOME/.local/bin:$PATH" ;;
esac
export PS1="\[\e[1;32m\]\u@\h\[\e[0m\]:\[\e[1;34m\]\w\[\e[0m\]\$ "
alias mkbuild='make && make mk-docker-img && make push-docker-img'
alias authkey='pcli auth -u admin -p Admin123! -s; echo'
# <<< dotfiles <<<
EOF
fi

# ---------------------------------------------------------------- 시스템 설정
# 셸 자동 로그아웃 해제
if grep -q '^export TMOUT=' /etc/profile; then
	echo "== TMOUT 해제"
	sed -i 's/^export TMOUT=/#export TMOUT=/' /etc/profile
else
	echo "[ok] TMOUT 이미 해제됨"
fi

# root SSH 로그인 허용 (변경이 있을 때만 sshd 재시작)
if grep -q '^PermitRootLogin yes' /etc/ssh/sshd_config; then
	echo "[ok] PermitRootLogin 이미 yes"
else
	echo "== PermitRootLogin yes + sshd 재시작"
	sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config
	systemctl restart sshd
fi

# ---------------------------------------------------------------- Claude (선택)
read -rp "Claude Code도 설치·설정할까요? [y/N] " ans
case "$ans" in
	[yY] | [yY][eE][sS])
		bash "${script_dir}/setup_claude.sh"
		;;
	*)
		echo "[skip] Claude — 필요하면 나중에 bash scripts/setup_claude.sh 실행하세요."
		;;
esac

echo
echo "[done] 셸 설정을 적용하려면 새 셸을 열거나 'source ~/.bashrc' 하세요."
