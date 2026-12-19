"""Fetch one daily snapshot of public data about Claude Code plugins and skills.

Standard library only. Reads public sources through their official APIs:
  - GitHub REST API (marketplace manifests, Anthropic's published install stats, repo facts, releases,
    issues, security advisories), with the token in GITHUB_TOKEN (the Action's built-in token)
  - npm downloads API (api.npmjs.org) for packages that plugins start with npx
  - Hacker News search API (hn.algolia.com) for public discussion links

Writes data/snapshots/<YYYY-MM-DD>.json, data/latest.json and data/installs_history.json.
Nothing here reads the machine it runs on except this repo's own data folder.
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
SNAP = os.path.join(DATA, 'snapshots')
UA = 'claude-plugin-leaderboard (+https://github.com; daily public stats)'

MARKETPLACES = [   # official marketplaces only (scope decision, 19 Dec 2026)
    ('anthropics/claude-plugins-official', '.claude-plugin/marketplace.json'),
    ('anthropics/knowledge-work-plugins', '.claude-plugin/marketplace.json'),
    ('anthropics/skills', '.claude-plugin/marketplace.json'),
]
STATS_REPO = 'anthropics/claude-plugins-official'
STATS_PATH = 'stats/plugin-installs.json'
STATS_BRANCH = 'stats'
MIN_REMAINING = 40          # stop calling GitHub when this many requests are left
SLOW_GROUPS = 3             # issues / advisories / HN refreshed for one third of repos per day

# Community marketplaces: public GitHub repos with a .claude-plugin/marketplace.json (scope added 19 Dec 2026).
# Found through GitHub repository search (topics and names), confirmed by reading the file; rechecked weekly.
COMMUNITY_MAX = 100
COMMUNITY_MIN_STARS = 20
COMMUNITY_MAX_CHECKS = 350      # file checks per weekly rediscovery
COMMUNITY_RECHECK_DAYS = 7
COMMUNITY_NEGATIVE_DAYS = 30    # a repo without the file is not checked again for this long
COMMUNITY_QUERIES = [
    'topic:claude-code-plugin', 'topic:claude-code-plugins', 'topic:claude-plugin', 'topic:claude-plugins',
    'topic:claude-code-marketplace', 'topic:claude-marketplace', 'topic:claude-code-skills', 'topic:claude-skills',
    'topic:agent-skills', 'topic:claude-code', 'claude plugins in:name', 'claude marketplace in:name,description',
]
COMMUNITY_LABEL = 'community (GitHub)'

TOKEN = os.environ.get('GITHUB_TOKEN', '')
state = {'remaining': 5000, 'calls': 0, 'skipped': 0}


class Budget(Exception):
    pass


def http(url, headers=None, raw=False, tries=4):
    h = {'User-Agent': UA}
    h.update(headers or {})
    for attempt in range(tries):
        req = urllib.request.Request(url, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                body = r.read()
                return (body if raw else json.loads(body or b'null')), dict(r.headers)
        except urllib.error.HTTPError as e:
            hdr = dict(e.headers or {})
            if e.code in (403, 429) and ('retry-after' in {k.lower() for k in hdr} or hdr.get('X-RateLimit-Remaining') == '0'):
                wait = int(hdr.get('Retry-After') or hdr.get('retry-after') or 0)
                if not wait and hdr.get('X-RateLimit-Reset'):
                    wait = max(0, int(hdr['X-RateLimit-Reset']) - int(time.time())) + 1
                if wait > 300:
                    raise Budget(f'rate limited for {wait}s')
                time.sleep(max(wait, 60 * (attempt + 1)) if attempt else max(wait, 5))
                continue
            if e.code in (404, 409, 410, 451):
                return None, hdr
            if e.code >= 500 and attempt < tries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < tries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            raise
    return None, {}


def gh(path, accept='application/vnd.github+json', raw=False, params=None):
    if state['remaining'] <= MIN_REMAINING:
        raise Budget('GitHub request budget used up for this run')
    url = 'https://api.github.com' + path + ('?' + urllib.parse.urlencode(params) if params else '')
    h = {'Accept': accept, 'X-GitHub-Api-Version': '2022-11-28'}
    if TOKEN:
        h['Authorization'] = 'Bearer ' + TOKEN
    body, hdr = http(url, h, raw=raw)
    state['calls'] += 1
    rem = hdr.get('X-RateLimit-Remaining') or hdr.get('x-ratelimit-remaining')
    res = (hdr.get('X-RateLimit-Resource') or hdr.get('x-ratelimit-resource') or 'core').lower()
    if res != 'core':           # search has its own small per-minute limit; never mix it into the core budget
        state['search_calls'] = state.get('search_calls', 0) + 1
        state['calls'] -= 1
    elif rem is not None:
        state['remaining'] = int(rem)
    return body, hdr


def gh_file(repo, path, ref=None):
    body, _ = gh(f'/repos/{repo}/contents/{urllib.parse.quote(path)}', 'application/vnd.github.raw',
                 raw=True, params={'ref': ref} if ref else None)
    if body is None:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


EMAIL = re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+')


def clean(text, n=60):
    t = EMAIL.sub('[email]', ' '.join(str(text or '').split()))
    w = t.split()
    return ' '.join(w[:n]) + ('…' if len(w) > n else '')


def repo_of(url):
    m = re.match(r'https?://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$', (url or '').strip())
    return f'{m.group(1)}/{m.group(2)}' if m else None


# ---------------------------------------------------------------- marketplaces and installs

def load_marketplaces():
    entries, renames = [], {}
    for repo, path in MARKETPLACES:
        mk = gh_file(repo, path)
        if not mk:
            print(f'warning: no marketplace file in {repo}', file=sys.stderr)
            continue
        mname = mk.get('name') or repo.split('/')[1]
        renames.update(mk.get('renames') or {})
        for p in mk.get('plugins', []):
            src = p.get('source')
            src_repo, sub, sha, ref, kind = repo, None, None, None, 'in-marketplace'
            if isinstance(src, str):
                sub = src.lstrip('./') or None
            elif isinstance(src, dict):
                kind = src.get('source')
                if kind in ('url', 'git-subdir', 'github'):
                    src_repo = repo_of(src.get('url')) or (src.get('repo') if kind == 'github' else None)
                    sub, sha, ref = src.get('path'), src.get('sha'), src.get('ref')
                else:
                    src_repo = repo_of(p.get('homepage'))
            author = p.get('author') or {}
            entries.append({
                'id': f"{p['name']}@{mname}", 'name': p['name'], 'display': p.get('displayName') or p['name'],
                'marketplace': mname, 'marketplace_repo': repo,
                'kind': 'skills' if p.get('skills') or repo == 'anthropics/skills' else 'plugin',
                'description': clean(p.get('description'), 45), 'category': p.get('category') or '',
                'author': clean(author.get('name') if isinstance(author, dict) else author, 8),
                'homepage': p.get('homepage') or '', 'repo': src_repo, 'path': sub,
                'source_kind': kind, 'pinned_sha': sha, 'pinned_ref': ref, 'version': p.get('version'),
                'skills': [s.split('/')[-1] for s in (p.get('skills') or [])],
            })
    return entries, renames


def installs(renames):
    """Anthropic's published all-time unique installs (weekly). Back-fills history from the stats branch once."""
    hist_path = os.path.join(DATA, 'installs_history.json')
    hist = json.load(open(hist_path, encoding='utf-8')) if os.path.exists(hist_path) else {'points': {}}
    commits, _ = gh(f'/repos/{STATS_REPO}/commits', params={'sha': STATS_BRANCH, 'path': STATS_PATH, 'per_page': 100})
    for c in reversed(commits or []):
        sha = c['sha']
        if any(p.get('sha') == sha for p in hist['points'].values()):
            continue
        try:
            f = gh_file(STATS_REPO, STATS_PATH, sha)
        except Budget:
            break
        if not f:
            continue
        day = (f.get('generated_at') or c['commit']['committer']['date'])[:10]
        counts = {}
        for r in f.get('plugins', []):
            name, _, mk = r['plugin'].partition('@')
            name = renames.get(name, name)
            counts[f'{name}@{mk}'] = r.get('unique_installs')
        hist['points'][day] = {'sha': sha, 'generated_at': f.get('generated_at'), 'counts': counts}
    with open(hist_path, 'w', encoding='utf-8') as fh:
        json.dump(hist, fh, separators=(',', ':'), sort_keys=True)
    return hist


