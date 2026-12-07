"""
Amazon SOR (Vendor Central "Sales - ASIN - Manufacturing - Retail" report) uploads.

GET  /api/amazon                 -> {sales: [[date, gtin, units, revenue, shippedUnits, returns, spanDays]], items: {gtin: [asin, title]}, uploads: [...]}
POST /api/amazon?op=upload       -> {file, from, to, updated, rows: [[gtin, asin, title, orderedRevenue, orderedUnits, shippedUnits, returns]]}

Amazon gives one total per ASIN for the whole viewing range. A one-day file is stored as that day. A longer range is
spread evenly over its days and marked as spread (span > 1). Every upload REPLACES the days it covers, so overlapping
files never double count: upload 1-5 Dec, then 3-10 Dec, and 1-2 Dec keep 2/5 of the first file while 3-10 Dec come
from the second file only.
"""
import hashlib, hmac, json, os, re, ssl, urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

DB_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or ""
ON_VERCEL = bool(os.environ.get("VERCEL"))
IST = timezone(timedelta(hours=5, minutes=30))
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SCHEMA = [
    "CREATE TABLE IF NOT EXISTS mps_az_sales (sale_date TEXT NOT NULL, gtin TEXT NOT NULL, units REAL, revenue REAL, shipped REAL, returns REAL, span INTEGER, upload_id TEXT, PRIMARY KEY (sale_date, gtin))",
    "CREATE TABLE IF NOT EXISTS mps_az_items (gtin TEXT PRIMARY KEY, asin TEXT, title TEXT)",
    "CREATE TABLE IF NOT EXISTS mps_az_uploads (id TEXT PRIMARY KEY, uploaded_at TEXT, file_name TEXT, date_from TEXT, date_to TEXT, updated_on TEXT, rows_n INTEGER, units REAL, revenue REAL)",
]


def authed(headers):
    pw = os.environ.get("SITE_PASSWORD", "")
    m = re.search(r"(?:^|;\s*)mps_auth=([a-f0-9]{64})", headers.get("Cookie") or "")
    return bool(pw and m and hmac.compare_digest(m.group(1), hmac.new(pw.encode(), b"mpsales-v1", hashlib.sha256).hexdigest()))


def connect():
    if DB_URL:
        import pg8000.dbapi
        u = urllib.parse.urlparse(DB_URL)
        c = pg8000.dbapi.connect(
            user=urllib.parse.unquote(u.username or ""), password=urllib.parse.unquote(u.password or ""),
            host=u.hostname, port=u.port or 5432, database=(u.path or "/postgres").lstrip("/") or "postgres",
            ssl_context=ssl.create_default_context(), timeout=20)
        return c, "%s"
    import sqlite3
    return sqlite3.connect(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "local-customers.db")), "?"


def with_db(fn):
    c, ph = connect()
    try:
        cur = c.cursor()
        for q in SCHEMA:
            cur.execute(q)
        out = fn(cur, ph)
        c.commit()
        return out
    finally:
        c.close()


def many(cur, ph, head, rows, tail=""):
    if not rows:
        return
    w = len(rows[0])
    for i in range(0, len(rows), 400):
        chunk = rows[i:i + 400]
        cur.execute(f"{head} VALUES {','.join('(' + ','.join([ph] * w) + ')' for _ in chunk)} {tail}", [x for r in chunk for x in r])


def now_ist():
    return datetime.now(IST)


