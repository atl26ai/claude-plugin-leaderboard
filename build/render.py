"""Build the static site (site/) from data/latest.json, data/snapshots/*.json and data/installs_history.json.

Standard library only. Output: site/index.html, site/p/<entry>.html, site/about.html, site/suggestions.json,
site/data/latest.json, site/data/trends.json. Fails if the output holds anything that looks private
(Windows paths, local session ids, e-mail addresses, or a word from an optional local deny-list file).
"""
import datetime as dt
import glob
import html
import json
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
SITE = os.path.join(ROOT, 'site')
E = html.escape
WINDOWS = {'today': 1, '7d': 7, '30d': 30}


def load(p):
    with open(p, encoding='utf-8') as fh:
        return json.load(fh)


def d(s):
    return dt.date.fromisoformat(s[:10])


def at_or_before(series, day):
    """Value of a {date: value} series on the latest date <= day."""
    keys = [k for k in series if d(k) <= day and series[k] is not None]
    return series[max(keys)] if keys else None


def delta(series, now_day, days):
    if not series:
        return None
    cur = at_or_before(series, now_day)
    old = at_or_before(series, now_day - dt.timedelta(days=days))
    return None if cur is None or old is None else cur - old


def slug(entry_id):
    return re.sub(r'[^a-z0-9-]+', '-', entry_id.lower()).strip('-')


# ---------------------------------------------------------------- metrics

def build_rows(latest, snaps, hist):
    now = d(latest['date'])
    star_series, asset_series = {}, {}
    for s in snaps:
        for repo, f in s.get('repos', {}).items():
            if f.get('stars') is not None and not f.get('stale'):
                star_series.setdefault(repo, {})[s['date']] = f['stars']
            rel = f.get('release') or {}
            if rel.get('asset_downloads') is not None and not f.get('stale'):
                asset_series.setdefault(repo, {})[s['date']] = rel['asset_downloads']
    points = sorted(hist.get('points', {}).items())
    inst_series = {}
    for day, p in points:
        for k, v in p['counts'].items():
            inst_series.setdefault(k, {})[day] = v
    last_inst_day = d(points[-1][0]) if points else None
    prev_inst_day = d(points[-2][0]) if len(points) > 1 else None
    shared = {}
    for e in latest['entries']:
        shared[e['repo']] = shared.get(e['repo'], 0) + 1
    rows = []
    for e in latest['entries']:
        f = latest['repos'].get(e['repo'], {}) if e['repo'] else {}
        own_repo = e['repo'] and shared.get(e['repo'], 0) == 1
        ins = inst_series.get(e['id'], {})
        r = dict(e)
        r['slug'] = slug(e['id'])
        r['installs'] = at_or_before(ins, now) if ins else None
        r['installs_week'] = (ins.get(str(last_inst_day)) - ins[str(prev_inst_day)]
                              if prev_inst_day and ins.get(str(last_inst_day)) is not None and ins.get(str(prev_inst_day)) is not None else None)
        r['installs_week_dates'] = [str(prev_inst_day), str(last_inst_day)] if prev_inst_day else None
        r['installs_30d'] = delta(ins, now, 30) if ins else None
        r['stars'] = f.get('stars')
        r['shared_repo'] = not own_repo
        r['shared_with'] = shared.get(e['repo'], 0) - 1 if e['repo'] else 0
        for w, n in WINDOWS.items():
            g = delta(star_series.get(e['repo'], {}), now, n)
            r[f'stars_{w}'] = g if own_repo else None
            r[f'assets_{w}'] = delta(asset_series.get(e['repo'], {}), now, n) if own_repo else None
        pk = [p['package'] for p in latest.get('npx', {}).get(e['id'], [])]
        npm = [latest.get('npm', {}).get(p, {}) for p in pk]
        for w, key in (('today', 'last-day'), ('7d', 'last-week'), ('30d', 'last-month')):
            vals = [x.get(key) for x in npm if x.get(key) is not None]
            r[f'npm_{w}'] = sum(vals) if vals else None
        r['npm_packages'] = latest.get('npx', {}).get(e['id'], [])
        for k in ('license', 'pushed_at', 'created_at', 'open_issues_and_prs', 'owner', 'owner_type', 'archived',
                  'release', 'issues_top', 'open_bug_in_top30', 'open_security_in_top30', 'advisories', 'hn',
                  'refreshed', 'stale', 'forks'):
            r[k] = f.get(k)
        if not r['description']:
            r['description'] = f.get('description') or ''
        r['flags'] = supply_flags(r, now)
        r['say'] = what_users_say(r)
        rows.append(r)
    return rows, {'installs_last': str(last_inst_day) if last_inst_day else None,
                  'installs_prev': str(prev_inst_day) if prev_inst_day else None}