# ---------------------------------------------------------------- community marketplaces

def discover_community(prev):
    """Public repos that publish a Claude Code marketplace file, most-starred first. Weekly; otherwise reuse."""
    if prev.get('checked_at') and (dt.date.fromisoformat(today()) - dt.date.fromisoformat(prev['checked_at'])).days < COMMUNITY_RECHECK_DAYS:
        return prev
    official = {r.lower() for r, _ in MARKETPLACES}
    cands = {}
    for q in COMMUNITY_QUERIES:
        for page in (1, 2):
            try:
                body, _ = gh('/search/repositories', params={'q': f'{q} stars:>={COMMUNITY_MIN_STARS} fork:false archived:false',
                                                              'sort': 'stars', 'order': 'desc', 'per_page': 100, 'page': page})
            except Budget:
                return prev or {}
            time.sleep(2.5)                       # search allows 30 requests a minute
            items = (body or {}).get('items') or []
            for it in items:
                full = it['full_name']
                if full.lower() in official or it['owner']['login'].lower() == 'anthropics':
                    continue
                cands[full] = it
            if len(items) < 100:
                break
    neg = {r: day for r, day in (prev.get('not_marketplace') or {}).items()
           if (dt.date.fromisoformat(today()) - dt.date.fromisoformat(day)).days < COMMUNITY_NEGATIVE_DAYS}
    found, checks = [], 0
    for full, it in sorted(cands.items(), key=lambda kv: -kv[1]['stargazers_count']):
        if len(found) >= COMMUNITY_MAX or checks >= COMMUNITY_MAX_CHECKS:
            break
        if full in neg:
            continue
        try:
            mk = gh_file(full, '.claude-plugin/marketplace.json')
        except Budget:
            break
        checks += 1
        if not isinstance(mk, dict) or not isinstance(mk.get('plugins'), list) or not mk['plugins']:
            neg[full] = today()
            continue
        owner = mk.get('owner') or {}
        names = [p.get('name') for p in mk['plugins'] if isinstance(p, dict) and p.get('name')]
        found.append({
            'repo': full, 'name': clean(mk.get('name'), 6) or full.split('/')[1],
            'description': clean(mk.get('description') or (mk.get('metadata') or {}).get('description') or it.get('description'), 40),
            'owner_name': clean(owner.get('name') if isinstance(owner, dict) else owner, 8) or it['owner']['login'],
            'plugin_count': len(names), 'plugins': [clean(n, 3) for n in names[:40]],
        })
    if len(found) < 10 and prev.get('marketplaces'):   # a failed search week must not wipe the list
        return prev
    return {'checked_at': today(), 'queries': COMMUNITY_QUERIES, 'min_stars': COMMUNITY_MIN_STARS,
            'candidates': len(cands), 'file_checks': checks, 'marketplaces': found, 'not_marketplace': neg}


