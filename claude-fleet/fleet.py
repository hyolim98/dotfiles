#!/usr/bin/env python3
import curses
import glob
import json
import locale
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import labeler  # noqa: E402
import search as smart  # noqa: E402

REFRESH_SEC = 3
DAY = 24 * 3600
GENERIC = re.compile(r'^([a-z]+-[0-9a-f]{1,4}|clear-conversation|empty-fork-attempt)$')
ISSUE = re.compile(r'(?:#|feature_r|\br|issue-|redmine\s+)(\d{6})(?!\d)', re.I)
IDLE = '(idle'

JOBS_DIR = os.path.join(os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude'), 'jobs')
SESSIONS_DIR = os.path.join(os.path.dirname(JOBS_DIR), 'sessions')
PROJECTS_DIR = os.path.join(os.path.dirname(JOBS_DIR), 'projects')
ENDED_DAYS = 14
ENDED_CACHE = {}
LIVE_GROUP = {'waiting': 'needs', 'busy': 'active'}
RIGHT_PANE = os.environ.get('FLEET_RIGHT_PANE', '')


def one_line(s):
    return re.sub(r'\s+', ' ', str(s or '')).strip()


def cell_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1


def fit(s, width):
    out, used = [], 0
    for ch in s:
        w = cell_width(ch)
        if used + w > width:
            if out and width > 0:
                while out and used + 1 > width:
                    used -= cell_width(out.pop())
                out.append('…')
            break
        out.append(ch)
        used += w
    return ''.join(out)


def parse_time(s):
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
    except Exception:
        return 0.0


def group_of(r, live_status=None):
    if r.get('tokens') is None and (one_line(r.get('detail')).startswith(IDLE)
                                    or one_line(r.get('needs')) == 'send a prompt to start'):
        return 'empty'
    if live_status == 'busy' or r.get('tempo') == 'active':
        return 'active'
    if r.get('state') == 'blocked' or r.get('tempo') == 'blocked':
        return 'needs'
    if r.get('state') == 'working':
        return 'active'
    return 'done'


def load_live():
    live = {}
    for path in glob.glob(os.path.join(SESSIONS_DIR, '*.json')):
        try:
            with open(path, encoding='utf-8') as f:
                d = json.load(f)
            if d.get('sessionId') and os.path.exists(f"/proc/{int(d.get('pid'))}"):
                live[d['sessionId']] = d
        except Exception:
            continue
    return live


def tmux_windows():
    r = tmux('list-panes', '-a', '-F', '#{pane_id}\t#{session_name}\t#{window_id}\t#{window_name}')
    panes = {}
    for line in r.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) == 4:
            panes[parts[0]] = {'session': parts[1], 'window': parts[2], 'window_name': parts[3]}
    return panes


def label_title(jid, title, issue, labels):
    lab = labels.get(jid)
    lab = lab if isinstance(lab, dict) and lab.get('title') else None
    if lab:
        title, issue = lab['title'], lab.get('issue')
    return lab, title, issue


def interactive_job(d, labels, panes):
    jid = d['sessionId'][:8]
    raw_name = one_line(d.get('name'))
    forks = raw_name.count('⑂')
    name = re.sub(r'\s*⑂', '', raw_name).strip()
    issue = name if re.fullmatch(r'\d{6}', name) else None
    if not issue:
        m = ISSUE.search(name)
        issue = m.group(1) if m else None
    title = name if name and not GENERIC.match(name) and name != issue else ''
    pane_id = str(d.get('tmux') or '').rsplit('.', 1)[-1]
    pane = panes.get(pane_id)
    if not title:
        title = f"{pane['window_name']} 세션" if pane else (name or jid)
    lab, title, issue = label_title(jid, title, issue, labels)
    status = d.get('status') or ''
    group = LIVE_GROUP.get(status, 'idle')
    raw = labels.get(jid)
    is_empty = isinstance(raw, dict) and raw.get('empty')
    if is_empty and group == 'idle':
        group = 'empty'
    return {
        'id': jid, 'kind': 'interactive', 'title': title,
        'issue': issue if issue and f'#{issue}' not in title else None,
        'label': lab, 'forks': forks, 'group': group, 'empty_at': raw.get('at', 0) if is_empty else 0,
        'note': '→ 입력을 기다립니다' if group == 'needs' else '',
        'needs': '입력을 기다립니다' if group == 'needs' else '',
        'detail': '', 'intent': '', 'result': '',
        'updated': (d.get('statusUpdatedAt') or d.get('updatedAt') or 0) / 1000,
        'cwd': d.get('cwd') or '',
        'pane': pane_id if pane else None,
        'window_name': pane['window_name'] if pane else '',
        'status': status,
        'pid': d.get('pid'),
        'sid': d['sessionId'],
    }


def transcript_head(path):
    meta = {}
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            for i, line in enumerate(f):
                if i > 80:
                    break
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get('cwd') and 'cwd' not in meta:
                    meta['cwd'] = d['cwd']
                    meta['entrypoint'] = d.get('entrypoint')
                    meta['kind'] = d.get('sessionKind')
                    break
    except Exception:
        return None
    try:
        with open(path, 'rb') as f:
            f.seek(max(0, os.path.getsize(path) - 300000))
            tail = f.read().decode('utf-8', 'replace').splitlines()[1:]
        for line in reversed(tail):
            if '"cwd"' not in line:
                continue
            try:
                cwd = json.loads(line).get('cwd')
            except Exception:
                continue
            if cwd:
                meta['last_cwd'] = cwd
                break
    except Exception:
        pass
    try:
        with open(path[:-6] + '/custom-title.json', encoding='utf-8') as f:
            meta['name'] = one_line(json.load(f).get('customTitle'))
    except Exception:
        pass
    return meta


def ended_jobs(exclude, labels):
    out = []
    cutoff = time.time() - ENDED_DAYS * DAY
    for path in glob.glob(os.path.join(PROJECTS_DIR, '*', '*.jsonl')):
        sid = os.path.basename(path)[:-6]
        if sid in exclude:
            continue
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        if mtime < cutoff:
            continue
        cached = ENDED_CACHE.get(path)
        if not cached or cached[0] != mtime:
            cached = (mtime, transcript_head(path))
            ENDED_CACHE[path] = cached
        meta = cached[1]
        if not meta or meta.get('entrypoint') != 'cli':
            continue
        jid = sid[:8]
        raw = labels.get(jid)
        if isinstance(raw, dict) and raw.get('empty'):
            continue
        name = meta.get('name') or ''
        lab, title, issue = label_title(jid, name or '종료된 세션', None, labels)
        out.append({
            'id': jid, 'kind': 'ended', 'title': title,
            'issue': issue if issue and f'#{issue}' not in title else None,
            'label': lab, 'forks': 0, 'group': 'done', 'empty_at': 0,
            'note': '', 'needs': '', 'detail': '', 'intent': '', 'result': '',
            'updated': mtime,
            'cwd': next((d for d in (meta.get('last_cwd'), meta.get('cwd')) if d and os.path.isdir(d)), ''),
            'pane': None, 'window_name': '',
            'status': '', 'pid': None, 'sid': sid,
        })
    return out