def supply_flags(r, now):
    f = []
    if r['source_kind'] == 'community':
        f.append(('warn', 'community marketplace: not reviewed by Anthropic'))
    if r['source_kind'] in ('url', 'git-subdir', 'github') and not r.get('pinned_sha'):
        f.append(('warn', 'source not pinned to a commit'))
    if r['source_kind'] == 'command':
        f.append(('warn', 'installed by running a command'))
    for p in r.get('npm_packages') or []:
        if not p['pinned']:
            f.append(('warn', f"npx {p['package']} runs without a fixed version ({p['spec']})"))
    if r.get('advisories'):
        f.append(('bad', f"{len(r['advisories'])} published security advisory(ies)"))
    if r.get('open_security_in_top30'):
        f.append(('bad', 'open issue labelled security'))
    if r.get('archived'):
        f.append(('bad', 'repository archived'))
    if r['repo'] and not r.get('license'):
        f.append(('warn', 'no licence detected'))
    if r.get('created_at') and (now - d(r['created_at'])).days < 180:
        f.append(('info', 'repository younger than 6 months'))
    if r.get('pushed_at') and (now - d(r['pushed_at'])).days > 180:
        f.append(('info', 'no commit for 6 months'))
    return f


def what_users_say(r):
    """Rule-based: counts and links only, never copied text."""
    parts = []
    top = r.get('issues_top') or []
    if top:
        parts.append(f"Most-discussed GitHub issues: {len(top)} linked below"
                     + (f"; {r['open_bug_in_top30']} open bug report(s) among the 30 most-discussed" if r.get('open_bug_in_top30') else '') + '.')
    hn = r.get('hn') or []
    if hn:
        pts = sum(h['points'] for h in hn)
        parts.append(f"Hacker News: {len(hn)} thread(s), {pts} points in total, latest {max(h['date'] for h in hn)}.")
    if r.get('shared_repo') and r['repo']:
        parts.append('Discussion is for the whole repository it lives in, not only this entry.')
    return ' '.join(parts) or 'No public discussion found yet.'


# ---------------------------------------------------------------- suggestions (public, generic)

PROFILE = ('Windows desktop; many parallel Claude Code sessions; Python standard-library scripts; '
           'browser automation and end-to-end testing; spreadsheets and office documents; '
           'knowledge maps and reusable skills; cost and context control')
NEEDS = {
    'browser automation / testing': ('playwright', 'browser', 'chrome', 'e2e', 'end-to-end', 'selenium'),
    'office documents': ('xlsx', 'excel', 'spreadsheet', 'docx', 'pptx', 'powerpoint', 'pdf'),
    'python': ('python', 'pyright', 'ruff', 'pytest'),
    'code review and simplification': ('code review', 'code-review', 'pull request review', 'simplif', 'lint'),
    'security': ('security', 'secret', 'vulnerab'),
    'memory and instruction files': ('memory', 'claude.md', 'claude-md'),
    'skill, hook and plugin authoring': ('plugin-dev', 'plugin development', 'skill-creator', 'skill creator', 'hookify', 'hooks'),
}
MIN_INSTALLS = 5000   # only entries many people already use; unknown installs are left out


