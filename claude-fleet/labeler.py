#!/usr/bin/env python3
import collections
import glob
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

TITLE_MAX = 20
HEAD_PROMPTS = 5
TAIL_PROMPTS = 8
PROMPT_CUT = 300
SUMMARY_CUT = 1500
MODEL = os.environ.get('FLEET_LABEL_MODEL', 'haiku')
TIMEOUT = 120

CONFIG_DIR = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')
JOBS_DIR = os.path.join(CONFIG_DIR, 'jobs')
PROJECTS_DIR = os.path.join(CONFIG_DIR, 'projects')
SESSIONS_DIR = os.path.join(CONFIG_DIR, 'sessions')
LABELS = os.environ.get('FLEET_LABELS') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'labels.json')

SYSTEM = f"""너는 Claude Code 작업 세션에 라벨을 붙이는 도구다. 입력은 한 세션의 사용자 요청 일부와 작업 흔적이다.

다음을 정해 JSON으로만 답한다.
- issue: 이 세션이 처리하려는 주 Redmine 일감 번호(6자리 숫자 문자열). 없으면 null.
  - 판단 우선순위: 1) 세션 첫 요청에서 다루는 일감 2) 작업 흔적의 feature_r<번호> 브랜치, "R #<번호>" 커밋 3) 대화 전반에서 실제로 작업한 일감
  - 대화 중에 참고·비교·연관으로 언급된 다른 일감은 issue로 고르지 않고 related에 넣는다.
  - 최근에 언급됐다는 이유만으로 고르지 않는다.
  - 포크 세션이면 "이 세션의 요청"을 기준으로 정한다. "부모 세션 맥락"은 이어받은 배경일 뿐이다.
- related: 주 일감 외에 언급된 일감 번호 목록(최대 5개).
- title: 세션이 무엇을 하는지 한국어 명사구, {TITLE_MAX}자 이하. 핵심어를 앞에 둔다.
  - 일감 번호, 따옴표, 마침표, 마크다운 기호를 넣지 않는다.
  - 예: "Ceph OSD 상태 표시 오류 수정", "백업 정리 비동기 알림", "fleet 대시보드 개선"
"""

SCHEMA = {
    'type': 'object',
    'properties': {
        'issue': {'type': ['string', 'null'], 'pattern': r'^\d{6}$'},
        'related': {'type': 'array', 'items': {'type': 'string', 'pattern': r'^\d{6}$'}, 'maxItems': 5},
        'title': {'type': 'string', 'minLength': 1, 'maxLength': TITLE_MAX},
    },
    'required': ['issue', 'related', 'title'],
    'additionalProperties': False,
}

TAG_BLOCK = re.compile(r'<(system-reminder|task-notification|local-command-stdout|local-command-stderr|command-message|command-args)>[\s\S]*?</\1>')
TAG = re.compile(r'</?[a-z-]+(?:\s[^>]*)?>')
GIT_CMD = re.compile(r'\bgit\b|git_workflow')
BRANCH = re.compile(r'feature_r(\d{6})(?!\d)')
COMMIT = re.compile(r'R #(\d{6})(?!\d)')


PASTED = re.compile(r'<pasted_content[^>]*>[\s\S]*?</pasted_content[^>]*>')


def clean(text):
    text = PASTED.sub(' [붙여넣기] ', text)
    text = TAG_BLOCK.sub('', text)
    text = TAG.sub('', text)
    return re.sub(r'\s+', ' ', text).strip()


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(p, dict) and p.get('type') == 'tool_result' for p in content):
            return ''
        return ' '.join(p.get('text', '') for p in content if isinstance(p, dict) and p.get('type') == 'text')
    return ''


def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace('Z', '+00:00')).timestamp()
    except Exception:
        return 0.0


def find_transcript(state):
    for sid in (state.get('resumeSessionId'), state.get('sessionId')):
        if not sid:
            continue
        hits = glob.glob(os.path.join(PROJECTS_DIR, '*', f'{sid}.jsonl'))
        if hits:
            return hits[0]
    path = state.get('linkScanPath')
    return path if path and os.path.exists(path) else None


def extract(transcript, boundary=0.0):
    prompts, inherited, summary = [], [], ''
    signals = collections.Counter()
    with open(transcript, encoding='utf-8', errors='replace') as f:
        for line in f:
            try:
                d = json.loads(line)
            except Exception:
                continue
            kind = d.get('type')
            msg = d.get('message') or {}
            if kind == 'user':
                text = text_of(msg.get('content'))
                if not text:
                    continue
                if d.get('isCompactSummary'):
                    if not summary:
                        summary = clean(text)[:SUMMARY_CUT]
                    continue
                if d.get('isMeta'):
                    continue
                text = clean(text)
                if text and not text.startswith('/') and not text.startswith('Caveat:'):
                    own = not boundary or parse_ts(d.get('timestamp')) >= boundary
                    (prompts if own else inherited).append(text[:PROMPT_CUT])
            elif kind == 'assistant':
                if boundary and parse_ts(d.get('timestamp')) < boundary:
                    continue
                for part in msg.get('content') or []:
                    if isinstance(part, dict) and part.get('type') == 'tool_use':
                        command = str((part.get('input') or {}).get('command') or '')
                        if not GIT_CMD.search(command):
                            continue
                        blob = command
                        for n in BRANCH.findall(blob):
                            signals[f'feature_r{n} 브랜치'] += 1
                        for n in COMMIT.findall(blob):
                            signals[f'R #{n} 커밋'] += 1
    if len(prompts) > HEAD_PROMPTS + TAIL_PROMPTS:
        picked = prompts[:HEAD_PROMPTS] + ['…(중략)…'] + prompts[-TAIL_PROMPTS:]
    else:
        picked = prompts
    return picked, inherited[-3:], summary, signals


