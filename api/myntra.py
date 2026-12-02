"""
Myntra SOR: daily selling-price capture + uploaded sales reports.

GET  /api/myntra                       signed in  -> everything the SOR tab needs (sales, styles, price changes, runs, uploads)
GET  /api/myntra  (Bearer CRON_SECRET)  Vercel cron, 9 pm IST -> runs the price check
POST /api/myntra?op=run                 signed in  -> "Check prices now" (same as the cron)
POST /api/myntra?op=upload              signed in  -> {file, from, to, rows:[[date, style, sku, qty, mrpTotal, articleType, category]]}
                                                      replaces every date from..to, so overlapping files never double count

Prices are stored only when they change (style, valid_from, price, mrp, oos). The price on any day is the latest
row on or before that day. Each run is logged, so you can see which days were actually checked.
"""
import hashlib, hmac, json, threading, zlib, os, re, ssl, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

DB_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or ""
ON_VERCEL = bool(os.environ.get("VERCEL"))
IST = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-IN,en;q=0.9"}
# Styles to check = styles in the uploaded sales reports and catalogue, plus whatever Myntra's Ten x You brand page lists.
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def authed(headers):
    pw = os.environ.get("SITE_PASSWORD", "")
    m = re.search(r"(?:^|;\s*)mps_auth=([a-f0-9]{64})", headers.get("Cookie") or "")
    return bool(pw and m and hmac.compare_digest(m.group(1), hmac.new(pw.encode(), b"mpsales-v1", hashlib.sha256).hexdigest()))


def is_cron(headers):
    sec = os.environ.get("CRON_SECRET", "")
    return bool(sec) and hmac.compare_digest(headers.get("Authorization") or "", "Bearer " + sec)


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


SCHEMA = [
    "CREATE TABLE IF NOT EXISTS mps_my_styles (style_id TEXT PRIMARY KEY, name TEXT, article_type TEXT, category TEXT, first_seen TEXT, colour TEXT, sizes TEXT)",
    "CREATE TABLE IF NOT EXISTS mps_my_price (style_id TEXT NOT NULL, valid_from TEXT NOT NULL, price REAL, mrp REAL, oos INTEGER, PRIMARY KEY (style_id, valid_from))",
    "CREATE TABLE IF NOT EXISTS mps_my_runs (run_date TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, source TEXT, checked INTEGER, ok INTEGER, failed INTEGER, changed INTEGER, note TEXT)",
    "CREATE TABLE IF NOT EXISTS mps_my_sales (sale_date TEXT NOT NULL, style_id TEXT NOT NULL, sku_code TEXT NOT NULL, qty INTEGER, mrp_total REAL, upload_id TEXT, PRIMARY KEY (sale_date, style_id, sku_code))",
    "CREATE TABLE IF NOT EXISTS mps_my_catalogue (sku_code TEXT PRIMARY KEY, style_id TEXT, gtin TEXT, item_code TEXT, size TEXT, source TEXT, updated_at TEXT)",
    "CREATE TABLE IF NOT EXISTS mps_my_apify (run_id TEXT PRIMARY KEY, started_at TEXT, run_date TEXT, source TEXT, n INTEGER, status TEXT, note TEXT)",
    "CREATE TABLE IF NOT EXISTS mps_my_uploads (id TEXT PRIMARY KEY, uploaded_at TEXT, file_name TEXT, date_from TEXT, date_to TEXT, rows_n INTEGER, units INTEGER)",
]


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


def many(cur, ph, head, rows, tail="", width=None):
    """Multi-row INSERT in chunks (one round trip per 400 rows instead of one per row)."""
    if not rows:
        return
    w = width or len(rows[0])
    for i in range(0, len(rows), 400):
        chunk = rows[i:i + 400]
        vals = ",".join("(" + ",".join([ph] * w) + ")" for _ in chunk)
        cur.execute(f"{head} VALUES {vals} {tail}", [x for r in chunk for x in r])


def now_ist():
    return datetime.now(IST)