def community_entries(comm):
    out = []
    for m in comm.get('marketplaces') or []:
        out.append({
            'id': f"{m['repo']}@community", 'name': m['repo'].split('/')[1], 'display': m['name'],
            'marketplace': COMMUNITY_LABEL, 'marketplace_repo': m['repo'], 'kind': 'marketplace',
            'description': m['description'], 'category': '', 'author': m['owner_name'],
            'homepage': f"https://github.com/{m['repo']}", 'repo': m['repo'], 'path': None,
            'source_kind': 'community', 'pinned_sha': None, 'pinned_ref': None, 'version': None, 'skills': [],
            'plugin_count': m['plugin_count'], 'plugins': m['plugins'],
        })
    return out


# ---------------------------------------------------------------- per-repo facts

def slow_facts(repo):
    out = {}
    issues, _ = gh(f'/repos/{repo}/issues', params={'state': 'all', 'sort': 'comments', 'direction': 'desc', 'per_page': 30})
    top, bug, sec = [], 0, 0
    for i in issues or []:
        labels = [l['name'].lower() for l in i.get('labels', [])]
        is_pr = 'pull_request' in i
        if i['state'] == 'open' and not is_pr:
            bug += any('bug' in l for l in labels)
            sec += any('secur' in l or 'vulnerab' in l for l in labels)
        if not is_pr and len(top) < 3 and i.get('comments', 0) >= 2:
            top.append({'title': clean(i['title'], 14), 'url': i['html_url'], 'comments': i['comments'],
                        'reactions': (i.get('reactions') or {}).get('total_count', 0), 'state': i['state']})
    out['issues_top'], out['open_bug_in_top30'], out['open_security_in_top30'] = top, bug, sec
    adv, _ = gh(f'/repos/{repo}/security-advisories', params={'state': 'published', 'per_page': 20})
    out['advisories'] = [{'id': a.get('ghsa_id'), 'severity': a.get('severity'), 'published': (a.get('published_at') or '')[:10],
                          'url': a.get('html_url')} for a in (adv or [])]
    out['hn'] = hn(repo)
    out['slow_at'] = today()
    return out