def build_input(state, picked, inherited, summary, signals):
    parts = [f"세션 이름: {state.get('name') or ''}", f"작업 디렉터리: {state.get('cwd') or ''}"]
    if summary and not inherited:
        parts.append(f'이전 대화 요약(앞부분):\n{summary}')
    if inherited:
        parts.append('부모 세션 맥락(포크 이전 마지막 요청):\n' + '\n'.join(f'- {p}' for p in inherited))
        parts.append('이 세션의 요청(포크 이후, 처음 → 최근 순):\n' + '\n'.join(f'- {p}' for p in picked))
    else:
        parts.append('사용자 요청(처음 → 최근 순):\n' + '\n'.join(f'- {p}' for p in picked))
    for key, label in (('needs', '현재 대기 질문'), ('detail', '현재 상태')):
        value = re.sub(r'\s+', ' ', str(state.get(key) or '')).strip()
        if value and not value.startswith('(idle'):
            parts.append(f'{label}: {value[:200]}')
    if signals:
        parts.append('작업 흔적:\n' + '\n'.join(f'- {k} ×{v}' for k, v in signals.most_common(8)))
    return '\n\n'.join(parts)


def claude_json(system, schema, text, timeout=TIMEOUT):
    cmd = ['claude', '-p', '--model', MODEL, '--system-prompt', system,
           '--json-schema', json.dumps(schema), '--output-format', 'json',
           '--tools', '', '--no-session-persistence', '--setting-sources', '',
           '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--disable-slash-commands']
    env = {k: v for k, v in os.environ.items() if k not in ('CLAUDE_CODE_PLUGIN_DIRS', 'CLAUDE_JOB_DIR')}
    r = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=timeout,
                       cwd=os.path.dirname(os.path.abspath(__file__)), env=env)
    try:
        out = json.loads(r.stdout)
    except Exception:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    if r.returncode != 0 or out.get('is_error'):
        raise RuntimeError(str(out.get('result') or r.stderr)[:300])
    data = out.get('structured_output')
    if data is None:
        data = json.loads(out.get('result') or '{}')
    return data


def ask_model(text):
    data = claude_json(SYSTEM, SCHEMA, text)
    title = re.sub(r'\s+', ' ', str(data.get('title') or '')).strip()[:TITLE_MAX]
    issue = data.get('issue')
    issue = issue if isinstance(issue, str) and re.fullmatch(r'\d{6}', issue) else None
    related = [x for x in data.get('related') or [] if isinstance(x, str) and re.fullmatch(r'\d{6}', x) and x != issue]
    return {'issue': issue, 'related': related[:5], 'title': title}


def load_labels():
    try:
        with open(LABELS, encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_label(jid, label):
    labels = load_labels()
    labels[jid] = label
    tmp = f'{LABELS}.{os.getpid()}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(labels, f, ensure_ascii=False, indent=2)
    os.replace(tmp, LABELS)


def load_state(jid):
    path = os.path.join(JOBS_DIR, jid, 'state.json')
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    for path in glob.glob(os.path.join(SESSIONS_DIR, '*.json')):
        try:
            with open(path, encoding='utf-8') as f:
                d = json.load(f)
        except Exception:
            continue
        if str(d.get('sessionId', '')).startswith(jid):
            return d
    for path in glob.glob(os.path.join(PROJECTS_DIR, '*', f'{jid}*.jsonl')):
        state = {'sessionId': os.path.basename(path)[:-6]}
        try:
            with open(path[:-6] + '/custom-title.json', encoding='utf-8') as f:
                state['name'] = json.load(f).get('customTitle')
        except Exception:
            pass
        return state
    raise RuntimeError('세션 정보를 찾지 못했습니다')


def make_label(jid):
    state = load_state(jid)
    transcript = find_transcript(state)
    boundary = parse_ts(state['forkBoundaryAt']) if state.get('forkBoundaryAt') else 0.0
    if transcript:
        picked, inherited, summary, signals = extract(transcript, boundary)
    else:
        picked, inherited, summary, signals = [], [], '', collections.Counter()
    intent = re.sub(r'\s+', ' ', str(state.get('intent') or '')).strip()
    if not picked and intent:
        picked = [intent[:PROMPT_CUT]]
    if not picked and not summary and not state.get('detail'):
        return {'empty': True, 'title': '', 'issue': None, 'related': [], 'source': 'auto', 'at': int(time.time())}, ''
    text = build_input(state, picked, inherited, summary, signals)
    started = time.time()
    label = ask_model(text)
    label.update({'source': 'auto', 'model': MODEL, 'at': int(time.time()), 'sec': round(time.time() - started, 1)})
    return label, text


def label_job(jid):
    label, text = make_label(jid)
    save_label(jid, label)
    return label, text


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('usage: labeler.py <job-id> [--show-input]', file=sys.stderr)
        sys.exit(2)
    label, text = label_job(sys.argv[1])
    if '--show-input' in sys.argv:
        print(text)
        print('----')
    print(json.dumps(label, ensure_ascii=False))