def load_jobs():
    jobs = []
    labels = labeler.load_labels()
    live = load_live()
    panes = tmux_windows()
    bg_ids = set()
    for path in glob.glob(os.path.join(JOBS_DIR, '*', 'state.json')):
        try:
            with open(path, encoding='utf-8') as f:
                r = json.load(f)
        except Exception:
            continue
        jid = os.path.basename(os.path.dirname(path))
        bg_ids.update(x for x in (r.get('sessionId'), r.get('resumeSessionId')) if x)
        raw_name = one_line(r.get('name'))
        forks = raw_name.count('⑂')
        name = re.sub(r'\s*⑂', '', raw_name).strip()
        detail = one_line(r.get('detail'))
        needs = one_line(r.get('needs'))
        intent = one_line(r.get('intent'))
        usable = detail if detail and not detail.startswith(IDLE) else ''
        issue = None
        for s in (name, needs, detail, intent):
            m = ISSUE.search(s)
            if m:
                issue = m.group(1)
                break
        title = (usable or intent or name or jid) if (not name or GENERIC.match(name)) else name
        if issue:
            title = re.sub(r'^(?:#|Redmine\s+|issue-)' + issue + r'(?:[\s:-]+|$)', '', title, flags=re.I).strip()
        lv = live.get(r.get('resumeSessionId')) or live.get(r.get('sessionId')) or {}
        group = group_of(r, lv.get('status'))
        note = f'→ {needs}' if group == 'needs' and needs else usable
        if note == title:
            note = ''
        output = r.get('output')
        result = one_line(output.get('result')) if isinstance(output, dict) else ''
        lab, title, issue = label_title(jid, title, issue, labels)
        if lab and group == 'empty':
            group = 'idle'
        jobs.append({
            'id': jid,
            'kind': 'bg',
            'ref': {'sessionId': r.get('sessionId'), 'resumeSessionId': r.get('resumeSessionId')},
            'empty_at': 0,
            'pane': None,
            'window_name': '',
            'title': title or jid,
            'issue': issue if issue and f'#{issue}' not in title else None,
            'label': lab,
            'forks': forks,
            'group': group,
            'note': note,
            'needs': needs,
            'detail': usable,
            'intent': intent,
            'result': result,
            'updated': parse_time(r.get('updatedAt') or ''),
            'cwd': r.get('cwd') or '',
        })
    for sid, d in live.items():
        if d.get('kind') == 'interactive' and sid not in bg_ids:
            jobs.append(interactive_job(d, labels, panes))
    jobs.extend(ended_jobs(bg_ids | set(live), labels))
    jobs.sort(key=lambda j: j['updated'], reverse=True)
    return jobs


def focus_pane(pane_id):
    r = tmux('display-message', '-p', '-t', pane_id, '#{session_name}\t#{window_id}')
    if r.returncode != 0:
        return False
    session, window = r.stdout.strip().split('\t')
    tmux('switch-client', '-t', session)
    tmux('select-window', '-t', window)
    tmux('select-pane', '-t', pane_id)
    return True


def age(sec):
    m = max(0, round(sec / 60))
    if m < 1:
        return 'now'
    if m < 60:
        return f'{m}m'
    h = round(m / 60)
    return f'{h}h' if h < 48 else f'{round(h / 24)}d'


def tmux(*args):
    return subprocess.run(['tmux', *args], capture_output=True, text=True)


def open_in_right(jid, label):
    shell = os.environ.get('SHELL', 'bash')
    cmd = (f'claude attach {shlex.quote(jid)}; '
           f'printf "\\n[세션에서 나왔습니다. 왼쪽 목록에서 다시 고르세요]\\n"; exec {shlex.quote(shell)}')
    target = RIGHT_PANE
    if not target or tmux('display-message', '-p', '-t', target, '#{pane_id}').returncode != 0:
        r = tmux('split-window', '-h', '-P', '-F', '#{pane_id}', '-t', os.environ.get('TMUX_PANE', ''), cmd)
        target = r.stdout.strip()
        os.environ['FLEET_RIGHT_PANE'] = target
        globals()['RIGHT_PANE'] = target
        tmux('resize-pane', '-t', os.environ.get('TMUX_PANE', ''), '-x', os.environ.get('FLEET_LEFT_WIDTH', '46'))
    else:
        tmux('respawn-pane', '-k', '-t', target, cmd)
    tmux('select-pane', '-t', target, '-T', label)
    tmux('select-pane', '-t', target)



CONFIG = os.environ.get('FLEET_CONFIG') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'categories.json')
UNSORTED = 'Unsorted'
RECENT = 'Recent'
FOCUS = 'Pinned'
SEARCH = 'Search'
REVIEW = 'Review'
WORK_STATES = ('important', 'review', 'done')
WORK_LABEL = {None: '진행중', 'important': '중요', 'review': '검토', 'done': '해결'}
QUIET_STATES = ('review', 'done')
SEARCH_STATE = None
RECENT_N = 5
GROUP_ORDER = {'needs': 0, 'active': 1, 'idle': 2, 'done': 2, 'empty': 3}
MARK = {'needs': '●', 'active': '⠋', 'idle': '○', 'done': '○', 'empty': '·'}
DETAIL_H = 2
HELP = ['Enter 열기  / 찾기  Ctrl+] 목록↔세션  Ctrl+^ 직전',
        '* 고정  = 상태  1-9 Pinned  N 새 세션  m 카테고리',
        'n 제목  i 일감  t 자동  R 재시작  B bg로  E 편집  o 지난  q 닫기']
HELP_EDIT = ['j/k 선택  J/K 순서 이동 (Pinned·카테고리)',
             'c 카테고리 추가  r 이름  d 삭제·고정 해제  Esc 끝']
DEFAULT_CLAUDE_ARGS = '--mcp-config ~/.claude/mcp.json --permission-mode auto'
NEW_EMPTY_VISIBLE_SEC = 3600


PERM_AUTO = 'auto: 자동 승인 (일반 작업)'
PERM_MANUAL = 'manual: 직접 승인 (secret·삭제 등 민감 작업)'


def claude_args():
    return [os.path.expanduser(a) for a in shlex.split(os.environ.get('FLEET_CLAUDE_ARGS', DEFAULT_CLAUDE_ARGS))]


