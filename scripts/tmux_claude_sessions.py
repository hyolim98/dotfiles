#!/usr/bin/env python3
"""tmux window/pane 구성과 각 pane의 Claude 세션 ID를 저장하고 재부팅 후 복원한다.

  save               현재 tmux 구성을 ~/.claude/tmux-snapshots 에 저장 (cron 용)
  list [FILE]        저장된 스냅샷 내용 보기
  restore [FILE]     스냅샷대로 window/pane 을 만들고 claude --resume 실행
      --dry-run      실행할 tmux 명령만 출력
      --session NAME 복원할 tmux 세션 이름 (기본: 저장 당시 이름)
"""
import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
SESS_DIR = HOME / ".claude" / "sessions"
SNAP_DIR = HOME / ".claude" / "tmux-snapshots"
LATEST = SNAP_DIR / "latest.json"
KEEP = 200

STRIP_WITH_VALUE = {"--resume", "-r", "--session-id"}
STRIP_FLAGS = {"--continue", "-c", "--fork-session"}


def tmux(*args):
    return subprocess.run(["tmux", *args], capture_output=True, text=True, check=True).stdout


def children(pid):
    try:
        out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout
    except FileNotFoundError:
        return []
    return [int(p) for p in out.split()]


def cmdline(pid):
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [a.decode(errors="replace") for a in raw.split(b"\0") if a]


def find_claude(pane_pid):
    queue, seen = [pane_pid], set()
    while queue:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        f = SESS_DIR / f"{pid}.json"
        if f.exists():
            try:
                return pid, json.loads(f.read_text())
            except (OSError, json.JSONDecodeError):
                pass
        queue.extend(children(pid))
    return None, None


def clean_args(argv):
    out, skip = [], False
    for a in argv[1:]:
        if skip:
            skip = False
            continue
        if a in STRIP_WITH_VALUE:
            skip = True
            continue
        if a in STRIP_FLAGS or any(a.startswith(f + "=") for f in STRIP_WITH_VALUE):
            continue
        out.append(a)
    return out


def snapshot():
    fmt = "\t".join([
        "#{session_name}", "#{window_index}", "#{window_name}", "#{window_layout}",
        "#{window_active}", "#{pane_index}", "#{pane_pid}", "#{pane_current_path}", "#{pane_active}",
    ])
    sessions = {}
    for line in tmux("list-panes", "-a", "-F", fmt).splitlines():
        s, wi, wn, layout, wact, pi, ppid, cwd, pact = line.split("\t")
        sess = sessions.setdefault(s, {"name": s, "windows": {}})
        win = sess["windows"].setdefault(wi, {
            "index": int(wi), "name": wn, "layout": layout, "active": wact == "1", "panes": [],
        })
        pane = {"index": int(pi), "cwd": cwd, "active": pact == "1"}
        cpid, info = find_claude(int(ppid))
        if info and info.get("sessionId"):
            pane["claude"] = {
                "sessionId": info["sessionId"],
                "name": info.get("name"),
                "cwd": info.get("cwd") or cwd,
                "args": clean_args(cmdline(cpid)),
            }
        win["panes"].append(pane)
    result = []
    for sess in sessions.values():
        wins = sorted(sess["windows"].values(), key=lambda w: w["index"])
        for w in wins:
            w["panes"].sort(key=lambda p: p["index"])
        result.append({"name": sess["name"], "windows": wins})
    return {"savedAt": time.strftime("%Y-%m-%d %H:%M:%S"), "host": os.uname().nodename, "sessions": result}


def count_claude(snap):
    return sum(1 for s in snap["sessions"] for w in s["windows"] for p in w["panes"] if "claude" in p)


def cmd_save(_):
    try:
        snap = snapshot()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return 0
    n = count_claude(snap)
    if n == 0:
        return 0
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    body = json.dumps(snap, ensure_ascii=False, indent=2)
    if LATEST.exists():
        old = json.loads(LATEST.read_text())
        old.pop("savedAt", None)
        new = dict(snap)
        new.pop("savedAt", None)
        if old == new:
            return 0
    stamped = SNAP_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}.json"
    stamped.write_text(body)
    tmp = LATEST.with_suffix(".tmp")
    tmp.write_text(body)
    tmp.replace(LATEST)
    for old in sorted(SNAP_DIR.glob("2*.json"))[:-KEEP]:
        old.unlink()
    print(f"saved {n} claude panes -> {stamped}")
    return 0


def load(path):
    p = Path(path) if path else LATEST
    if not p.exists():
        sys.exit(f"snapshot not found: {p}")
    return json.loads(p.read_text())


def cmd_list(a):
    snap = load(a.file)
    print(f"savedAt {snap['savedAt']}  host {snap['host']}")
    for s in snap["sessions"]:
        for w in s["windows"]:
            for p in w["panes"]:
                c = p.get("claude")
                desc = f"{c['sessionId']}  {c.get('name') or ''}" if c else f"(shell) {p['cwd']}"
                print(f"  {s['name']}:{w['index']}.{p['index']}  {w['name']:<14} {desc}")
    return 0


def pane_command(p):
    c = p.get("claude")
    if not c:
        return None
    return shlex.join(["claude", *c["args"], "--resume", c["sessionId"]])


def cmd_restore(a):
    snap = load(a.file)
    counter = iter(range(1, 10_000))

    def run(*x):
        if a.dry_run:
            print("tmux " + shlex.join(x))
            return f"@new{next(counter)}" if "-P" in x else ""
        return tmux(*x).strip()

    for s in snap["sessions"]:
        name = a.session or s["name"]
        exists = subprocess.run(["tmux", "has-session", "-t", f"={name}"], capture_output=True).returncode == 0
        for w in s["windows"]:
            first = w["panes"][0]
            if exists:
                wid = run("new-window", "-d", "-P", "-F", "#{window_id}", "-t", f"={name}:",
                          "-n", w["name"], "-c", first["cwd"])
            else:
                wid = run("new-session", "-d", "-P", "-F", "#{window_id}", "-s", name,
                          "-n", w["name"], "-c", first["cwd"])
                exists = True
            panes = [run("display-message", "-p", "-t", wid, "#{pane_id}") or f"{wid}.1"]
            for p in w["panes"][1:]:
                panes.append(run("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", wid, "-c", p["cwd"]))
                run("select-layout", "-t", wid, "tiled")
            run("select-layout", "-t", wid, w["layout"])
            for pid, p in zip(panes, w["panes"]):
                cmd = pane_command(p)
                if cmd:
                    run("send-keys", "-t", pid, cmd, "Enter")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("save").set_defaults(func=cmd_save)
    lp = sub.add_parser("list")
    lp.add_argument("file", nargs="?")
    lp.set_defaults(func=cmd_list)
    rp = sub.add_parser("restore")
    rp.add_argument("file", nargs="?")
    rp.add_argument("--dry-run", action="store_true")
    rp.add_argument("--session")
    rp.set_defaults(func=cmd_restore)
    a = ap.parse_args()
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