def hn(repo):
    q = urllib.parse.urlencode({'query': f'github.com/{repo}', 'tags': 'story', 'hitsPerPage': 5})
    try:
        body, _ = http(f'https://hn.algolia.com/api/v1/search?{q}', {'Accept': 'application/json'})
    except Exception:
        return None
    time.sleep(0.3)
    hits = []
    for h in (body or {}).get('hits', []):
        if f'github.com/{repo}'.lower() not in (h.get('url') or '').lower():
            continue
        hits.append({'title': clean(h.get('title'), 14), 'points': h.get('points') or 0,
                     'comments': h.get('num_comments') or 0, 'date': (h.get('created_at') or '')[:10],
                     'url': f"https://news.ycombinator.com/item?id={h['objectID']}"})
    return hits


def repo_facts(repo, prev, day_index):
    r, _ = gh(f'/repos/{repo}')
    if not r:
        return {'missing': True}
    f = {
        'stars': r.get('stargazers_count'), 'forks': r.get('forks_count'),
        'open_issues_and_prs': r.get('open_issues_count'), 'pushed_at': (r.get('pushed_at') or '')[:10],
        'created_at': (r.get('created_at') or '')[:10], 'license': (r.get('license') or {}).get('spdx_id'),
        'owner': r['owner']['login'], 'owner_type': r['owner']['type'], 'archived': r.get('archived'),
        'description': clean(r.get('description'), 40), 'default_branch': r.get('default_branch'),
    }
    rel, _ = gh(f'/repos/{repo}/releases/latest')
    if rel:
        f['release'] = {'tag': rel.get('tag_name'), 'date': (rel.get('published_at') or '')[:10],
                        'asset_downloads': sum(a.get('download_count', 0) for a in rel.get('assets', []))}
    slow_keys = ('issues_top', 'open_bug_in_top30', 'open_security_in_top30', 'advisories', 'hn', 'slow_at')
    if not prev.get('slow_at') or sum(map(ord, repo)) % SLOW_GROUPS == day_index % SLOW_GROUPS:
        f.update(slow_facts(repo))
    else:
        f.update({k: prev.get(k) for k in slow_keys})
    return f


# ---------------------------------------------------------------- npm

NPX = re.compile(r'^(@?[\w.-]+(?:/[\w.-]+)?)(?:@([\w.^~<>=*-]+))?$')


def npm_packages(entries):
    """npx packages named in .mcp.json of plugins kept inside the marketplace repos."""
    found = {}
    for e in entries:
        if e['source_kind'] != 'in-marketplace' or not e['path']:
            continue
        try:
            m = gh_file(e['marketplace_repo'], f"{e['path']}/.mcp.json")
        except Budget:
            break
        if not isinstance(m, dict):
            continue
        servers = m.get('mcpServers', m)
        for s in servers.values() if isinstance(servers, dict) else []:
            if not isinstance(s, dict) or s.get('command') not in ('npx', 'bunx', 'pnpx'):
                continue
            args = [a for a in s.get('args', []) if isinstance(a, str) and not a.startswith('-')]
            mm = NPX.match(args[0]) if args else None
            if mm:
                found.setdefault(e['id'], []).append({'package': mm.group(1), 'spec': mm.group(2) or '(none)',
                                                      'pinned': bool(mm.group(2) and re.match(r'^\d', mm.group(2)))})
    return found