def suggestions(rows, now):
    out = []
    for r in rows:
        text = f"{r['name']} {r['description']} {r['category']}".lower()
        hits = [n for n, kws in NEEDS.items() if any(k in text for k in kws)]
        if r['source_kind'] == 'community':     # suggestions come from the official marketplaces only
            continue
        if not hits or any(lvl == 'bad' for lvl, _ in r['flags']) or (r.get('installs') or 0) < MIN_INSTALLS:
            continue
        if r.get('pushed_at') and (now - d(r['pushed_at'])).days > 180:
            continue
        out.append((len(hits), r.get('installs') or 0, r, hits))
    out.sort(key=lambda x: (-x[0], -x[1]))
    items = []
    for n, _, r, hits in out[:15]:
        items.append({
            'plugin': r['id'], 'what': r['description'], 'why': 'matches: ' + ', '.join(hits),
            'fit': 'high' if n >= 2 else 'medium',
            'pinned_ref': r.get('pinned_sha') or r.get('pinned_ref') or r.get('version') or 'marketplace entry (pin the marketplace commit)',
            'supply_chain': {
                'official_marketplace': True, 'marketplace': r['marketplace'], 'repo': r['repo'],
                'licence': r.get('license'), 'owner_type': r.get('owner_type'),
                'repo_created': r.get('created_at'), 'last_commit': r.get('pushed_at'),
                'last_release': (r.get('release') or {}).get('date'),
                'advisories': len(r.get('advisories') or []), 'flags': [m for _, m in r['flags']],
            },
            'installs_all_time': r.get('installs'),
            'check_before_install': [
                'read plugin.json and .mcp.json: list hooks, MCP servers, scripts and anything run with npx/uvx',
                'install from the pinned commit or exact version, never latest',
                'check the repo for a change of owner or maintainers and for releases in the last 30 days',
                'check GitHub security advisories and the package registry for malicious-release reports',
                'a person approves the install; no agent installs on its own',
            ],
        })
    return {'generated_at': now.isoformat(), 'advisory_only': True, 'never_auto_install': True,
            'profile': PROFILE, 'method': 'keyword match of public descriptions to the profile needs, '
            'then installs (at least 5,000 all-time); entries with security advisories, open security issues, archived or stale repos are left out',
            'suggestions': items}


# ---------------------------------------------------------------- HTML

CSS = """
:root{--bg:#fafaf8;--fg:#1d1d1b;--mut:#6b6b66;--line:#e4e2dc;--acc:#3b5bdb;--card:#fff;--bad:#c92a2a;--warn:#b35c00;--ok:#2b8a3e}
@media(prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe6;--mut:#9b9a94;--line:#2e2d2a;--acc:#8ea2ff;--card:#1f1e1c;--bad:#ff8787;--warn:#ffb057;--ok:#8ce99a}}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;background:var(--bg);color:var(--fg)}
header,main,footer{max-width:1180px;margin:0 auto;padding:0 20px}header{padding-top:28px}h1{font-size:26px;margin:0 0 4px}
.sub{color:var(--mut);margin:0 0 18px}a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
nav.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}nav.tabs button,select,input{font:inherit;padding:6px 12px;border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:8px}
nav.tabs button[aria-pressed=true]{background:var(--fg);color:var(--bg)}.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:10px 0}
.note{color:var(--mut);font-size:13px}table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}th{font-size:12px;color:var(--mut);cursor:pointer;white-space:nowrap;user-select:none}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}tr:last-child td{border-bottom:0}.d{color:var(--mut);font-size:13px}
.flag{display:inline-block;font-size:11px;padding:1px 6px;border-radius:6px;margin:1px 2px 1px 0;border:1px solid currentColor}
.bad{color:var(--bad)}.warn{color:var(--warn)}.info{color:var(--mut)}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:14px 0}
dl{display:grid;grid-template-columns:max-content 1fr;gap:4px 16px;margin:0}dt{color:var(--mut)}footer{color:var(--mut);font-size:13px;padding:30px 20px}
"""


def page(title, body, depth=0):
    up = '../' * depth
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{E(title)}</title><meta name="robots" content="index,follow"><style>{CSS}</style></head><body>'
            f'<header><h1><a href="{up}index.html" style="color:inherit">Claude Code plugin leaderboard</a></h1>'
            f'<p class="sub">Official and community marketplaces · public data only · <a href="{up}about.html">how it works</a> · '
            f'<a href="{up}suggestions.json">suggestions.json</a> · <a href="{up}data/latest.json">data</a></p></header>'
            f'<main>{body}</main><footer>Unofficial. Not affiliated with Anthropic. Numbers come from public APIs; '
            f'see <a href="{up}about.html">sources and limits</a>. Nothing here is a recommendation to install.</footer></body></html>')


def fmt(n):
    return '—' if n is None else f'{n:,}'


