"""The explorer's search: an index of every listed site, and the job that answers from it.

A POST whose body is the words searched for answers {"ids": [...]}: the database row ids of the sites holding every word, anywhere in the title,
address, description, host, source or tools, as public/app.js matches them. Ids are ascending, each written as its
difference from the one before. The page does the filtering and counting itself, and falls back to search.json
when this job does not answer (an outage, or an archived copy of the page).

The words travel in the body, not the address, so the web server's access log does not record them.

export.py rebuilds the index after each export. Caddy passes /new-web/api/search here (the "caddy" file).
"""
import functools, os, sqlite3, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .common import DB, log

PORT = int(os.environ.get('NEWWEB_SEARCH_PORT', 8382))       # new-web's row in the studio's _ports.tsv
MAX_QUERY, MAX_WORDS = 200, 10
BUSY = threading.BoundedSemaphore(8)                          # searches running at once
WAIT = 20                                                     # seconds a search waits for its turn

# The host names the page shows, so a search can use them. Keep in step with PLATFORM in public/app.js.
PLATFORM = {'github-pages': 'GitHub Pages', 'cloudflare-pages': 'Cloudflare Pages', 'cloudflare-workers': 'Cloudflare Workers',
    'vercel': 'Vercel', 'netlify': 'Netlify', 'huggingface': 'Hugging Face', 'custom': 'Own domain', 'fly': 'Fly.io',
    'render': 'Render', 'heroku': 'Heroku', 'railway': 'Railway', 'replit': 'Replit', 'lovable': 'Lovable',
    'firebase': 'Firebase', 'surge': 'Surge', 'neocities': 'Neocities', 'carrd': 'Carrd', 'readthedocs': 'Read the Docs',
    'gitlab-pages': 'GitLab Pages', 'streamlit': 'Streamlit', 'glitch': 'Glitch', 'deno': 'Deno Deploy',
    'val-town': 'Val Town', 'framer': 'Framer', 'webflow': 'Webflow', 'notion': 'Notion', 'codeberg-pages': 'Codeberg Pages',
    'bolt': 'Bolt', 'v0': 'v0', 'base44': 'Base44', 'manus': 'Manus', 'claude': 'Claude',
    'wayback-labs': 'Wayback Machine Labs'}


def index_path():
    return os.environ.get('NEWWEB_SEARCH_DB') or os.path.join(os.path.dirname(DB), 'search.sqlite')


def build(ids, data, fields, sources, path=None):
    """Writes a new index beside the old one and swaps it in, so searches never see half of one."""
    path = path or index_path()
    tmp = path + '.tmp'
    if os.path.exists(tmp):
        os.remove(tmp)
    at = {name: i for i, name in enumerate(fields)}
    db = sqlite3.connect(tmp)
    # Trigrams find any run of three or more characters inside a word; text and queries are lower-cased here.
    db.execute("CREATE VIRTUAL TABLE s USING fts5(text, tokenize='trigram case_sensitive 1')")
    db.executemany('INSERT INTO s(rowid, text) VALUES(?, ?)', (
        (rid, ' '.join([r[at['title']] or '', r[at['site']] or '', r[at['desc']] or '',
                        PLATFORM.get(r[at['platform']], r[at['platform']] or ''),
                        *[sources.get(s, s) for s in r[at['sources']]], *r[at['tech']]]).lower())
        for rid, r in zip(ids, data)))
    db.commit()
    db.close()
    os.replace(tmp, path)


def words_of(q):
    return tuple(q.lower().replace('\0', ' ').split()[:MAX_WORDS])


def search(q, path=None):
    """The answer to send: {"ids":[...]} as bytes, ids ascending, each as its difference from the one before."""
    words = words_of(q)
    if not words:
        return b'{"ids":[]}'
    path = path or index_path()
    return answer_for(words, path, os.stat(path).st_mtime_ns)


# Common searches are asked over and over: answers are kept until the index is rebuilt.
@functools.lru_cache(maxsize=256)
def answer_for(words, path, built):
    where, args = [], []
    long = [w for w in words if len(w) >= 3]
    if long:          # each word quoted, so nothing in it is read as search syntax
        where.append('s MATCH ?')
        args.append(' AND '.join('"%s"' % w.replace('"', '""') for w in long))
    for w in words:
        if len(w) < 3:          # too short for the trigram index: looked for in the text itself
            where.append('instr(text, ?) > 0')
            args.append(w)
    # SQLite writes the list itself, so one broad search does not hold up the others in Python.
    sql = ('SELECT group_concat(step) FROM (SELECT rowid - lag(rowid, 1, 0) OVER (ORDER BY rowid) AS step '
           'FROM s WHERE ' + ' AND '.join(where) + ')')
    db = sqlite3.connect('file:' + urllib.parse.quote(path) + '?mode=ro', uri=True)
    try:
        return ('{"ids":[%s]}' % (db.execute(sql, args).fetchone()[0] or '')).encode()
    finally:
        db.close()


class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def answer(self, status, data):
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:          # the visitor left before the answer arrived
            self.close_connection = True

    def do_POST(self):
        try:
            size = int(self.headers.get('Content-Length', ''))
        except ValueError:
            size = -1
        if not 0 <= size <= MAX_QUERY * 4:          # up to four bytes a character
            self.close_connection = True
            return self.answer(400, b'{"error":"query too long"}')
        q = self.rfile.read(size).decode('utf-8', 'replace')
        if len(q) > MAX_QUERY:
            return self.answer(400, b'{"error":"query too long"}')
        if not BUSY.acquire(timeout=WAIT):
            return self.answer(503, b'{"error":"busy"}')
        try:
            data = search(q)
        except (sqlite3.Error, OSError) as e:
            log('search', 'error', type(e).__name__, e)
            return self.answer(503, b'{"error":"search unavailable"}')
        finally:
            BUSY.release()
        self.answer(200, data)

    def log_message(self, *args):          # no record of requests or searches
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 128          # connections waiting to be picked up


if __name__ == '__main__':
    log('search', 'listening on port', PORT)
    Server(('127.0.0.1', PORT), Handler).serve_forever()
