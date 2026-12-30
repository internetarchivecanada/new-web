"""Writes the explorer's data: <EXPLORER>/data/*.json and sitemap.xml.

The explorer loads index.json (what its menus, sorting and chart need), rows/<n>.json (full details, only for the
cards on screen) and search.json (titles and descriptions, only when someone searches). sites.json is the whole list
in one file, for other programs and readers without JavaScript. Sites are matched across these files by database row id.

Only sites that were looked at (shots.py) and not flagged as adult, phishing, gambling or scam go in sites.json.
Flagged sites go in data/flagged.json (same fields plus 'flags'), which the explorer loads only when a viewer turns
on the Flagged filter, and never in the sitemap.
Nothing about who posted a link goes in: for Hacker News the story itself is public and linked;
for GitHub the public repository; for Bluesky only that it was posted there.
"""
import json, os, time, urllib.parse
from collections import Counter
from .common import connect, log
from .classify import GROUP
from . import search

EXPLORER = os.environ.get('NEWWEB_EXPLORER', '/opt/services/new-web/public')
BASE = 'https://wayback-labs.sf.archive.org/new-web/'
SOURCES = {'hn': 'Hacker News', 'bluesky': 'Bluesky', 'github': 'GitHub', 'hf': 'Hugging Face',
           'aigh': 'GitHub, AI-written code', 'mastodon': 'Mastodon', 'devto': 'DEV Community',
           'gallery': "AI tools' galleries", 'labs': 'Wayback Machine Labs', 'ct': 'Certificate logs'}

Q = '''SELECT s.site, s.first_url, s.platform, s.first_seen, s.sources, s.mentions, s.last_verdict, s.checks_done,
          p.thumb, p.title, p.description, p.lang, p.tech, p.topics, p.starter, c.timestamp, p.flags,
          (SELECT ref FROM mentions m WHERE m.site = s.site AND m.source = 'hn' LIMIT 1),
          (SELECT json_extract(extra, '$.repo') FROM mentions m WHERE m.site = s.site AND m.source IN ('github', 'aigh') LIMIT 1),
          (SELECT max(json_extract(extra, '$.points')) FROM mentions m WHERE m.site = s.site AND m.source = 'hn'),
          (SELECT ref FROM mentions m WHERE m.site = s.site AND m.source = 'hf' LIMIT 1),
          (SELECT group_concat(DISTINCT json_extract(extra, '$.tool')) FROM mentions m
             WHERE m.site = s.site AND json_extract(extra, '$.tool') IS NOT NULL),
          (SELECT json_extract(extra, '$.article') FROM mentions m WHERE m.site = s.site AND m.source = 'devto' LIMIT 1),
          s.rowid
   FROM sites s JOIN profiles p ON p.site = s.site LEFT JOIN captures c ON c.site = s.site AND c.status = 'success'
   WHERE p.ok = 1 AND (p.flags = '[]') = ?
   ORDER BY s.first_seen DESC'''

FIELDS = ['site', 'url', 'platform', 'seen', 'sources', 'mentions', 'status', 'thumb', 'title', 'desc', 'lang',
          'tech', 'topics', 'starter', 'wayback', 'hn', 'repo', 'points', 'space', 'article']


def status_word(v):
    if not v:
        return 'unchecked'
    if v in ('up', 'moved'):
        return v
    if v.startswith('gone') or v == 'asleep':
        return 'gone'
    return 'trouble'          # error, blocked, unreachable: may come back


def rows(db, flagged=False):
    for r in db.execute(Q, (0 if flagged else 1,)):
        (site, url, plat, seen, sources, mentions, verdict, checks, thumb, title, desc, lang, tech, topics,
         starter, ts, flags, hn, repo, points, space, tools, article, rid) = r
        tech = json.loads(tech or '[]')
        tech = [t for t in (tools or '').split(',') if t and t not in tech] + tech   # the agent first
        row = [site, url, plat, seen, [s for s in (sources or '').split(',') if s], mentions, status_word(verdict),
               thumb, (title or '')[:160], (desc or '')[:240], (lang or '').split('-')[0].lower()[:5],
               tech, json.loads(topics or '[]'), starter, ts, hn, repo, points, space, article]
        yield rid, row + [json.loads(flags)] if flagged else row


FIRST_PAGE = 60          # the explorer's PER_PAGE
CHUNK = 200              # row ids per rows/<n>.json


def save(path, obj, only_if_changed=False):
    """Writes JSON in one step. An unchanged file can be left alone, so browsers keep their copy."""
    text = json.dumps(obj, separators=(',', ':'), ensure_ascii=False)
    if only_if_changed:
        try:
            with open(path) as f:
                if f.read() == text:
                    return
        except FileNotFoundError:
            pass
    with open(path + '.tmp', 'w') as f:
        f.write(text)
    os.replace(path + '.tmp', path)