INDEX_JS = r"""
const D=JSON.parse(document.getElementById('rows').textContent);let W='7d',K=null,desc=true;
const cols=[['#','',0],['Name','name',0],['What it does','description',0],['Installs (all-time)','installs',1],
['Installs gained','inst',1],['Stars','stars',1],['Stars gained','sg',1],['npm downloads','npm',1],['Last commit','pushed_at',0],['Licence','license',0]];
function v(r,k){if(k==='inst')return W==='30d'?r.installs_30d:r.installs_week;if(k==='sg')return r['stars_'+W];if(k==='npm')return r['npm_'+W];return r[k]}
function f(n){return n==null?'—':n.toLocaleString('en')}
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function dk(){return document.getElementById('src').value==='community'?'stars':'inst'}
function draw(){const q=document.getElementById('q').value.toLowerCase(),kind=document.getElementById('kind').value,mk=document.getElementById('mk').value,src=document.getElementById('src').value;
let rs=D.filter(r=>(src==='all'||(src==='community')===(r.source_kind==='community'))&&(!kind||r.kind===kind)&&(!mk||r.marketplace===mk)&&(!q||(r.name+' '+r.description+' '+r.category+' '+r.author+' '+(r.plugins||[]).join(' ')).toLowerCase().includes(q)));
const k=K||dk();rs.sort((a,b)=>{let x=v(a,k),y=v(b,k);if(x==null&&y==null){x=a.stars_7d??a.stars;y=b.stars_7d??b.stars}if(x==null&&y==null)return 0;if(x==null)return 1;if(y==null)return -1;
if(typeof x==='string')return desc?y.localeCompare(x):x.localeCompare(y);return desc?y-x:x-y});
document.getElementById('h').innerHTML=cols.map(([t,k,n])=>`<th class="${n?'n':''}" data-k="${k}">${t}${(K||dk())===k?(desc?' ↓':' ↑'):''}</th>`).join('');
document.getElementById('b').innerHTML=rs.map((r,i)=>`<tr><td class="n d">${i+1}</td><td><a href="p/${r.slug}.html"><b>${esc(r.display)}</b></a><div class="d">${esc(r.source_kind==='community'?r.repo:r.marketplace)}${r.author?' · '+esc(r.author):''}${r.plugin_count?' · '+r.plugin_count+' plugin'+(r.plugin_count>1?'s':''):''}</div>${r.flags.filter(x=>x[0]!=='info').map(x=>`<span class="flag ${x[0]}">${esc(x[1])}</span>`).join('')}</td>
<td class="d">${esc(r.description)}</td><td class="n">${f(r.installs)}</td><td class="n">${W==='today'&&r.installs_week!=null?'<span class=d title="weekly source">wk </span>':''}${f(v(r,'inst'))}</td>
<td class="n">${r.shared_repo?'<span class=d title="shared repository">shared</span>':f(r.stars)}</td><td class="n">${f(v(r,'sg'))}</td><td class="n">${f(v(r,'npm'))}</td><td class="d">${esc(r.pushed_at||'—')}</td><td class="d">${esc(r.license||'—')}</td></tr>`).join('');
document.getElementById('cnt').textContent=rs.length+' of '+D.length+' entries';
document.querySelectorAll('th[data-k]').forEach(th=>th.onclick=()=>{const k=th.dataset.k;if(!k)return;desc=(K===k)?!desc:true;K=k;draw()})}
document.querySelectorAll('nav.tabs button').forEach(b=>b.onclick=()=>{W=b.dataset.w;document.querySelectorAll('nav.tabs button').forEach(x=>x.setAttribute('aria-pressed',x===b));
document.getElementById('wn').textContent=b.dataset.note;draw()});['q','kind','mk'].forEach(i=>document.getElementById(i).oninput=draw);
document.getElementById('src').oninput=()=>{K=null;desc=true;const c=document.getElementById('src').value==='community';document.getElementById('kind').disabled=c;if(c)document.getElementById('kind').value='';draw()};draw();
"""