# ---------------------------------------------------------------- price check
# Myntra refuses data-centre servers like Vercel's, and Apify's free plan only lets its proxy be used from jobs
# running on Apify itself. So on Vercel the check runs as an Apify job (the free "Cheerio Scraper" Actor, through
# Apify's Indian residential proxy): Vercel starts it, and the prices are collected when it has finished
# (next dashboard load or the 10 pm cron). Needs APIFY_TOKEN (Apify Console -> Settings -> API & Integrations).
# Without APIFY_TOKEN (local testing) the pages are read directly.
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "").strip()
APIFY_ACTOR = "apify~cheerio-scraper"
ERRS, ERR_LOCK = {}, threading.Lock()

# Runs inside Apify for every product page; returns the same fields as parse_pdp below.
PAGE_FUNCTION = r"""async function pageFunction(context) {
  const { request, body } = context;
  const html = typeof body === 'string' ? body : body.toString();
  const sid = (request.url.match(/myntra\.com\/(\d+)/) || [])[1];
  const m = html.match(/window\.__myx\s*=\s*(\{[\s\S]*?\})<\/script>/);
  if (!m) return { sid, error: 'page without product data' };
  const p = (JSON.parse(m[1]).pdpData) || null;
  if (!p) return { sid, missing: true };
  const pr = p.price || {}, an = p.analytics || {};
  const sizes = {};
  for (const z of (p.sizes || [])) if (z.skuId) sizes[String(z.skuId)] = String(z.label || '');
  return { sid, price: pr.discounted || pr.mrp, mrp: pr.mrp, oos: (p.flags || {}).outOfStock ? 1 : 0, name: p.name,
           at: an.articleType, cat: an.masterCategory, colour: p.baseColour, sizes };
}"""


def note_err(kind):
    with ERR_LOCK:
        ERRS[kind] = ERRS.get(kind, 0) + 1


def apify(method, path, body=None, timeout=30):
    url = "https://api.apify.com/v2/" + path + ("&" if "?" in path else "?") + "token=" + urllib.parse.quote(APIFY_TOKEN)
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        msg = e.read()[:300].decode("utf-8", "replace")
        raise RuntimeError(f"Apify said HTTP {e.code}: {msg}")


def myx(url):
    """Read the page only until Myntra's embedded product data has arrived."""
    req = urllib.request.Request(url, headers={**UA, "Accept-Encoding": "gzip"})
    r = urllib.request.urlopen(req, timeout=25)
    try:
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS) if r.headers.get("Content-Encoding") == "gzip" else None
        buf = ""
        while True:
            chunk = r.read(32768)
            if not chunk:
                break
            buf += (dec.decompress(chunk) if dec else chunk).decode("utf-8", "replace")
            m = re.search(r"window\.__myx\s*=\s*(\{.*?\})</script>", buf, re.S)
            if m:
                return json.loads(m.group(1))
        return None
    finally:
        r.close()


def parse_pdp(p):
    pr, an = p.get("price") or {}, p.get("analytics") or {}
    if not (pr.get("discounted") or pr.get("mrp")):
        return None
    return {"price": pr.get("discounted") or pr.get("mrp"), "mrp": pr.get("mrp"), "oos": 1 if (p.get("flags") or {}).get("outOfStock") else 0,
            "name": p.get("name"), "at": an.get("articleType"), "cat": an.get("masterCategory"), "colour": p.get("baseColour"),
            "sizes": {str(z.get("skuId")): str(z.get("label") or "") for z in (p.get("sizes") or []) if z.get("skuId")}}


def fetch_style(sid):
    for attempt in range(2):
        try:
            d = myx(f"https://www.myntra.com/{sid}")
            p = (d or {}).get("pdpData")
            if p:
                v = parse_pdp(p)
                if v:
                    return sid, v
            if d is not None and not p:
                return sid, {"missing": True}
        except urllib.error.HTTPError as e:
            if attempt:
                note_err(f"HTTP {e.code}")
                return sid, None
            time.sleep(1.5)
        except Exception as e:
            if attempt:
                note_err(f"{type(e).__name__}: {getattr(e, 'reason', e)}"[:90])
                return sid, None
            time.sleep(1.5)
    note_err("page without product data")
    return sid, None