def npm_downloads(names):
    out = {}
    for n in sorted(set(names)):
        row = {}
        for period in ('last-day', 'last-week', 'last-month'):
            try:
                body, _ = http(f'https://api.npmjs.org/downloads/point/{period}/{urllib.parse.quote(n, safe="@/")}')
            except Exception:
                body = None
            row[period] = (body or {}).get('downloads')
            time.sleep(0.25)
        out[n] = row
    return out


# ---------------------------------------------------------------- main

def today():
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def main():
    os.makedirs(SNAP, exist_ok=True)
    latest_path = os.path.join(DATA, 'latest.json')
    prev = json.load(open(latest_path, encoding='utf-8')) if os.path.exists(latest_path) else {}
    prev_repos = prev.get('repos', {})
    day_index = dt.date.today().toordinal()
    notes = []
    entries, renames = load_marketplaces()
    hist = installs(renames)
    try:
        community = discover_community(prev.get('community') or {})
    except Exception as e:                       # discovery must never stop the official table
        notes.append(f'community discovery failed: {type(e).__name__}')
        community = prev.get('community') or {}
    entries += community_entries(community)
    repos, order = {}, sorted({e['repo'] for e in entries if e['repo']},
                              key=lambda r: prev_repos.get(r, {}).get('refreshed', ''))   # stalest first
    for repo in order:
        try:
            f = repo_facts(repo, prev_repos.get(repo, {}), day_index)
            f['refreshed'] = today()
        except Budget as e:
            notes.append(f'{e}; {len(order) - len(repos)} repos kept from the previous snapshot')
            for r in order:
                if r not in repos:
                    repos[r] = dict(prev_repos.get(r, {}), stale=True)
            break
        repos[repo] = f
    npx = prev.get('npx')
    if npx is None or day_index % 7 == 0:          # .mcp.json files change rarely: rescan weekly
        try:
            npx = npm_packages(entries)
        except Budget:
            npx = prev.get('npx', {})
    npm = npm_downloads([p['package'] for v in npx.values() for p in v])
    snap = {
        'date': today(), 'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'sources': {'marketplaces': [m for m, _ in MARKETPLACES],
                    'community': {k: community.get(k) for k in ('checked_at', 'queries', 'min_stars', 'candidates', 'file_checks')},
                    'installs': f'https://github.com/{STATS_REPO}/blob/{STATS_BRANCH}/{STATS_PATH}',
                    'installs_latest': max(hist['points']) if hist['points'] else None},
        'entries': entries, 'repos': repos, 'npx': npx, 'npm': npm, 'community': community,
        'run': {'github_calls': state['calls'], 'github_search_calls': state.get('search_calls', 0),
                'github_remaining': state['remaining'], 'notes': notes},
    }
    with open(latest_path, 'w', encoding='utf-8') as fh:
        json.dump(snap, fh, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    slim = {'date': snap['date'], 'generated_at': snap['generated_at'], 'npm': npm,     # only what changes day to day
            'repos': {r: {'stars': f.get('stars'), 'forks': f.get('forks'), 'open_issues_and_prs': f.get('open_issues_and_prs'),
                          'release': {'tag': (f.get('release') or {}).get('tag'),
                                      'asset_downloads': (f.get('release') or {}).get('asset_downloads')},
                          'stale': f.get('stale')} for r, f in repos.items()}}
    with open(os.path.join(SNAP, f"{snap['date']}.json"), 'w', encoding='utf-8') as fh:
        json.dump(slim, fh, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    print(f"snapshot {snap['date']}: {len(entries)} entries, {len(repos)} repos, "
          f"{len(community.get('marketplaces') or [])} community marketplaces, "
          f"{len(npm)} npm packages, {state['calls']} GitHub calls + {state.get('search_calls', 0)} searches, {state['remaining']} left; {'; '.join(notes) or 'ok'}")


if __name__ == '__main__':
    main()