def num(x):
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def upload(data):
    f, t = str(data.get("from") or ""), str(data.get("to") or "")
    if not (DATE.match(f) and DATE.match(t) and f <= t):
        raise ValueError("The report's Viewing Range is missing")
    span = (datetime.fromisoformat(t) - datetime.fromisoformat(f)).days + 1
    if span > 93:
        raise ValueError("That report covers more than 3 months; upload a month or less at a time")
    agg, items = {}, {}
    for r in data.get("rows") or []:
        g = re.sub(r"\.0+$", "", str(r[0] or "").strip()).lstrip("0")
        if not re.fullmatch(r"\d{7,14}", g):
            continue
        a = agg.setdefault(g, [0.0, 0.0, 0.0, 0.0])
        a[0] += num(r[4]); a[1] += num(r[3]); a[2] += num(r[5]); a[3] += num(r[6])
        items[g] = (str(r[1] or "")[:20], str(r[2] or "")[:300])
    uid = now_ist().strftime("%Y%m%d%H%M%S") + "-" + hashlib.sha1(json.dumps([f, t, len(agg)]).encode()).hexdigest()[:6]
    days = [(datetime.fromisoformat(f) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(span)]
    rows = [(d, g, u / span, v / span, s / span, rt / span, span, uid)
            for g, (u, v, s, rt) in agg.items() if u or v or s or rt for d in days]

    def op(cur, ph):
        cur.execute(f"SELECT DISTINCT sale_date FROM mps_az_sales WHERE sale_date>={ph} AND sale_date<={ph}", (f, t))
        replaced = sorted(r[0] for r in cur.fetchall())
        cur.execute(f"DELETE FROM mps_az_sales WHERE sale_date>={ph} AND sale_date<={ph}", (f, t))
        many(cur, ph, "INSERT INTO mps_az_sales (sale_date, gtin, units, revenue, shipped, returns, span, upload_id)", rows)
        many(cur, ph, "INSERT INTO mps_az_items (gtin, asin, title)", [(g, a, ti) for g, (a, ti) in items.items()],
             "ON CONFLICT (gtin) DO UPDATE SET asin=excluded.asin, title=excluded.title")
        units, rev = sum(a[0] for a in agg.values()), sum(a[1] for a in agg.values())
        cur.execute(f"INSERT INTO mps_az_uploads (id, uploaded_at, file_name, date_from, date_to, updated_on, rows_n, units, revenue) VALUES ({','.join([ph] * 9)})",
                    (uid, now_ist().strftime("%Y-%m-%d %H:%M"), str(data.get("file") or "")[:160], f, t, str(data.get("updated") or "")[:10], len(agg), units, rev))
        return {"from": f, "to": t, "days": span, "asins": len(agg), "units": units, "revenue": rev, "replaced": replaced}
    return with_db(op)


def everything():
    def op(cur, ph):
        cur.execute("SELECT sale_date, gtin, units, revenue, shipped, returns, span FROM mps_az_sales ORDER BY sale_date")
        sales = [[d, g, round(u or 0, 4), round(v or 0, 2), round(s or 0, 4), round(r or 0, 4), int(sp or 1)] for d, g, u, v, s, r, sp in cur.fetchall()]
        cur.execute("SELECT gtin, asin, title FROM mps_az_items")
        items = {g: [a, t] for g, a, t in cur.fetchall()}
        cur.execute("SELECT uploaded_at, file_name, date_from, date_to, updated_on, rows_n, units, revenue FROM mps_az_uploads ORDER BY uploaded_at DESC")
        return {"sales": sales, "items": items, "uploads": [list(r) for r in cur.fetchall()], "today": now_ist().strftime("%Y-%m-%d")}
    return with_db(op)


class handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _nodb(self):
        if ON_VERCEL and not DB_URL:
            self._json(503, {"error": "Shared storage isn't connected. Connect the Neon database in Vercel → Storage, then redeploy."})
            return True
        return False

    def do_GET(self):
        if not authed(self.headers):
            return self._json(401, {"error": "login"})
        if self._nodb():
            return
        try:
            self._json(200, everything())
        except Exception as e:
            self._json(500, {"error": f"Couldn't read the Amazon SOR data ({type(e).__name__})"})

    def do_POST(self):
        if not authed(self.headers):
            return self._json(401, {"error": "login"})
        if self._nodb():
            return
        op = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("op", [""])[0]
        if op != "upload":
            return self._json(400, {"error": "Bad request"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 8_000_000:
                return self._json(413, {"error": "That file is too big. Upload a month or less at a time."})
            self._json(200, upload(json.loads(self.rfile.read(n) or b"{}")))
        except (ValueError, TypeError, KeyError, IndexError) as e:
            self._json(400, {"error": str(e) or "That file couldn't be read"})
        except Exception as e:
            self._json(500, {"error": f"{type(e).__name__}: {e}"[:300]})