def start_background(extra, cwd):
    args = claude_args()
    if '--permission-mode' in extra and '--permission-mode' in args:
        i = args.index('--permission-mode')
        args = args[:i] + args[i + 2:]
    r = subprocess.run(['claude', '--bg', *args, *extra], cwd=cwd,
                       capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    m = re.search(r'\b([0-9a-f]{8})\b', r.stdout + r.stderr)
    if r.returncode != 0 or not m:
        raise RuntimeError((r.stderr or r.stdout).strip()[:120] or f'exit {r.returncode}')
    return m.group(1)


def pick_cwd(cat, jobs, cfg):
    if os.environ.get('FLEET_CWD'):
        return os.environ['FLEET_CWD']
    home = os.path.expanduser('~')
    good = lambda d: d and d != home and os.path.isdir(d)
    for pool in ([j for j in jobs if category_of(j, cfg) == cat], jobs):
        counts = {}
        for j in pool:
            if good(j['cwd']):
                counts[j['cwd']] = counts.get(j['cwd'], 0) + 1
        if counts:
            return max(counts, key=counts.get)
    cwd = os.getcwd()
    return cwd if cwd != home else '/'


def wait_exit(pid, sec):
    end = time.time() + sec
    while time.time() < end:
        if not os.path.exists(f'/proc/{pid}'):
            return True
        time.sleep(0.2)
    return False


def move_to_background(j):
    if j['status'] != 'idle':
        raise RuntimeError('작업 중이거나 입력 대기 중인 세션은 옮길 수 없습니다 (idle 일 때만)')
    pid = int(j['pid'])
    os.kill(pid, signal.SIGTERM)
    if not wait_exit(pid, 15):
        raise RuntimeError('세션이 15초 안에 종료되지 않았습니다')
    return start_background(['--resume', j['sid']], j['cwd'] or None)
LABEL_RETRY_SEC = 600
LABEL_LOCK = threading.Lock()


class AutoLabeler:
    def __init__(self):
        self.lock = threading.Lock()
        self.queue = []
        self.busy = None
        self.failed = {}
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def want(self, jobs):
        now = time.time()
        with self.lock:
            for j in jobs:
                if j['id'] == self.busy or j['id'] in self.queue:
                    continue
                if j['label'] or (j['group'] == 'empty' and not j['empty_at']):
                    continue
                if j['empty_at'] and j['updated'] <= j['empty_at']:
                    continue
                if now - self.failed.get(j['id'], (0, ''))[0] < LABEL_RETRY_SEC:
                    continue
                self.queue.append(j['id'])

    def force(self, jid):
        with self.lock:
            self.failed.pop(jid, None)
            if jid in self.queue:
                self.queue.remove(jid)
            if jid != self.busy:
                self.queue.insert(0, jid)

    def pending(self):
        with self.lock:
            return len(self.queue) + (1 if self.busy else 0)

    def state(self, jid):
        with self.lock:
            if jid == self.busy:
                return '생성 중'
            if jid in self.queue:
                return '대기 중'
            if jid in self.failed:
                return '실패: ' + self.failed[jid][1]
        return ''

    def run(self):
        while True:
            with self.lock:
                jid = self.queue.pop(0) if self.queue else None
                self.busy = jid
            if jid is None:
                time.sleep(1)
                continue
            try:
                label, _ = labeler.make_label(jid)
                with LABEL_LOCK:
                    labeler.save_label(jid, label)
            except Exception as e:
                with self.lock:
                    self.failed[jid] = (time.time(), str(e)[:80])
            with self.lock:
                self.busy = None


def save_manual(jid, current, **change):
    with LABEL_LOCK:
        labels = labeler.load_labels()
        base = labels.get(jid) if isinstance(labels.get(jid), dict) else {}
        label = {'issue': base.get('issue', current['issue']), 'related': base.get('related', []),
                 'title': base.get('title') or current['title'], **change,
                 'source': 'manual', 'at': int(time.time())}
        labeler.save_label(jid, label)


AUTO = None


def load_config():
    try:
        with open(CONFIG, encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        d = {}
    cats = []
    for c in d.get('categories') or []:
        if isinstance(c, str) and c.strip() and c != UNSORTED and c not in cats:
            cats.append(c)
    assign = {k: v for k, v in (d.get('assign') or {}).items() if v in cats or v == UNSORTED}
    collapsed = {c for c in d.get('collapsed') or [] if c in cats or c in (UNSORTED, RECENT, FOCUS, SEARCH, REVIEW)}
    pinned = [x for x in d.get('pinned') or [] if isinstance(x, str)]
    status = {k: v for k, v in (d.get('status') or {}).items() if v in WORK_STATES}
    return {'categories': cats, 'assign': assign, 'collapsed': collapsed, 'pinned': pinned, 'status': status}


def save_config(cfg):
    data = {'categories': cfg['categories'], 'assign': cfg['assign'], 'collapsed': sorted(cfg['collapsed']),
            'pinned': cfg.get('pinned', []), 'status': cfg.get('status', {})}
    tmp = CONFIG + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG)


def is_visible(j, now, show_old, show_empty):
    if j['group'] == 'empty':
        return show_empty or now - j['updated'] < NEW_EMPTY_VISIBLE_SEC
    if j['group'] == 'done' and now - j['updated'] >= DAY:
        return show_old
    return True


def norm(s):
    return re.sub(r'[^0-9a-z가-힣]', '', str(s).lower())


def category_of(j, cfg):
    if j['id'] in cfg['assign']:
        return cfg['assign'][j['id']]
    if j.get('window_name'):
        key = norm(j['window_name'])
        for c in cfg['categories']:
            if norm(c) == key:
                return c
    return UNSORTED


def pin_window_categories(jobs, cfg):
    changed = False
    for j in jobs:
        if j['kind'] == 'interactive' and j['id'] not in cfg['assign']:
            c = category_of(j, cfg)
            if c != UNSORTED:
                cfg['assign'][j['id']] = c
                changed = True
    if changed:
        save_config(cfg)


def build_rows(jobs, cfg, now, show_old, show_empty):
    by = {c: [] for c in cfg['categories']}
    by[UNSORTED] = []
    for j in jobs:
        by[category_of(j, cfg)].append(j)
    rows = []
    by_id = {j['id']: j for j in jobs}
    pins = [by_id[x] for x in cfg.get('pinned', []) if x in by_id]
    status = cfg.get('status', {})
    for j in jobs:
        j['pinned'] = False
        j['wstatus'] = status.get(j['id'])
    for j in pins:
        j['pinned'] = True
    if pins:
        is_collapsed = FOCUS in cfg['collapsed']
        rows.append({
            'kind': 'cat', 'cat': FOCUS, 'total': len(pins), 'hidden': 0,
            'needs': sum((j['group'] == 'needs' and j.get('wstatus') not in QUIET_STATES) for j in pins),
            'active': sum(j['group'] == 'active' for j in pins),
            'collapsed': is_collapsed,
        })
        if not is_collapsed:
            rows.extend({'kind': 'job', 'cat': FOCUS, 'job': j, 'num': n} for n, j in enumerate(pins, start=1))
    review = sorted((j for j in jobs if j['wstatus'] == 'review'), key=lambda j: -j['updated'])
    if review:
        is_collapsed = REVIEW in cfg['collapsed']
        rows.append({
            'kind': 'cat', 'cat': REVIEW, 'total': len(review), 'hidden': 0,
            'needs': 0, 'active': sum(j['group'] == 'active' for j in review),
            'collapsed': is_collapsed,
        })
        if not is_collapsed:
            rows.extend({'kind': 'job', 'cat': REVIEW, 'job': j} for j in review)
    recent = sorted((j for j in jobs if j['group'] != 'empty'), key=lambda j: -j['updated'])[:RECENT_N]
    if recent:
        is_collapsed = RECENT in cfg['collapsed']
        rows.append({
            'kind': 'cat', 'cat': RECENT, 'total': len(recent), 'hidden': 0,
            'needs': sum((j['group'] == 'needs' and j.get('wstatus') not in QUIET_STATES) for j in recent),
            'active': sum(j['group'] == 'active' for j in recent),
            'collapsed': is_collapsed,
        })
        if not is_collapsed:
            rows.extend({'kind': 'job', 'cat': RECENT, 'job': j} for j in recent)
    for cat in cfg['categories'] + [UNSORTED]:
        items = by[cat]
        if cat == UNSORTED and not items:
            continue
        shown = sorted((j for j in items if is_visible(j, now, show_old, show_empty)),
                       key=lambda j: (j.get('wstatus') != 'important', GROUP_ORDER[j['group']], -j['updated']))
        is_collapsed = cat in cfg['collapsed']
        rows.append({
            'kind': 'cat', 'cat': cat, 'total': len(items), 'hidden': len(items) - len(shown),
            'needs': sum((j['group'] == 'needs' and j.get('wstatus') not in QUIET_STATES) for j in items),
            'active': sum(j['group'] == 'active' for j in items),
            'collapsed': is_collapsed,
        })
        if not is_collapsed:
            rows.extend({'kind': 'job', 'cat': cat, 'job': j} for j in shown)
    st = SEARCH_STATE
    if st and st['items']:
        items = [(by_id[i], reason) for i, reason in st['items'] if i in by_id]
        is_collapsed = SEARCH in cfg['collapsed']
        rows.append({
            'kind': 'cat', 'cat': SEARCH, 'label': f"Search: {st['query']}", 'total': len(items), 'hidden': 0,
            'needs': 0, 'active': 0, 'collapsed': is_collapsed,
        })
        if not is_collapsed:
            rows.extend({'kind': 'job', 'cat': SEARCH, 'job': j, 'reason': reason, 'visited': j['id'] in st['visited']}
                        for j, reason in items)
    return rows


def row_key(r):
    return ('cat', r['cat']) if r['kind'] == 'cat' else ('job', r['cat'], r['job']['id'])


COLORS = {}


PAL_256 = {'text': -1, 'needs': 221, 'active': 114, 'idle': 252, 'done': 252, 'empty': 244,
           'dim': 245, 'issue': 117, 'open': 176, 'cat': 255, 'accent': 117, 'title_done': 250,
           'hdr': 237, 'sel': 238, 'sel_hdr': 240, 'ink': 16, 'pill_off': 238, 'pill_off_fg': 250,
           'sky': 39, 'warn': 203, 'review': 141, 'resolved': 108, 'urgent': 196,
           'open_bg': 53, 'open_sel': 96, 'open_fg': 213}
PAL_8 = {'text': -1, 'needs': curses.COLOR_YELLOW, 'active': curses.COLOR_GREEN, 'idle': curses.COLOR_WHITE,
         'done': curses.COLOR_GREEN, 'empty': curses.COLOR_WHITE, 'dim': curses.COLOR_WHITE,
         'issue': curses.COLOR_CYAN, 'open': curses.COLOR_MAGENTA, 'cat': curses.COLOR_WHITE,
         'accent': curses.COLOR_CYAN, 'title_done': curses.COLOR_WHITE, 'hdr': -1, 'sel': -1, 'sel_hdr': -1,
         'ink': curses.COLOR_BLACK, 'pill_off': curses.COLOR_BLACK, 'pill_off_fg': curses.COLOR_WHITE,
         'sky': curses.COLOR_CYAN, 'warn': curses.COLOR_RED,
         'review': curses.COLOR_MAGENTA, 'resolved': curses.COLOR_GREEN,
         'urgent': curses.COLOR_RED, 'open_bg': curses.COLOR_MAGENTA, 'open_sel': curses.COLOR_BLUE,
         'open_fg': curses.COLOR_MAGENTA}
PAL = {}
PAIRS = {}
SPIN = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'


def style(fg, bg=None, bold=False):
    key = (PAL[fg], PAL[bg] if bg else -1)
    if key not in PAIRS:
        curses.init_pair(len(PAIRS) + 1, key[0], key[1])
        PAIRS[key] = curses.color_pair(len(PAIRS) + 1)
    attr = PAIRS[key] | (curses.A_BOLD if bold else 0)
    if bg in ('sel', 'sel_hdr') and PAL[bg] == -1:
        attr |= curses.A_REVERSE
    return attr


def init_colors():
    curses.start_color()
    curses.use_default_colors()
    PAL.update(PAL_256 if curses.COLORS >= 256 else PAL_8)
    for k in ('needs', 'active', 'issue', 'dim', 'open', 'done', 'idle', 'empty'):
        COLORS[k] = style(k)


def mark_of(group):
    if group == 'active':
        return SPIN[int(time.time() * 8) % len(SPIN)]
    return MARK[group]


def width_of(s):
    return sum(cell_width(c) for c in s)


def put(scr, y, x, s, attr=0):
    try:
        scr.addstr(y, x, s, attr)
    except curses.error:
        pass
    return x + width_of(s)


def fill(segs, w, bg):
    used = sum(width_of(t) for t, _ in segs)
    if used < w - 1:
        segs.append((' ' * (w - 1 - used), style('text', bg)))
    return segs


def render_cat(r, w, is_sel, handle=False):
    bg = 'sel_hdr' if is_sel else 'hdr'
    arrow = '≡' if handle else ('▸' if r['collapsed'] else '▾')
    tail = []
    if r['cat'] == SEARCH and not handle:
        tail.append(('Enter 더 찾기 · x 지우기 ', style('dim', bg)))
    if r['needs']:
        tail.append((f"● {r['needs']}  ", style('needs', bg, True)))
    if r['active']:
        tail.append((f"{SPIN[int(time.time() * 8) % len(SPIN)]} {r['active']}  ", style('active', bg, True)))
    hidden = f" +{r['hidden']}" if r['hidden'] and not r['collapsed'] else ''
    if r['cat'] != SEARCH:
        tail.append((f"{r['total']}{hidden} ", style('dim', bg)))
    room = w - 1 - 3 - sum(width_of(t) for t, _ in tail) - 1
    name = fit(r.get('label') or r['cat'], max(4, room))
    segs = [(f' {arrow} ', style('accent', bg, True)), (name, style('review' if r['cat'] == REVIEW else 'cat', bg, True))]
    gap = w - 1 - sum(width_of(t) for t, _ in segs + tail)
    segs.append((' ' * max(1, gap), style('text', bg)))
    return [segs + tail]


def render_job(j, w, now, opened, is_sel, num=None, reason=None, visited=False):
    is_open = j['id'] == opened
    bg = ('open_sel' if is_sel else 'open_bg') if is_open else ('sel' if is_sel else None)
    group = j['group']
    is_off = j['kind'] == 'ended' or visited
    meta = ('봄 ' if visited else '종료 ' if j['kind'] == 'ended' else '') + age(now - j['updated']) + ' '
    segs = [(' ▌' if is_open else '  ', style('open_fg', bg, True))]
    if num is not None:
        segs.append((f'{num} ' if num <= 9 else '  ', style('needs', bg, True)))
    wst = j.get('wstatus')
    if group == 'active' or not wst:
        segs.append((mark_of(group) + ' ', style('empty' if is_off else group, bg, group in ('needs', 'active'))))
    elif wst == 'important':
        segs.append(('▲ ', style('urgent', bg, True)))
    elif wst == 'review':
        segs.append(('◆ ', style('review', bg, True)))
    else:
        segs.append(('✓ ', style('resolved', bg, True)))
    if num is None and j.get('pinned'):
        segs.append(('★ ', style('needs', bg)))
    room = w - 1 - sum(width_of(t) for t, _ in segs) - width_of(meta) - 1
    if j['issue']:
        part = fit(f"#{j['issue']} ", room)
        segs.append((part, style('issue', bg)))
        room -= width_of(part)
    title = j['title'] + (f" ⑂{j['forks']}" if j['forks'] else '')
    if is_off or (wst == 'done' and group != 'active'):
        t_style = style('dim', bg)
    elif is_open or group == 'active' or wst == 'important' or (group == 'needs' and not wst):
        t_style = style('text', bg, True)
    else:
        t_style = style('text', bg)
    part = fit(title, max(0, room))
    segs.append((part, t_style))
    used = sum(width_of(t) for t, _ in segs)
    segs.append((' ' * max(1, w - 1 - used - width_of(meta)), style('text', bg)))
    segs.append((meta, style('dim', bg)))
    lines = [segs]
    if reason:
        lines.append(fill([('     ↳ ', style('dim', bg)), (fit(reason, w - 8), style('dim', bg))], w, bg))
    if group == 'needs' and j['note'] and not reason and wst not in QUIET_STATES:
        note = re.sub(r'^→\s*', '', j['note'])
        lines.append(fill([('     └ ', style('dim', bg)), (fit(note, w - 8), style('needs', bg))], w, bg))
    return lines


def pill(scr, y, x, text, count, key):
    if count:
        return put(scr, y, x, f' {text} {count} ', style('ink', key, True))
    return put(scr, y, x, f' {text} 0 ', style('pill_off_fg', 'pill_off'))


USAGE_CACHE = os.path.expanduser('~/.cache/claude-usage/usage-api-cache.json')


def reset_in(iso):
    try:
        secs = (datetime.fromisoformat(iso) - datetime.now().astimezone()).total_seconds()
    except Exception:
        return ''
    if secs <= 0:
        return ''
    if secs >= DAY:
        return f'↻{int(secs // DAY)}d'
    h, m = int(secs // 3600), int((secs % 3600) // 60)
    return f'↻{h}h{m:02d}m' if h else f'↻{m}m'


WINDOWS = {'five_hour': 5 * 3600, 'seven_day': 7 * DAY}
GRADIENT = [114, 150, 186, 221, 215, 209, 203]
EIGHTHS = ' ▏▎▍▌▋▊▉█'


def color_key(n):
    key = f'c{n}'
    if key not in PAL:
        PAL[key] = n if curses.COLORS >= 256 else (curses.COLOR_GREEN if n < 200 else curses.COLOR_RED)
    return key


def read_usage():
    try:
        with open(USAGE_CACHE, encoding='utf-8') as f:
            c = json.load(f)
        return c.get('data') or {}, c.get('ts') or 0
    except Exception:
        return {}, 0


def window_info(blk, key):
    v = blk.get('utilization') if isinstance(blk, dict) else None
    if not isinstance(v, (int, float)):
        return None
    frac = max(0.0, min(1.0, v / 100))
    try:
        left = (datetime.fromisoformat(blk.get('resets_at')) - datetime.now().astimezone()).total_seconds()
    except Exception:
        left = None
    elapsed = None if left is None else max(0.0, min(1.0, 1 - left / WINDOWS[key]))
    return {'frac': frac, 'pct': int(round(v)), 'reset': reset_in(blk.get('resets_at') or ''), 'elapsed': elapsed}


def gauge_segments(info, width):
    segs = []
    filled = info['frac'] * width
    mark = None if info['elapsed'] is None else min(width - 1, int(info['elapsed'] * width))
    for i in range(width):
        grad = GRADIENT[min(len(GRADIENT) - 1, int(i / max(1, width - 1) * (len(GRADIENT) - 1)))]
        part = max(0.0, min(1.0, filled - i))
        if i == mark:
            ch = '┃' if part >= 0.5 else '│'
            segs.append((ch, style('text', None, True) if part < 0.5 else style(color_key(grad), None, True)))
        elif part >= 1:
            segs.append(('█', style(color_key(grad))))
        elif part > 0:
            segs.append((EIGHTHS[max(1, int(part * 8))], style(color_key(grad))))
        else:
            segs.append(('░', style(color_key(238))))
    return segs


def usage_lines(w):
    data, ts = read_usage()
    rows = [(label, window_info(data.get(key), key)) for label, key in (('5h  ', 'five_hour'), ('week', 'seven_day'))]
    rows = [(l, i) for l, i in rows if i]
    if not rows:
        return []
    bar_w = max(6, min(28, w - 1 - 5 - 6 - 8))
    out = []
    for label, info in rows:
        segs = [(label + ' ', COLORS['dim'])]
        segs += gauge_segments(info, bar_w)
        segs.append((f" {info['pct']:>3}%", style('warn' if info['frac'] >= 0.8 else 'text', None, True)))
        segs.append((f" {info['reset']}", COLORS['dim']))
        out.append(segs)
    if time.time() - ts > 600:
        out[-1].append((f' ({age(time.time() - ts)} 전)', COLORS['dim']))
    return out


def draw(scr, rows, cursor, opened, now, jobs, message, mode='normal'):
    help_lines = HELP_EDIT if mode == 'edit' else HELP
    scr.erase()
    h, w = scr.getmaxyx()
    needs = sum((j['group'] == 'needs' and j.get('wstatus') not in QUIET_STATES) for j in jobs)
    active = sum(j['group'] == 'active' for j in jobs)
    if mode == 'edit':
        x = put(scr, 0, 0, ' ≡ 목록 편집 ', style('ink', 'accent', True))
        put(scr, 0, x, '  Esc 로 끝내기', COLORS['dim'])
        needs = None
    if needs is not None:
        x = pill(scr, 0, 0, '● 응답 대기', needs, 'needs')
        x = put(scr, 0, x, ' ')
        pill(scr, 0, x, f"{SPIN[int(time.time() * 8) % len(SPIN)]} 진행", active, 'active')
    list_top = 2
    list_h = max(3, h - list_top - DETAIL_H - len(help_lines) - 1)

    lines, start_of = [], []
    for i, r in enumerate(rows):
        start_of.append(len(lines))
        is_sel = i == cursor
        block = render_cat(r, w, is_sel, mode == 'edit') if r['kind'] == 'cat' else render_job(r['job'], w, now, opened, is_sel, r.get('num'), r.get('reason'), r.get('visited', False))
        if r['kind'] == 'cat' and lines:
            lines.append([])
            start_of[-1] += 1
        lines.extend(block)
    sel_line = start_of[cursor] if rows else 0
    top = max(0, min(sel_line - list_h // 3, len(lines) - list_h))
    for y, line in enumerate(lines[top:top + list_h]):
        x = 0
        for s, a in line:
            x = put(scr, list_top + y, x, s, a)

    y0 = h - DETAIL_H - len(help_lines) - 1
    put(scr, y0, 0, '─' * (w - 1), COLORS['dim'])
    if mode == 'edit' and not rows and not message:
        message = '카테고리가 없습니다. c 로 추가하세요'
    if message:
        put(scr, y0 + 1, 0, fit(message, w - 1), COLORS['open'] | curses.A_BOLD)
    lines_u = usage_lines(w)
    pending = AUTO.pending() if AUTO else 0
    if pending and lines_u:
        lines_u[-1].append((f' · 제목 {pending}', COLORS['dim']))
    for n in range(DETAIL_H):
        if n == 0 and message:
            put(scr, y0 + 1, 0, fit(message, w - 1), COLORS['open'] | curses.A_BOLD)
            continue
        if n < len(lines_u):
            x = 0
            for t, a in lines_u[n]:
                if x >= w - 1:
                    break
                x = put(scr, y0 + 1 + n, x, fit(t, w - 1 - x), a)
    for k, line in enumerate(help_lines):
        put(scr, h - len(help_lines) + k, 0, fit(line, w - 1), COLORS['dim'])
    scr.refresh()


def read_key(scr):
    try:
        return scr.get_wch()
    except curses.error:
        return None


def prompt(scr, label, initial='', replace=False):
    h, w = scr.getmaxyx()
    text = list(initial)
    fresh = replace and bool(initial)
    curses.curs_set(1)
    scr.timeout(-1)
    try:
        while True:
            y = h - len(HELP) - DETAIL_H
            scr.move(y, 0)
            scr.clrtoeol()
            x = put(scr, y, 0, label, COLORS['open'] | curses.A_BOLD)
            shown = ''.join(text)
            while width_of(shown) > w - x - 2 and shown:
                shown = shown[1:]
            x = put(scr, y, x, shown, curses.A_REVERSE if fresh else 0)
            scr.move(y, min(x, w - 1))
            scr.refresh()
            k = read_key(scr)
            if k in ('\n', '\r', curses.KEY_ENTER):
                return ''.join(text).strip()
            if k == '\x1b':
                return None
            if k in (curses.KEY_BACKSPACE, '\x7f', '\b'):
                fresh = False
                if text:
                    text.pop()
            elif isinstance(k, str) and k.isprintable():
                if fresh:
                    text = []
                    fresh = False
                text.append(k)
    finally:
        curses.curs_set(0)
        scr.timeout(REFRESH_SEC * 1000)


def pick(scr, title, options, current):
    h, w = scr.getmaxyx()
    idx = options.index(current) if current in options else 0
    scr.timeout(-1)
    try:
        while True:
            box_w = min(w - 2, max(width_of(title), *(width_of(o) for o in options)) + 8)
            box_h = min(h - 2, len(options) + 4)
            win = curses.newwin(box_h, box_w, max(0, (h - box_h) // 2), max(0, (w - box_w) // 2))
            win.erase()
            put(win, 0, 0, '┌' + '─' * (box_w - 2) + '┐')
            for yy in range(1, box_h - 1):
                put(win, yy, 0, '│')
                put(win, yy, box_w - 1, '│')
            put(win, box_h - 1, 0, '└' + '─' * (box_w - 2))
            try:
                win.addstr(box_h - 1, box_w - 1, '┘')
            except curses.error:
                pass
            put(win, 0, 2, f' {title} ', curses.A_BOLD)
            for i, o in enumerate(options[:box_h - 4]):
                label = fit(f"{i + 1 if i < 9 else ' '} {o}", box_w - 4)
                put(win, 2 + i, 2, label, curses.A_REVERSE if i == idx else 0)
            put(win, box_h - 1, 2, ' Enter 선택  Esc 취소 ', COLORS['dim'])
            win.refresh()
            k = read_key(scr)
            if k in (curses.KEY_DOWN, 'j'):
                idx = (idx + 1) % len(options)
            elif k in (curses.KEY_UP, 'k'):
                idx = (idx - 1) % len(options)
            elif k in ('\n', '\r', curses.KEY_ENTER):
                return options[idx]
            elif k in ('\x1b', 'q'):
                return None
            elif isinstance(k, str) and k.isdigit() and 0 < int(k) <= min(9, len(options)):
                return options[int(k) - 1]
    finally:
        scr.timeout(REFRESH_SEC * 1000)


def ask_name(scr, cfg, label, initial=''):
    name = prompt(scr, label, initial)
    if not name:
        return None, None
    if name == UNSORTED or (name in cfg['categories'] and name != initial):
        return None, f"'{name}' 은(는) 쓸 수 없는 이름입니다"
    return name, None


def open_job(j):
    label = (f"#{j['issue']} " if j['issue'] else '') + j['title']
    if j['kind'] == 'interactive':
        if not (j['pane'] and focus_pane(j['pane'])):
            raise RuntimeError('이 세션의 tmux pane 을 찾지 못했습니다')
        return None
    jid = j['id']
    if j['kind'] == 'ended':
        jid = start_background(['--resume', j['sid']], j['cwd'] or None)
    open_in_right(jid, label)
    return jid


def run_search(scr, rows, cursor, opened, now, jobs, cfg, mode, query, exclude=(), extra=None, rejected=()):
    box = {}

    def work():
        try:
            box['out'] = smart.search(query, jobs, lambda j: category_of(j, cfg), exclude, extra, rejected)
        except Exception as e:
            box['err'] = str(e)

    th = threading.Thread(target=work, daemon=True)
    th.start()
    started = time.time()
    scr.timeout(200)
    try:
        while th.is_alive():
            draw(scr, rows, cursor, opened, now, jobs, f"'{query}' 찾는 중… {int(time.time() - started)}s  (Esc 취소)", mode)
            if read_key(scr) == '\x1b':
                return None, '검색을 취소했습니다'
    finally:
        scr.timeout(REFRESH_SEC * 1000)
    if 'err' in box:
        return None, f"검색 실패: {box['err'][:80]}"
    out = box['out']
    if not out['results']:
        return None, f"관련 세션을 더 못 찾았습니다 (검색어: {', '.join(out['terms'])})"
    return out, f"{len(out['results'])}건 · {out['sec']}s · Enter 로 열기, Search 헤더 Enter 로 더 찾기"


def edit_rows(jobs, cfg, now):
    full = build_rows(jobs, dict(cfg, collapsed=set()), now, True, True)
    pinned = [dict(r, collapsed=False) if r['kind'] == 'cat' else r for r in full if r['cat'] == FOCUS]
    cats = [dict(r, collapsed=False) for r in full if r['kind'] == 'cat' and r['cat'] in cfg['categories']]
    return pinned + cats


def edit_pin_key(k, row, cfg, jobs):
    pins = cfg.setdefault('pinned', [])
    jid = row['job']['id']
    if k in ('J', 'K'):
        live = [x for x in pins if any(j['id'] == x for j in jobs)]
        i = live.index(jid)
        t = i + (1 if k == 'J' else -1)
        if 0 <= t < len(live):
            a_idx, b_idx = pins.index(live[i]), pins.index(live[t])
            pins[a_idx], pins[b_idx] = pins[b_idx], pins[a_idx]
            save_config(cfg)
        return ('job', FOCUS, jid), ''
    if k in ('d', 'D', '*'):
        pins.remove(jid)
        save_config(cfg)
        return None, f"고정 해제: {row['job']['title']}"
    return None, ''


def edit_key(scr, k, cat, cfg):
    """Returns (selected, message, done)."""
    if k in ('\x1b', 'E', 'q'):
        return None, '', True
    if k in ('c', 'a'):
        name, err = ask_name(scr, cfg, '새 카테고리: ')
        if name:
            at = cfg['categories'].index(cat) + 1 if cat in cfg['categories'] else len(cfg['categories'])
            cfg['categories'].insert(at, name)
            save_config(cfg)
            return ('cat', name), '', False
        return None, err or '', False
    if not cat:
        return None, '', False
    if k in ('r', 'R'):
        name, err = ask_name(scr, cfg, '이름 변경: ', cat)
        if name and name != cat:
            cfg['categories'][cfg['categories'].index(cat)] = name
            cfg['assign'] = {jid: (name if c == cat else c) for jid, c in cfg['assign'].items()}
            if cat in cfg['collapsed']:
                cfg['collapsed'].discard(cat)
                cfg['collapsed'].add(name)
            save_config(cfg)
            return ('cat', name), '', False
        return None, err or '', False
    if k in ('d', 'D'):
        n = sum(1 for c in cfg['assign'].values() if c == cat)
        answer = prompt(scr, f"'{cat}' 삭제? 세션 {n}개는 Unsorted 로 (y/N): ")
        if answer and answer.lower() == 'y':
            cfg['categories'].remove(cat)
            cfg['assign'] = {jid: c for jid, c in cfg['assign'].items() if c != cat}
            cfg['collapsed'].discard(cat)
            save_config(cfg)
            return None, f"'{cat}' 카테고리를 지웠습니다", False
        return None, '', False
    if k in ('J', 'K'):
        cats = cfg['categories']
        i = cats.index(cat)
        t = i + (1 if k == 'J' else -1)
        if 0 <= t < len(cats):
            cats[i], cats[t] = cats[t], cats[i]
            save_config(cfg)
        return ('cat', cat), '', False
    return None, '', False


def main(scr):
    curses.curs_set(0)
    init_colors()
    scr.timeout(REFRESH_SEC * 1000)
    show_old = show_empty = False
    cfg = load_config()
    cursor, selected, opened, message = 0, None, None, ''
    cur_open, prev_open = None, None
    mode = 'normal'
    jobs, loaded_at = load_jobs(), time.time()
    global AUTO, SEARCH_STATE
    AUTO = AutoLabeler()
    AUTO.want(jobs)
    while True:
        if opened != cur_open:
            prev_open, cur_open = cur_open, opened
        now = time.time()
        if now - loaded_at >= REFRESH_SEC:
            jobs, loaded_at = load_jobs(), now
            AUTO.want(jobs)
        pin_window_categories(jobs, cfg)
        rows = edit_rows(jobs, cfg, now) if mode == 'edit' else build_rows(jobs, cfg, now, show_old, show_empty)
        keys = [row_key(r) for r in rows]
        if selected in keys:
            cursor = keys.index(selected)
        cursor = max(0, min(cursor, len(rows) - 1))
        selected = keys[cursor] if rows else None
        scr.timeout(150 if any(j['group'] == 'active' for j in jobs) else REFRESH_SEC * 1000)
        draw(scr, rows, cursor, opened, now, jobs, message, mode)
        k = read_key(scr)
        if k is None:
            continue
        message = ''
        row = rows[cursor] if rows else None
        section = row['cat'] if row else None
        cat = category_of(row['job'], cfg) if row and row['kind'] == 'job' and section in (RECENT, FOCUS, SEARCH, REVIEW) else section

        if mode == 'edit':
            if k in (curses.KEY_DOWN, 'j'):
                cursor += 1
            elif k in (curses.KEY_UP, 'k'):
                cursor -= 1
            elif row and row['kind'] == 'job' and k not in ('\x1b', 'E', 'q'):
                sel, message = edit_pin_key(k, row, cfg, jobs)
                if sel:
                    selected = sel
                continue
            elif row and row['kind'] == 'cat' and row['cat'] == FOCUS and k not in ('\x1b', 'E', 'q'):
                continue
            else:
                sel, message, done = edit_key(scr, k, cat, cfg)
                if done:
                    mode = 'normal'
                    selected = ('cat', cat) if cat else None
                    continue
                if sel:
                    selected = sel
                continue
            cursor = max(0, min(cursor, len(rows) - 1))
            selected = row_key(rows[cursor]) if rows else None
            continue

        if k == 'q':
            break
        elif k in (curses.KEY_DOWN, 'j'):
            cursor += 1
        elif k in (curses.KEY_UP, 'k'):
            cursor -= 1
        elif k == curses.KEY_NPAGE:
            cursor += 10
        elif k == curses.KEY_PPAGE:
            cursor -= 10
        elif k in ('g', curses.KEY_HOME):
            cursor = 0
        elif k in ('G', curses.KEY_END):
            cursor = len(rows) - 1
        elif k == '\t':
            if RIGHT_PANE and tmux('select-pane', '-t', RIGHT_PANE).returncode == 0:
                pass
            else:
                message = '오른쪽에 열린 세션이 없습니다'
        elif k in ('*', 'p') and row and row['kind'] == 'job':
            jid = row['job']['id']
            pins = cfg.setdefault('pinned', [])
            if jid in pins:
                pins.remove(jid)
                message = f"고정 해제: {row['job']['title']}"
                if section == FOCUS:
                    selected = None
            else:
                pins.append(jid)
                message = f"★ Pinned {len(pins)}번: {row['job']['title']}  (* 다시 누르면 해제)"
            save_config(cfg)
        elif k == 'R' and row and row['kind'] == 'job':
            j = row['job']
            if j['kind'] == 'interactive':
                message = '대화형 세션은 그 pane 에서 /exit 후 다시 열어야 합니다'
            elif j['kind'] == 'ended':
                message = '종료된 세션은 Enter 로 열면 새로 뜹니다'
            else:
                warn = ' (지금 작업 중, 중단됨)' if j['group'] == 'active' else ''
                answer = prompt(scr, f"'{fit(j['title'], 14)}' 재시작{warn}? 스킬·MCP 다시 읽음 (y/N): ")
                if answer and answer.lower() == 'y':
                    message = '재시작 중…'
                    draw(scr, rows, cursor, opened, now, jobs, message, mode)
                    r = subprocess.run(['claude', 'respawn', j['id']], capture_output=True, text=True, timeout=120,
                                       stdin=subprocess.DEVNULL)
                    if r.returncode == 0:
                        message = f"재시작했습니다: {j['title']}"
                        if opened == j['id']:
                            open_in_right(j['id'], (f"#{j['issue']} " if j['issue'] else '') + j['title'])
                    else:
                        message = f"재시작 실패: {(r.stderr or r.stdout).strip()[:80]}"
        elif k in ('=', 's') and row and row['kind'] == 'job':
            j = row['job']
            st = cfg.setdefault('status', {})
            order = [None, 'important', 'review', 'done']
            nxt = order[(order.index(st.get(j['id'])) + 1) % len(order)]
            if nxt:
                st[j['id']] = nxt
            else:
                st.pop(j['id'], None)
            save_config(cfg)
            message = f"상태: {WORK_LABEL[nxt]} · {j['title']}"
        elif isinstance(k, str) and k in '123456789' and len(k) == 1:
            by_id = {x['id']: x for x in jobs}
            pins = [x for x in cfg.get('pinned', []) if x in by_id]
            n = int(k)
            if n > len(pins):
                message = f'Pinned {n}번이 없습니다 (* 로 고정)'
            else:
                j = by_id[pins[n - 1]]
                try:
                    jid = open_job(j)
                    if jid:
                        opened = jid
                        if j['kind'] == 'ended':
                            jobs, loaded_at = load_jobs(), time.time()
                    selected = ('job', FOCUS, jid or j['id'])
                except Exception as e:
                    message = str(e)
        elif k == '/':
            query = prompt(scr, '찾기(자연어): ')
            if query:
                out, message = run_search(scr, rows, cursor, opened, now, jobs, cfg, mode, query)
                if out:
                    SEARCH_STATE = {'query': query, 'extras': [], 'visited': set(),
                                    'items': [(j['id'], reason) for j, reason in out['results']]}
                    cfg['collapsed'].discard(SEARCH)
                    selected = ('job', SEARCH, out['results'][0][0]['id'])
        elif k == 'x' and section == SEARCH:
            SEARCH_STATE = None
            selected = None
            message = '검색 결과를 지웠습니다'
        elif k in ('\n', '\r', curses.KEY_ENTER) and row and row['kind'] == 'cat' and section == SEARCH and SEARCH_STATE:
            extra = prompt(scr, '추가 조건(비우면 다음 후보): ')
            if extra is not None:
                st = SEARCH_STATE
                if extra:
                    st['extras'].append(extra)
                by_id = {x['id']: x for x in jobs}
                rejected = [by_id[i]['title'] for i in st['visited'] if i in by_id]
                out, message = run_search(scr, rows, cursor, opened, now, jobs, cfg, mode, st['query'],
                                          [i for i, _ in st['items']], ' / '.join(st['extras']) or None, rejected)
                if out:
                    st['items'] += [(j['id'], reason) for j, reason in out['results']]
                    selected = ('job', SEARCH, out['results'][0][0]['id'])
        elif k in (curses.KEY_F12, '`'):
            j = next((x for x in jobs if x['id'] == prev_open), None)
            if not prev_open:
                message = '직전에 본 세션이 없습니다'
            elif not j:
                message = '직전 세션을 목록에서 찾지 못했습니다'
            elif j['kind'] == 'interactive':
                if not (j['pane'] and focus_pane(j['pane'])):
                    message = '이 세션의 tmux pane 을 찾지 못했습니다'
            elif j['kind'] == 'ended':
                try:
                    opened = start_background(['--resume', j['sid']], j['cwd'] or None)
                    jobs, loaded_at = load_jobs(), time.time()
                    open_in_right(opened, (f"#{j['issue']} " if j['issue'] else '') + j['title'])
                except Exception as e:
                    message = f'이어 열기 실패: {e}'
            else:
                opened = j['id']
                open_in_right(opened, (f"#{j['issue']} " if j['issue'] else '') + j['title'])
                selected = ('job', category_of(j, cfg), j['id'])
        elif k == 'o':
            show_old = not show_old
        elif k == 'e':
            show_empty = not show_empty
        elif k == 'r':
            cfg, jobs, loaded_at = load_config(), load_jobs(), time.time()
        elif k in ('\n', '\r', curses.KEY_ENTER, ' ', curses.KEY_LEFT, curses.KEY_RIGHT, 'h', 'l') and row:
            if row['kind'] == 'job' and k in ('\n', '\r', curses.KEY_ENTER):
                j = row['job']
                if section == SEARCH and SEARCH_STATE:
                    SEARCH_STATE['visited'].add(j['id'])
                if j['kind'] == 'interactive':
                    if not (j['pane'] and focus_pane(j['pane'])):
                        message = '이 세션의 tmux pane 을 찾지 못했습니다'
                    continue
                if j['kind'] == 'ended':
                    message = '백그라운드에서 이어 여는 중…'
                    draw(scr, rows, cursor, opened, now, jobs, message, mode)
                    try:
                        jid = start_background(['--resume', j['sid']], j['cwd'] or None)
                        jobs, loaded_at = load_jobs(), time.time()
                        selected, opened = ('job', section, jid), jid
                        open_in_right(jid, (f"#{j['issue']} " if j['issue'] else '') + j['title'])
                        message = ''
                    except Exception as e:
                        message = f'이어 열기 실패: {e}'
                    continue
                opened = j['id']
                open_in_right(opened, (f"#{j['issue']} " if j['issue'] else '') + j['title'])
                continue
            if k in (curses.KEY_LEFT, 'h'):
                cfg['collapsed'].add(section)
            elif k in (curses.KEY_RIGHT, 'l'):
                cfg['collapsed'].discard(section)
            elif section in cfg['collapsed']:
                cfg['collapsed'].discard(section)
            else:
                cfg['collapsed'].add(section)
            selected = ('cat', section)
            save_config(cfg)
        elif k == 'n' and row and row['kind'] == 'job':
            title = prompt(scr, f'제목({labeler.TITLE_MAX}자 이하): ', row['job']['title'])
            if title:
                save_manual(row['job']['id'], row['job'], title=title[:labeler.TITLE_MAX])
                jobs, loaded_at = load_jobs(), time.time()
        elif k == 'i' and row and row['kind'] == 'job':
            current = row['job']['label'].get('issue') if row['job']['label'] else row['job']['issue']
            answer = prompt(scr, '일감 번호(비우면 없음): ', current or '', replace=True)
            if answer is not None:
                num = answer.lstrip('#').strip()
                if num == '' or re.fullmatch(r'\d{6}', num):
                    save_manual(row['job']['id'], row['job'], issue=num or None)
                    jobs, loaded_at = load_jobs(), time.time()
                else:
                    message = '일감 번호는 6자리 숫자입니다'
        elif k == 'N':
            target = UNSORTED if cat in (None, RECENT, FOCUS, SEARCH, REVIEW) else cat
            cwd = pick_cwd(target, jobs, cfg)
            name = prompt(scr, f'새 세션 이름({cwd}): ')
            perm = None
            if name is not None:
                perm = pick(scr, '권한 모드', [PERM_AUTO, PERM_MANUAL], PERM_AUTO)
            if name is not None and perm:
                message = '새 백그라운드 세션을 시작합니다…'
                draw(scr, rows, cursor, opened, now, jobs, message, mode)
                try:
                    extra = (['-n', name] if name else []) + (['--permission-mode', 'default'] if perm == PERM_MANUAL else [])
                    jid = start_background(extra, cwd)
                    if cat and cat != UNSORTED:
                        cfg['assign'][jid] = cat
                        save_config(cfg)
                    if name:
                        save_manual(jid, {'issue': None, 'title': name}, title=name[:labeler.TITLE_MAX])
                    jobs, loaded_at = load_jobs(), time.time()
                    selected, opened = ('job', RECENT, jid), jid
                    open_in_right(jid, name or '새 세션')
                    message = ''
                except Exception as e:
                    message = f'새 세션 실패: {e}'
        elif k == 'B' and row and row['kind'] == 'job':
            j = row['job']
            if j['kind'] != 'interactive':
                message = '이미 백그라운드 세션입니다'
            else:
                answer = prompt(scr, f"'{fit(j['title'], 16)}' 대화형 세션을 종료하고 백그라운드로 이어갈까요? (y/N): ")
                if answer and answer.lower() == 'y':
                    message = '백그라운드로 옮기는 중…'
                    draw(scr, rows, cursor, opened, now, jobs, message, mode)
                    try:
                        jid = move_to_background(j)
                        if j['id'] not in cfg['assign'] and category_of(j, cfg) != UNSORTED:
                            cfg['assign'][jid] = category_of(j, cfg)
                            save_config(cfg)
                        jobs, loaded_at = load_jobs(), time.time()
                        selected, opened = ('job', RECENT, jid), jid
                        open_in_right(jid, (f"#{j['issue']} " if j['issue'] else '') + j['title'])
                        message = ''
                    except Exception as e:
                        message = f'옮기기 실패: {e}'
        elif k == 't' and row and row['kind'] == 'job':
            AUTO.force(row['job']['id'])
            message = '자동 제목을 다시 만듭니다'
        elif k == 'm' and row and row['kind'] == 'job':
            new = '+ 새 카테고리'
            choice = pick(scr, '이동할 카테고리', cfg['categories'] + [UNSORTED, new], cat)
            if choice == new:
                choice, message = ask_name(scr, cfg, '새 카테고리: ')
                if choice:
                    cfg['categories'].append(choice)
                    message = ''
            if choice and choice != cat:
                jid = row['job']['id']
                if choice == UNSORTED:
                    cfg['assign'][jid] = UNSORTED
                else:
                    cfg['assign'][jid] = choice
                save_config(cfg)
                message = f"→ {choice} 로 옮겼습니다"
        elif k in ('J', 'K'):
            heads = [i for i, r in enumerate(rows) if r['kind'] == 'cat']
            if k == 'J':
                nxt = [i for i in heads if i > cursor]
                cursor = nxt[0] if nxt else cursor
            else:
                prv = [i for i in heads if i < cursor]
                cursor = prv[-1] if prv else cursor
            selected = row_key(rows[cursor]) if rows else None
        elif k == 'E':
            mode = 'edit'
            selected = ('cat', cat) if cat in cfg['categories'] else None
            cursor = 0
        if k in (curses.KEY_DOWN, 'j', curses.KEY_UP, 'k', curses.KEY_NPAGE, curses.KEY_PPAGE,
                 'g', 'G', curses.KEY_HOME, curses.KEY_END):
            cursor = max(0, min(cursor, len(rows) - 1))
            selected = row_key(rows[cursor]) if rows else None


if __name__ == '__main__':
    if '--list' in sys.argv:
        now = time.time()
        for r in build_rows(load_jobs(), load_config(), now, True, False):
            if r['kind'] == 'cat':
                print(f"{'▸' if r['collapsed'] else '▾'} {r['cat']}  ● {r['needs']}  ⠋ {r['active']}  전체 {r['total']}")
            else:
                j = r['job']
                off = '종료 ' if j['kind'] == 'ended' else ''
                num = f"{r['num']} " if r.get('num') else ('★ ' if j.get('pinned') else '')
                mk = MARK[j['group']] if j['group'] == 'active' or not j.get('wstatus') else {'important': '▲', 'review': '◆'}.get(j['wstatus'], '✓')
                print(f"  {num}{mk} {('#' + j['issue'] + ' ') if j['issue'] else ''}{j['title']}  [{off}{age(now - j['updated'])}]")
                if j['group'] == 'needs' and j['note'] and j.get('wstatus') not in QUIET_STATES:
                    print(f"      {j['note']}")
        sys.exit(0)
    locale.setlocale(locale.LC_ALL, '')
    os.environ.setdefault('ESCDELAY', '25')
    curses.wrapper(main)
    if os.environ.get('TMUX_PANE'):
        tmux('kill-window', '-t', os.environ['TMUX_PANE'])