def write_split(out, stats, ids, data):
    """rows/<n>.json and search.json first, index.json last: the index never names a site the others lack."""
    col = {name: [r[i] for r in data] for i, name in enumerate(FIELDS)}
    chunks = {}
    for rid, r in zip(ids, data):
        chunks.setdefault(rid // CHUNK, []).append((rid, r))
    rows_dir = os.path.join(out, 'rows')
    os.makedirs(rows_dir, exist_ok=True)
    for n, members in chunks.items():
        members.sort(key=lambda m: m[0])
        save(os.path.join(rows_dir, f'{n}.json'),
             {'fields': FIELDS, 'ids': [m[0] for m in members], 'sites': [m[1] for m in members]}, only_if_changed=True)
    save(os.path.join(out, 'search.json'), {'ids': ids, 'site': col['site'], 'title': col['title'], 'desc': col['desc']})
    index = {'stats': stats, 'tech_groups': sorted(GROUP.items()), 'chunk': CHUNK, 'ids': ids, 'seen': col['seen'],
             'starter': col['starter'], 'mentions': col['mentions'], 'points': [v or 0 for v in col['points']],
             'wayback': [1 if v else 0 for v in col['wayback']], 'values': {}}
    for name in ('platform', 'sources', 'tech', 'topics', 'lang', 'status'):
        table = {}           # each distinct value once; the column holds its number
        index[name] = [table.setdefault(json.dumps(v), len(table)) for v in col[name]]
        index['values'][name] = [json.loads(k) for k in table]
    save(os.path.join(out, 'index.json'), index)
    for name in os.listdir(rows_dir):
        if name.endswith('.json') and int(name[:-5]) not in chunks:
            os.remove(os.path.join(rows_dir, name))
CHART_DAYS = 45          # the bars in the explorer's "Found per day" chart


def write(db):
    found = list(rows(db))
    ids, data = [rid for rid, _ in found], [r for _, r in found]
    out = os.path.join(EXPLORER, 'data')
    os.makedirs(out, exist_ok=True)
    total = db.execute('SELECT count(*) FROM sites').fetchone()[0]
    looked = db.execute('SELECT count(*), sum(ok) FROM profiles').fetchone()
    flagged = db.execute("SELECT count(*) FROM profiles WHERE ok = 1 AND flags != '[]'").fetchone()[0]
    saved = db.execute("SELECT count(*) FROM captures WHERE status = 'success'").fetchone()[0]
    first = db.execute('SELECT min(first_seen) FROM sites').fetchone()[0]
    stats = {'updated': int(time.time()), 'found': total, 'looked_at': looked[0], 'pictured': looked[1] or 0,
             'shown': len(data), 'held_back': flagged, 'saved': saved, 'since': first,
             'sources': SOURCES, 'fields': FIELDS}
    payload = json.dumps({'stats': stats, 'fields': FIELDS, 'tech_groups': sorted(GROUP.items()), 'sites': data}, separators=(',', ':'), ensure_ascii=False)
    tmp = os.path.join(out, 'sites.json.tmp')
    with open(tmp, 'w') as f:
        f.write(payload)
    os.replace(tmp, os.path.join(out, 'sites.json'))
    # The explorer's first screen (newest first, starter pages left out, 60 cards) in a file of a few
    # kilobytes, so the cards and their pictures show at once while sites.json (megabytes) loads.
    seen, starter = FIELDS.index('seen'), FIELDS.index('starter')
    plain = [r for r in data if not r[starter]]
    first_page = sorted(plain, key=lambda r: -r[seen])[:FIRST_PAGE]
    # Daily counts too (UTC, as app.js counts them), so the chart is drawn without waiting for sites.json.
    days = sorted(Counter(time.strftime('%Y-%m-%d', time.gmtime(r[seen])) for r in plain).items())[-CHART_DAYS:]
    with open(os.path.join(out, 'first.json.tmp'), 'w') as f:
        json.dump({'stats': stats, 'fields': FIELDS, 'tech_groups': sorted(GROUP.items()), 'total': len(plain), 'days': days, 'sites': first_page},
                  f, separators=(',', ':'), ensure_ascii=False)
    os.replace(os.path.join(out, 'first.json.tmp'), os.path.join(out, 'first.json'))
    write_split(out, stats, ids, data)
    try:          # the page can search without it, so a failure must not stop the export
        search.build(ids, data, FIELDS, SOURCES)
    except Exception as e:
        log('export', 'search index not built', type(e).__name__, e)
    held = [r for _, r in rows(db, flagged=True)]
    with open(os.path.join(out, 'flagged.json.tmp'), 'w') as f:
        json.dump({'fields': FIELDS + ['flags'], 'sites': held}, f, separators=(',', ':'), ensure_ascii=False)
    os.replace(os.path.join(out, 'flagged.json.tmp'), os.path.join(out, 'flagged.json'))
    with open(os.path.join(out, 'stats.json.tmp'), 'w') as f:
        json.dump(stats, f)
    os.replace(os.path.join(out, 'stats.json.tmp'), os.path.join(out, 'stats.json'))
    write_sitemap(data)
    return len(data)


def write_sitemap(data):
    """The page, plus one address per filter value, so a crawler can reach every view."""
    urls = [BASE, BASE + 'about.html']
    for key, idx in (('platform', 2), ('topic', 12), ('tech', 11), ('source', 4)):
        c = Counter()
        for d in data:
            vals = d[idx] if isinstance(d[idx], list) else [d[idx]]
            c.update(v for v in vals if v)
        urls += [BASE + '?' + urllib.parse.urlencode({key: v}) for v, _ in c.most_common(60)]
    days = sorted({time.strftime('%Y-%m-%d', time.gmtime(d[3])) for d in data}, reverse=True)
    urls += [BASE + '?' + urllib.parse.urlencode({'day': d}) for d in days[:120]]
    body = ''.join(f'<url><loc>{u.replace("&", "&amp;")}</loc></url>\n' for u in urls)
    tmp = os.path.join(EXPLORER, 'sitemap.xml.tmp')
    with open(tmp, 'w') as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                + body + '</urlset>\n')
    os.replace(tmp, os.path.join(EXPLORER, 'sitemap.xml'))


if __name__ == '__main__':
    log('export', write(connect()), 'sites')