def index_html(rows, meta, latest):
    keep = ('slug', 'id', 'name', 'display', 'marketplace', 'kind', 'description', 'category', 'author', 'installs',
            'installs_week', 'installs_30d', 'stars', 'shared_repo', 'stars_today', 'stars_7d', 'stars_30d',
            'npm_today', 'npm_7d', 'npm_30d', 'pushed_at', 'license', 'flags', 'source_kind', 'repo', 'plugin_count', 'plugins')
    data = json.dumps([{k: r.get(k) for k in keep} for r in rows], ensure_ascii=False).replace('</', '<\\/')
    mks = sorted({r['marketplace'] for r in rows if r['source_kind'] != 'community'})
    comm = latest.get('community') or {}
    wk = f"{meta['installs_prev']} → {meta['installs_last']}" if meta['installs_prev'] else 'not enough points yet'
    notes = {
        'today': f'Today: stars and npm downloads for the last day. Anthropic publishes installs weekly, so "installs gained" shows the latest weekly change ({wk}).',
        '7d': f'7 days: installs gained over the latest weekly interval ({wk}); stars and npm downloads over 7 days.',
        '30d': '30 days: installs, stars and npm downloads over the last 30 days.',
    }
    tabs = ''.join(f'<button data-w="{w}" data-note="{E(notes[w])}" aria-pressed="{str(w == "7d").lower()}">{t}</button>'
                   for w, t in (('today', 'Today'), ('7d', '7 days'), ('30d', '30 days')))
    body = (f'<nav class="tabs">{tabs}</nav><p class="note" id="wn">{E(notes["7d"])}</p>'
            f'<div class="bar"><select id="src"><option value="official">Official marketplaces</option>'
            f'<option value="community">Community marketplaces (GitHub)</option><option value="all">All</option></select>'
            f'<input id="q" placeholder="Search name, purpose, author…" size="32">'
            f'<select id="kind"><option value="">Plugins and skills</option><option value="plugin">Plugins</option><option value="skills">Skills</option></select>'
            f'<select id="mk"><option value="">All marketplaces</option>{"".join(f"<option>{E(m)}</option>" for m in mks)}</select>'
            f'<span class="note" id="cnt"></span></div>'
            f'<table><thead><tr id="h"></tr></thead><tbody id="b"></tbody></table>'
            f'<p class="note">Updated {E(latest["generated_at"])} UTC. "shared" = the entry lives in a repository with other entries, '
            f'so its stars are not its own. Click a column to sort. Community marketplaces: the {len(comm.get("marketplaces") or [])} most-starred public GitHub '
            f'repositories with a <code>.claude-plugin/marketplace.json</code> (last searched {E(comm.get("checked_at") or "—")}); '
            f'they have no published install counts and are <b>not reviewed by Anthropic</b>.</p>'
            f'<script type="application/json" id="rows">{data}</script><script>{INDEX_JS}</script>')
    return page('Claude Code plugin leaderboard', body)


