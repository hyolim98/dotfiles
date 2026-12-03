import os
import re
import subprocess
import sys
import time

import labeler

MAX_TERMS = 6
MAX_CANDIDATES = 15
SNIPPETS = 2
SNIPPET_CUT = 140
MAX_RESULTS = 8

TERMS_SYSTEM = """너는 대화 기록 검색어를 만드는 도구다. 사용자가 찾는 작업 세션을 설명하면, 대화 기록에서 grep 으로 찾을 검색어를 뽑는다.
- 고유명사(고객사, 사이트, 제품), 일감 번호(6자리), 기술 용어 위주로 2~6개.
- 띄어쓰기 변형, 줄임말, 영문·약어 표기도 포함한다. 예: "한국전기안전공사" → "한국전기안전공사", "전기안전공사", "KESCO".
- "관련", "세션", "찾아", "작업", "대화" 같은 일반어는 넣지 않는다.
- 각 검색어는 그대로 문자열 검색에 쓰이므로 2글자 이상, 정규식 기호 없이 쓴다."""

TERMS_SCHEMA = {
    'type': 'object',
    'properties': {'terms': {'type': 'array', 'items': {'type': 'string', 'minLength': 2, 'maxLength': 40},
                             'minItems': 1, 'maxItems': MAX_TERMS}},
    'required': ['terms'],
    'additionalProperties': False,
}

RANK_SYSTEM = f"""너는 사용자가 찾는 작업 세션을 고르는 도구다. 질의와 세션 후보 목록을 받는다.
후보마다 id, 일감 번호, 제목, 카테고리, 검색어 언급 횟수, 언급 대목이 있다. 언급 횟수가 0 인 세션은 제목만 있다.
- 질의와 실제로 관련 있는 세션만 관련도 순으로 최대 {MAX_RESULTS}개 고른다. 관련 없으면 빈 목록.
- 언급 대목이 질의의 대상을 실제로 다루는지 본다. 검색어가 지나가듯 한 번 나온 세션은 낮게 둔다.
- reason 은 왜 관련 있는지 한국어 30자 이내."""

RANK_SCHEMA = {
    'type': 'object',
    'properties': {'results': {'type': 'array', 'maxItems': MAX_RESULTS, 'items': {
        'type': 'object',
        'properties': {'id': {'type': 'string'}, 'reason': {'type': 'string', 'maxLength': 60}},
        'required': ['id', 'reason'], 'additionalProperties': False}}},
    'required': ['results'],
    'additionalProperties': False,
}


def transcript_of(job):
    ref = job.get('ref') or {}
    if not ref and job.get('sid'):
        ref = {'sessionId': job['sid']}
    if not ref:
        try:
            ref = labeler.load_state(job['id'])
        except Exception:
            return None
    return labeler.find_transcript(ref)


def grep_counts(paths, terms):
    counts = {p: 0 for p in paths}
    for term in terms:
        r = subprocess.run(['grep', '-c', '-F', '--', term, *paths], capture_output=True, text=True)
        for line in r.stdout.splitlines():
            path, _, n = line.rpartition(':')
            if path in counts and n.isdigit():
                counts[path] += int(n)
    return counts


def snippets(path, terms):
    args = ['grep', '-F', '-m', str(SNIPPETS * 4)]
    for t in terms:
        args += ['-e', t]
    r = subprocess.run(args + ['--', path], capture_output=True, text=True, errors='replace')
    out = []
    for line in r.stdout.splitlines():
        pos = min((i for i in (line.find(t) for t in terms) if i >= 0), default=-1)
        if pos < 0:
            continue
        piece = line[max(0, pos - 60):pos + 80]
        piece = re.sub(r'\\[nrt]', ' ', piece)
        piece = re.sub(r'\s+', ' ', piece).strip()
        if re.search(r'[A-Za-z0-9+/]{40,}', piece):
            continue
        if piece and piece not in out:
            out.append(piece[:SNIPPET_CUT])
        if len(out) >= SNIPPETS:
            break
    return out


def search(query, jobs, category_of, exclude=(), extra=None, rejected=()):
    started = time.time()
    ask = query + (f'\n추가 조건: {extra}' if extra else '')
    terms = labeler.claude_json(TERMS_SYSTEM, TERMS_SCHEMA, ask, timeout=60).get('terms') or []
    terms = [t.strip() for t in terms if isinstance(t, str) and len(t.strip()) >= 2][:MAX_TERMS]
    exclude = set(exclude)
    pool = [j for j in jobs if j['group'] != 'empty' and j['id'] not in exclude]
    paths = {}
    for j in pool:
        p = transcript_of(j)
        if p:
            paths[j['id']] = p
    counts = grep_counts(sorted(set(paths.values())), terms) if terms and paths else {}
    hits = sorted((j for j in pool if counts.get(paths.get(j['id']), 0) > 0),
                  key=lambda j: -counts[paths[j['id']]])[:MAX_CANDIDATES]
    lines = [f'질의: {query}']
    if extra:
        lines.append(f'추가 조건: {extra}')
    if rejected:
        lines.append('사용자가 이미 열어 보고 찾던 세션이 아니라고 한 것: ' + '; '.join(rejected))
    lines += [f"검색어: {', '.join(terms)}", '', '## 검색어가 나온 세션']
    for j in hits:
        lines.append(f"- id={j['id']} 일감={j['issue'] or '-'} 제목={j['title']} 카테고리={category_of(j)} 언급={counts[paths[j['id']]]}")
        for snip in snippets(paths[j['id']], terms):
            lines.append(f'    · {snip}')
    hit_ids = {j['id'] for j in hits}
    lines += ['', '## 나머지 세션(제목만)']
    for j in pool:
        if j['id'] not in hit_ids:
            lines.append(f"- id={j['id']} 일감={j['issue'] or '-'} 제목={j['title']} 카테고리={category_of(j)}")
    data = labeler.claude_json(RANK_SYSTEM, RANK_SCHEMA, '\n'.join(lines), timeout=90)
    by_id = {j['id']: j for j in pool}
    results = []
    for r in data.get('results') or []:
        j = by_id.get(str(r.get('id', ''))[:8])
        if j and all(j is not x for x, _ in results):
            results.append((j, re.sub(r'\s+', ' ', str(r.get('reason') or '')).strip()))
    return {'terms': terms, 'results': results, 'sec': round(time.time() - started, 1),
            'hits': {j['id']: counts[paths[j['id']]] for j in hits}}


if __name__ == '__main__':
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import fleet
    cfg = fleet.load_config()
    out = search(' '.join(sys.argv[1:]), fleet.load_jobs(), lambda j: fleet.category_of(j, cfg))
    print('terms:', out['terms'], f"({out['sec']}s)")
    for j, reason in out['results']:
        print(f"  {j['id']} {('#' + j['issue'] + ' ') if j['issue'] else ''}{j['title']}  — {reason}  [언급 {out['hits'].get(j['id'], 0)}]")