def styles_to_check():
    """Styles sold in the last 60 days of uploaded reports (those are the ones that need a price); else every known style."""
    since = (now_ist() - timedelta(days=60)).strftime("%Y-%m-%d")

    def q(cur, ph):
        cur.execute(f"SELECT DISTINCT style_id FROM mps_my_sales WHERE sale_date>={ph}", (since,))
        ids = [r[0] for r in cur.fetchall()]
        if not ids:
            cur.execute("SELECT style_id FROM mps_my_styles")
            ids = [r[0] for r in cur.fetchall()]
        return ids
    return sorted({i for i in with_db(q) if i and i.isdigit()})


def save_prices(res, ids, day, started, source, n_checked=None):
    """res: {styleId: {price, mrp, oos, name, ...} | {"missing": True} | None}. Stores only changes; logs the run."""
    got = {k: v for k, v in res.items() if v and not v.get("missing")}
    failed = [k for k in ids if not res.get(k)]
    n_checked = max(n_checked or 0, len(ids))
    n_failed = n_checked - len(got) - sum(1 for v in res.values() if v and v.get("missing"))

    def save(cur, ph):
        cur.execute("SELECT style_id, valid_from, price, mrp, oos FROM mps_my_price ORDER BY style_id, valid_from")
        hist = {}
        for s, vf, p, m, o in cur.fetchall():
            hist.setdefault(s, []).append((vf, p, m, o))
        cur.execute("SELECT style_id, name, colour, sizes FROM mps_my_styles")
        names = {s: (n, c, z) for s, n, c, z in cur.fetchall()}
        ins, new_styles = [], []
        for s, v in got.items():
            sizes = json.dumps(v.get("sizes") or {}, sort_keys=True)
            rows = [r for r in hist.get(s, []) if r[0] < day]  # ignore an earlier run today: this run replaces it
            prev = rows[-1] if rows else None
            new = (float(v["price"]), float(v.get("mrp") or v["price"]), int(v.get("oos") or 0))
            if not prev or (float(prev[1] or 0), float(prev[2] or 0), int(prev[3] or 0)) != new:
                ins.append((s, day, *new))
            if s not in names:
                new_styles.append((s, v.get("name"), v.get("at"), v.get("cat"), day, v.get("colour"), sizes))
            elif v.get("name") and names[s] != (v.get("name"), v.get("colour"), sizes):
                cur.execute(f"UPDATE mps_my_styles SET name={ph}, colour={ph}, sizes={ph}, category=COALESCE(category,{ph}) WHERE style_id={ph}",
                            (v.get("name"), v.get("colour"), sizes, v.get("cat"), s))
        done = list(got)
        for i in range(0, len(done), 400):
            part = done[i:i + 400]
            cur.execute(f"DELETE FROM mps_my_price WHERE valid_from={ph} AND style_id IN ({','.join([ph] * len(part))})", (day, *part))
        many(cur, ph, "INSERT INTO mps_my_price (style_id, valid_from, price, mrp, oos)", ins)
        many(cur, ph, "INSERT INTO mps_my_styles (style_id, name, article_type, category, first_seen, colour, sizes)", new_styles)
        note = f"{n_failed} styles could not be read" if n_failed > 0 else ""
        missing = sum(1 for v in res.values() if v and v.get("missing"))
        if missing:
            note = (note + "; " if note else "") + f"{missing} no longer on Myntra"
        cur.execute(f"DELETE FROM mps_my_runs WHERE run_date={ph}", (day,))
        cur.execute(f"INSERT INTO mps_my_runs (run_date, started_at, finished_at, source, checked, ok, failed, changed, note) VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                    (day, started, now_ist().strftime("%Y-%m-%d %H:%M"), source, n_checked, len(got), max(n_failed, 0), len(ins), note))
        return len(ins)
    if not got:
        why = ", ".join(f"{k} ×{v}" for k, v in sorted(ERRS.items(), key=lambda x: -x[1])) or "no styles to check"
        print(f"price check got no prices for {n_checked} styles: {why}")
        raise RuntimeError(f"Myntra returned no prices for {n_checked} styles ({why}).")
    return {"date": day, "checked": n_checked, "ok": len(got), "failed": max(n_failed, 0), "changed": with_db(save)}


def run_direct(source):
    """Local testing only: read Myntra straight from this machine."""
    started = now_ist()
    ERRS.clear()
    ids = styles_to_check()
    with ThreadPoolExecutor(24) as ex:
        res = dict(ex.map(fetch_style, ids))
    return save_prices(res, ids, started.strftime("%Y-%m-%d"), started.strftime("%Y-%m-%d %H:%M"), source)


def pending(cur):
    cur.execute("SELECT run_id, started_at, run_date, source, n FROM mps_my_apify WHERE status='running' ORDER BY started_at DESC")
    return cur.fetchall()


def start_check(source):
    """Start tonight's check. On Vercel: an Apify job (returns at once); locally: direct."""
    if not APIFY_TOKEN:
        if ON_VERCEL:
            raise RuntimeError("Myntra blocks Vercel's servers. Add APIFY_TOKEN in Vercel (Apify Console → Settings → API & Integrations), then redeploy.")
        return run_direct(source)
    running = with_db(lambda cur, ph: pending(cur))
    if running:
        return {"started": False, "running": True, "since": running[0][1]}
    ids = styles_to_check()
    if not ids:
        raise RuntimeError("No styles to check yet. Upload a Myntra sales report first.")
    inp = {"startUrls": [{"url": f"https://www.myntra.com/{s}"} for s in ids], "pageFunction": PAGE_FUNCTION,
           "proxyConfiguration": {"useApifyProxy": True, "apifyProxyGroups": ["RESIDENTIAL"], "apifyProxyCountry": "IN"},
           "maxConcurrency": 10, "maxRequestRetries": 3, "maxPagesPerCrawl": len(ids) + 5}
    run = apify("POST", f"acts/{APIFY_ACTOR}/runs?memory=1024&timeout=900", inp)["data"]
    st = now_ist()

    def rec(cur, ph):
        cur.execute(f"INSERT INTO mps_my_apify (run_id, started_at, run_date, source, n, status) VALUES ({ph},{ph},{ph},{ph},{ph},'running')",
                    (run["id"], st.strftime("%Y-%m-%d %H:%M"), st.strftime("%Y-%m-%d"), source, len(ids)))
    with_db(rec)
    return {"started": True, "runId": run["id"], "styles": len(ids)}


def collect_finished():
    """Save the prices from any Apify job that has finished. Safe to call often (one quick Apify call per running job)."""
    if not APIFY_TOKEN:
        return None
    running = with_db(lambda cur, ph: pending(cur))
    out = None
    for run_id, started, day, source, n in running:
        st = apify("GET", f"actor-runs/{run_id}", timeout=15)["data"]
        status = st.get("status")
        if status in ("READY", "RUNNING"):
            out = {"running": True, "since": started}
            continue

        def claim(cur, ph):  # only one caller saves a finished job
            cur.execute(f"UPDATE mps_my_apify SET status={ph} WHERE run_id={ph} AND status='running'", ("saving", run_id))
            return cur.rowcount == 1
        if not with_db(claim):
            continue
        final, note = "failed", status
        try:
            if status == "SUCCEEDED":
                items = apify("GET", f"datasets/{st['defaultDatasetId']}/items?clean=true&format=json", timeout=30)
                ERRS.clear()
                res = {}
                for it in items:
                    sid = str(it.get("sid") or "")
                    if not sid:
                        continue
                    if it.get("missing"):
                        res[sid] = {"missing": True}
                    elif it.get("price"):
                        res[sid] = it
                    else:
                        note_err(it.get("error") or "page without product data")
                ids = sorted(set(res) | {str(it.get("sid")) for it in items if it.get("sid")})
                r = save_prices(res, ids, day, started, source, n_checked=n)
                final, note = "saved", f"{r['ok']} prices, {r['changed']} changed"
        except Exception as e:
            note = str(e)[:200]
        with_db(lambda cur, ph: cur.execute(f"UPDATE mps_my_apify SET status={ph}, note={ph} WHERE run_id={ph}", (final, note, run_id)))
        if final != "saved":
            print(f"Apify price job {run_id} {status}: {note}")
    return out


# ---------------------------------------------------------------- sales upload
def upload(data):
    rows, f, t = data.get("rows") or [], str(data.get("from") or ""), str(data.get("to") or "")
    if not (DATE.match(f) and DATE.match(t) and f <= t):
        raise ValueError("The file's date range is missing")
    if (datetime.fromisoformat(t) - datetime.fromisoformat(f)).days > 400:
        raise ValueError("That file covers more than a year; upload it in smaller pieces")
    agg, styles = {}, {}
    for r in rows:
        d, s, sku, q, m = str(r[0]), str(r[1]).strip(), str(r[2] or "").strip()[:60], int(r[3]), float(r[4] or 0)
        if not DATE.match(d) or not s.isdigit() or not (f <= d <= t):
            raise ValueError(f"Row dated {d} is outside {f} to {t}")
        k = (d, s, sku)
        a = agg.get(k, [0, 0.0])
        a[0] += q; a[1] += m
        agg[k] = a
        styles[s] = (str(r[5] or "")[:60], str(r[6] or "")[:40])
    uid = now_ist().strftime("%Y%m%d%H%M%S") + "-" + hashlib.sha1(json.dumps([f, t, len(rows)]).encode()).hexdigest()[:6]

    def op(cur, ph):
        cur.execute(f"SELECT DISTINCT sale_date FROM mps_my_sales WHERE sale_date>={ph} AND sale_date<={ph}", (f, t))
        replaced = sorted(r[0] for r in cur.fetchall())
        cur.execute(f"DELETE FROM mps_my_sales WHERE sale_date>={ph} AND sale_date<={ph}", (f, t))
        many(cur, ph, "INSERT INTO mps_my_sales (sale_date, style_id, sku_code, qty, mrp_total, upload_id)",
             [(d, s, sku, q, m, uid) for (d, s, sku), (q, m) in agg.items()])
        cur.execute("SELECT style_id FROM mps_my_styles")
        have = {r[0] for r in cur.fetchall()}
        for s, (at, cat) in styles.items():
            if s in have:
                cur.execute(f"UPDATE mps_my_styles SET article_type=COALESCE(NULLIF({ph},''),article_type), category=COALESCE(NULLIF({ph},''),category) WHERE style_id={ph}", (at, cat, s))
            else:
                cur.execute(f"INSERT INTO mps_my_styles (style_id, name, article_type, category, first_seen) VALUES ({ph},{ph},{ph},{ph},{ph})",
                            (s, None, at, cat, f))
        units = sum(q for q, _ in agg.values())
        cur.execute(f"INSERT INTO mps_my_uploads (id, uploaded_at, file_name, date_from, date_to, rows_n, units) VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph})",
                    (uid, now_ist().strftime("%Y-%m-%d %H:%M"), str(data.get("file") or "")[:160], f, t, len(agg), units))
        return {"from": f, "to": t, "rows": len(agg), "units": units, "replaced": replaced}
    return with_db(op)


def catalogue(data):
    rows, out, seen = data.get("rows") or [], [], set()
    if len(rows) > 20000:
        raise ValueError("That catalogue has more than 20,000 rows")
    stamp = now_ist().strftime("%Y-%m-%d %H:%M")
    src = str(data.get("file") or "upload")[:120]
    for r in rows:
        sku, sid, g, ic, sz = (str(x or "").strip() for x in (list(r) + [""] * 5)[:5])
        if not sku or sku in seen:
            continue
        if g and not re.fullmatch(r"\d{8,14}", g):
            raise ValueError(f"GTIN {g} for {sku} isn't a barcode number")
        if not g and not ic:
            continue
        seen.add(sku)
        out.append((sku[:60], sid[:20], g, ic[:80], sz[:20], src, stamp))

    def op(cur, ph):
        cur.execute("SELECT sku_code FROM mps_my_catalogue")
        have = {r[0] for r in cur.fetchall()}
        many(cur, ph, "INSERT INTO mps_my_catalogue (sku_code, style_id, gtin, item_code, size, source, updated_at)", out,
             "ON CONFLICT (sku_code) DO UPDATE SET style_id=COALESCE(NULLIF(excluded.style_id,''), mps_my_catalogue.style_id), "
             "gtin=excluded.gtin, item_code=excluded.item_code, size=COALESCE(NULLIF(excluded.size,''), mps_my_catalogue.size), "
             "source=excluded.source, updated_at=excluded.updated_at")
        return {"saved": len(out), "new": sum(1 for r in out if r[0] not in have)}
    return with_db(op)


def everything():
    job_err = None
    try:
        collect_finished()
    except Exception as e:
        job_err = str(e)[:200]

    def op(cur, ph):
        out = {}
        cur.execute("SELECT sale_date, style_id, sku_code, qty, mrp_total FROM mps_my_sales ORDER BY sale_date")
        out["sales"] = [[d, s, k, int(q or 0), round(float(m or 0), 2)] for d, s, k, q, m in cur.fetchall()]
        cur.execute("SELECT style_id, name, article_type, category, colour, sizes FROM mps_my_styles")
        out["styles"] = {s: [n, a, c, col, json.loads(z) if z else {}] for s, n, a, c, col, z in cur.fetchall()}
        cur.execute("SELECT sku_code, style_id, gtin, item_code, size, updated_at FROM mps_my_catalogue")
        out["catalogue"] = [list(r) for r in cur.fetchall()]
        cur.execute("SELECT style_id, valid_from, price, mrp, oos FROM mps_my_price ORDER BY style_id, valid_from")
        out["prices"] = [[s, v, p, m, int(o or 0)] for s, v, p, m, o in cur.fetchall()]
        cur.execute("SELECT run_date, started_at, finished_at, source, checked, ok, failed, changed, note FROM mps_my_runs ORDER BY run_date DESC")
        out["runs"] = [list(r) for r in cur.fetchall()]
        cur.execute("SELECT uploaded_at, file_name, date_from, date_to, rows_n, units FROM mps_my_uploads ORDER BY uploaded_at DESC")
        out["uploads"] = [list(r) for r in cur.fetchall()]
        cur.execute("SELECT status, started_at, note, n FROM mps_my_apify ORDER BY started_at DESC LIMIT 1")
        j = cur.fetchall()
        out["job"] = list(j[0]) if j else None
        return out
    d = with_db(op)
    d["today"] = now_ist().strftime("%Y-%m-%d")
    d["cron"] = bool(os.environ.get("CRON_SECRET"))  # the nightly check can only get past the password gate with this set
    d["apify"] = bool(APIFY_TOKEN) if ON_VERCEL else None
    d["jobError"] = job_err
    return d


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
        if is_cron(self.headers):
            if self._nodb():
                return
            try:
                got = collect_finished()
                today = now_ist().strftime("%Y-%m-%d")

                def started_today(cur, ph):
                    cur.execute(f"SELECT 1 FROM mps_my_apify WHERE run_date={ph} UNION SELECT 1 FROM mps_my_runs WHERE run_date={ph}", (today, today))
                    return bool(cur.fetchall())
                if got or with_db(started_today):
                    return self._json(200, {"collected": True, "running": bool(got)})
                return self._json(200, start_check("auto, 9 pm"))
            except Exception as e:
                return self._json(500, {"error": f"{type(e).__name__}: {e}"[:300]})
        if not authed(self.headers):
            return self._json(401, {"error": "login"})
        if self._nodb():
            return
        try:
            self._json(200, everything())
        except Exception as e:
            self._json(500, {"error": f"Couldn't read the Myntra SOR data ({type(e).__name__})"})

    def do_POST(self):
        if not authed(self.headers):
            return self._json(401, {"error": "login"})
        if self._nodb():
            return
        op = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("op", [""])[0]
        try:
            if op == "run":
                return self._json(200, start_check("manual"))
            if op == "catalogue":
                n = int(self.headers.get("Content-Length") or 0)
                if n > 8_000_000:
                    return self._json(413, {"error": "That file is too big."})
                return self._json(200, catalogue(json.loads(self.rfile.read(n) or b"{}")))
            if op == "upload":
                n = int(self.headers.get("Content-Length") or 0)
                if n > 8_000_000:
                    return self._json(413, {"error": "That file is too big. Upload a month or less at a time."})
                return self._json(200, upload(json.loads(self.rfile.read(n) or b"{}")))
            self._json(400, {"error": "Bad request"})
        except (ValueError, TypeError, KeyError, IndexError) as e:
            self._json(400, {"error": str(e) or "That file couldn't be read"})
        except Exception as e:
            self._json(500, {"error": f"{type(e).__name__}: {e}"[:300]})