def entry_html(r):
    rel = r.get('release') or {}
    repo_link = f'<a href="https://github.com/{E(r["repo"])}">{E(r["repo"])}</a>' if r['repo'] else '—'
    if r['repo'] and r.get('path'):
        repo_link += f' · <span class="d">{E(r["path"])}</span>'
    dl = [('Marketplace', E(r['marketplace'])), ('Kind', E(r['kind'])), ('Category', E(r['category'] or '—')),
          ('Author', E(r['author'] or '—')), ('Repository', repo_link),
          ('Homepage', f'<a href="{E(r["homepage"])}">{E(r["homepage"])}</a>' if r['homepage'].startswith('https://') else '—'),
          ('Installs (all-time)', fmt(r['installs'])), ('Installs gained, latest week', fmt(r['installs_week'])),
          ('Installs gained, 30 days', fmt(r['installs_30d'])),
          ('Stars', 'shared repository' if r['shared_repo'] else fmt(r['stars'])),
          ('Stars gained 1 / 7 / 30 d', ' / '.join(fmt(r.get(f'stars_{w}')) for w in WINDOWS)),
          ('npm downloads 1 / 7 / 30 d', ' / '.join(fmt(r.get(f'npm_{w}')) for w in WINDOWS)),
          ('Latest release', f"{E(rel.get('tag') or '—')} {E(rel.get('date') or '')}" + (f" · {fmt(rel.get('asset_downloads'))} asset downloads" if rel.get('asset_downloads') else '')),
          ('Last commit', E(r.get('pushed_at') or '—')), ('Open issues + PRs', fmt(r.get('open_issues_and_prs'))),
          ('Licence', E(r.get('license') or '—')),
          ('Pinned to', E(r.get('pinned_sha') or r.get('pinned_ref') or r.get('version') or 'marketplace commit')),
          ('Refreshed', E(r.get('refreshed') or '—') + (' (kept from an earlier day)' if r.get('stale') else ''))]
    if r.get('skills'):
        dl.insert(3, ('Skills', E(', '.join(r['skills']))))
    if r['source_kind'] == 'community':
        dl[0] = ('Marketplace', 'community, on GitHub (not reviewed by Anthropic)')
        dl.insert(3, (f"Plugins ({r.get('plugin_count') or 0})", E(', '.join(r.get('plugins') or [])
                      + (' …' if (r.get('plugin_count') or 0) > len(r.get('plugins') or []) else ''))))
        dl = [x for x in dl if not x[0].startswith('Installs') and x[0] != 'Pinned to']
        dl.append(('Installs', 'not published for community marketplaces'))
    links = ''.join(f'<li><a href="{E(i["url"])}">{E(i["title"])}</a> <span class="d">{i["comments"]} comments, {i["state"]}</span></li>'
                    for i in r.get('issues_top') or [])
    links += ''.join(f'<li><a href="{E(h["url"])}">{E(h["title"])}</a> <span class="d">Hacker News, {h["points"]} points, {h["date"]}</span></li>'
                     for h in r.get('hn') or [])
    flags = ''.join(f'<li class="{lvl}">{E(m)}</li>' for lvl, m in r['flags']) or '<li class="ok">no flags from the automatic checks</li>'
    adv = ''.join(f'<li><a href="{E(a["url"] or "")}">{E(a["id"] or "")}</a> {E(a.get("severity") or "")} {E(a.get("published") or "")}</li>'
                  for a in r.get('advisories') or [])
    body = (f'<div class="card"><h2 style="margin:0 0 6px">{E(r["display"])}</h2><p style="margin:0">{E(r["description"])}</p></div>'
            f'<div class="card"><h3>Indicators</h3><dl>{"".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in dl)}</dl></div>'
            f'<div class="card"><h3>What users say</h3><p>{E(r["say"])}</p><ul>{links}</ul>'
            f'<p class="note">Summaries are counts and links only; read the threads for what people actually wrote.</p></div>'
            f'<div class="card"><h3>Supply-chain notes</h3><ul>{flags}</ul>{"<p>Advisories:</p><ul>" + adv + "</ul>" if adv else ""}'
            f'<p class="note">Before installing anything: read its plugin.json and .mcp.json, install from a pinned commit or exact version, '
            f'check for recent owner or maintainer changes and malicious-release reports, and let a person approve it.</p></div>')
    return page(f"{r['display']} · Claude Code plugin leaderboard", body, depth=1)


ABOUT = """
<div class="card"><h2>What this is</h2><p>A daily, automatic table of the plugins and skills listed in Anthropic's official Claude Code
marketplaces, with public indicators of use and health. It is unofficial and not affiliated with Anthropic.</p></div>
<div class="card"><h2>Sources</h2><ul>
<li><b>Installs</b>: Anthropic's published all-time unique installs, the file <code>stats/plugin-installs.json</code> on the
<code>stats</code> branch of <a href="https://github.com/anthropics/claude-plugins-official">anthropics/claude-plugins-official</a>.
It covers that marketplace only and is updated about weekly, so installs gained are weekly figures.</li>
<li><b>Entries</b>: the <code>.claude-plugin/marketplace.json</code> files of anthropics/claude-plugins-official,
anthropics/knowledge-work-plugins and anthropics/skills.</li>
<li><b>Community marketplaces</b>: once a week, GitHub repository search (topics such as claude-code-plugin, claude-plugins,
claude-code-marketplace and claude-skills, plus names) for public, non-fork repositories with at least 20 stars; each candidate is kept
only if it really contains a <code>.claude-plugin/marketplace.json</code> with plugins. The 100 most-starred are listed, one row per
marketplace. Repositories without topics or a matching name can be missed. They are not reviewed by Anthropic, have no published
install counts, and never appear in the suggestions.</li>
<li><b>Stars, releases, commits, issues, licence, advisories</b>: the GitHub REST API, read with the workflow's built-in token,
within GitHub's rate limits. Star growth is the difference between daily snapshots, so the 7- and 30-day columns fill in as snapshots build up (GitHub no longer lists stargazers with dates).</li>
<li><b>Downloads</b>: the <a href="https://github.com/npm/registry/blob/main/docs/download-counts.md">npm downloads API</a>, for
packages that a plugin starts with npx; GitHub release asset download counts.</li>
<li><b>What users say</b>: the repository's most-discussed GitHub issues and Hacker News threads (Algolia search API), as links
and counts only.</li></ul>
<p>Not used: scraping any website, the claude.com plugin directory (its terms do not allow automated access), or sources that need
a private key. The <a href="https://agentskills.io">Agent Skills</a> standard is the reference for what a skill is.</p></div>
<div class="card"><h2>Limits</h2><ul><li>"Most used" has no single public number. Each column shows one measure; no blended score.</li>
<li>Entries that live in a shared repository (most plugins inside the official marketplace repo) have no stars of their own.</li>
<li>If the GitHub limit is reached, some rows keep the previous day's values and say so.</li></ul></div>
<div class="card"><h2>Suggestions and safety</h2><p><a href="suggestions.json">suggestions.json</a> lists entries that match a
generic profile of needs. It is advisory only: nothing is installed automatically. Supply-chain incidents in 2025–2026 (for example
the malicious LiteLLM releases on PyPI in March and October 2026, malicious agent skills in public skill hubs, and npm worms) are why
every entry carries automatic flags and a checklist. Always install from a pinned version after a person has reviewed it.</p></div>
<div class="card"><h2>Data</h2><p>Daily snapshots are committed to the repository under <code>data/snapshots/</code>. Code and data:
see the repository this site is built from.</p></div>
"""


# ---------------------------------------------------------------- leak check

PRIVATE = [re.compile(p) for p in (r'[A-Za-z]:\\\\?Users', r'\\Users\\', r'local_[0-9a-f]{8}-', r'[\w.+-]+@[\w-]+\.(?:com|net|org|io|hk|cn)\b')]


def leak_check(paths):
    deny = []
    dl = os.environ.get('LEADERBOARD_DENYLIST')
    if dl and os.path.exists(dl):
        deny = [w.strip().lower() for w in open(dl, encoding='utf-8') if w.strip() and not w.startswith('#')]
    bad = []
    for p in paths:
        t = open(p, encoding='utf-8').read()
        for rx in PRIVATE:
            m = rx.search(t)
            if m:
                bad.append(f'{os.path.relpath(p, SITE)}: pattern {rx.pattern}')
        low = t.lower()
        bad += [f'{os.path.relpath(p, SITE)}: a deny-list word (line {i + 1} of the list)' for i, w in enumerate(deny)
                if re.search(r'(?<![a-z0-9])' + re.escape(w) + r'(?![a-z0-9])', low)]
    return bad


def main():
    latest = load(os.path.join(DATA, 'latest.json'))
    snaps = [load(p) for p in sorted(glob.glob(os.path.join(DATA, 'snapshots', '*.json')))[-62:]]
    hist_p = os.path.join(DATA, 'installs_history.json')
    hist = load(hist_p) if os.path.exists(hist_p) else {'points': {}}
    rows, meta = build_rows(latest, snaps, hist)
    now = d(latest['date'])
    if os.path.exists(SITE):
        shutil.rmtree(SITE)
    os.makedirs(os.path.join(SITE, 'p'))
    os.makedirs(os.path.join(SITE, 'data'))
    written = []

    def w(rel, text):
        p = os.path.join(SITE, rel)
        with open(p, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(text)
        written.append(p)

    w('index.html', index_html(rows, meta, latest))
    w('about.html', page('How it works · Claude Code plugin leaderboard', ABOUT))
    for r in rows:
        w(f"p/{r['slug']}.html", entry_html(r))
    w('suggestions.json', json.dumps(suggestions(rows, now), ensure_ascii=False, indent=1))
    pub = {k: latest[k] for k in ('date', 'generated_at', 'sources')}
    pub['entries'] = [{k: v for k, v in r.items() if k not in ('npm_packages',)} for r in rows]
    w('data/latest.json', json.dumps(pub, ensure_ascii=False, separators=(',', ':')))
    w('.nojekyll', '')
    bad = leak_check([p for p in written if p.endswith(('.html', '.json'))])
    if bad:
        print('LEAK CHECK FAILED; site not usable:\n  ' + '\n  '.join(bad[:30]), file=sys.stderr)
        sys.exit(2)
    print(f'site built: {len(rows)} entries, {len(written)} files, leak check clean')


if __name__ == '__main__':
    main()
