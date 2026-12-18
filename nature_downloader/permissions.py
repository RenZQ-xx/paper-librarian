"""Local permission observations. Never import cookies or credential data."""
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
from time import time
from urllib.parse import urlsplit

from . import trusted_pdf
from .article_routes import BATCH_PUBLISHERS
from .paths import DOWNLOADS, PERMISSIONS
from .resolver import TaskError, browser_publisher
from .ustc import BROWSER_ONLY, SHARED_BROWSER, EXTENDED_SHARED

HOME = PERMISSIONS
FRESH = 30 * 60
PUBLIC = {"MDPI", trusted_pdf.PUBLISHER, "arXiv", "RFC Editor", "Quantum", "LMU edoc", "UvA-DARE"}
SHAREABLE = SHARED_BROWSER | EXTENDED_SHARED
CATALOG = json.loads(Path(__file__).with_name("catalog.json").read_text(encoding="utf8"))
GOOD = {"login", "available"}
QUEUE_PRIORITY = {"ok":0, "ready":1, "pending":2, "error":3, "needs_action":4, "skipped":5}


FAILURES = {"verification_network_error": "network", "network_connection_error": "network", "authentication_required": "login_needed", "browser_verification_required": "verify",
            "rate_limited": "limited", "access_denied": "denied", "network_timeout": "network",
            "unsupported_url": "route", "browser_error": "network",
            "gateway_error": "network", "pdf_response_timeout": "network"}


DIMENSIONS = {"identity": "机构认证", "network": "网络连接", "verification": "网站验证", "article": "最近单篇权益"}


def observations(row):
    """Only update the dimensions actually observed, independently of the overall badge."""
    if any(row.get(k) for k in ("skipped", "reused", "stopped_by", "blocked_by_sample")):
        return {}
    result = {}
    code, kind = row.get("code"), row.get("access_kind")
    if row.get("login_confirmed") or row.get("institution_confirmed"):
        result["identity"] = "已确认"
    elif code == "authentication_required":
        result["identity"] = "登录待核实"
    if code == "article_entitlement":
        result.update(article="单篇待核实", network="已连接", verification="未见拦截")
    elif code == "verification_network_error":
        result.update(network="验证域异常", verification="未完成")
    elif FAILURES.get(code) == "network":
        result["network"] = "连接异常"
    elif code == "browser_verification_required":
        result["verification"] = "需人工验证"
    elif code in {"access_denied", "rate_limited"}:
        result["verification"] = "平台限流" if code == "rate_limited" else "访问受限"
    elif code in ("ieee_access_unknown", "ieee_controls_missing", "ieee_reader_failure"):
        result["article"] = "权限信号不足" if code != "ieee_reader_failure" else "阅读器未交付"
    elif code == "authentication_required":
        result.update(network="已连接", article="要求登录")
    elif not code and (row.get("checked") or row.get("status") == "ok"):
        result.update(network="已连接", verification="未见拦截")
        if kind in {"open", "available"}:
            result["article"] = "公开" if kind == "open" else "可访问"
    return result


class Busy(TaskError):
    code = "permission_center_busy"


def profile_for(pub, shared):
    return "shared" if pub in shared else "individual"


def public_sample(url):
    # Only store article URLs already normalized by multi._plan.
    parts = urlsplit(url)
    return (parts.scheme == "https" and not parts.username and not parts.fragment
            and (not parts.query or (parts.hostname == "opg.optica.org" and
                 parts.query.lower().startswith("uri=") and "&" not in parts.query)))


@contextmanager
def exclusive(home):
    # A process crash releases the lock, including while waiting on SSO.
    with (home / "active.lock").open("a+b") as f:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise Busy("已有认证或下载任务在运行，请在权限中心查看。") from exc
        else:
            import fcntl
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Busy("已有认证或下载任务在运行，请在权限中心查看。") from exc
        yield


class Permissions:
    def __init__(self, home=HOME, *, downloads=None):
        self.home = Path(home)
        self.downloads = (Path(downloads) if downloads is not None else
                          DOWNLOADS if self.home == HOME else self.home.parent)
        self.home.mkdir(parents=True, exist_ok=True)
        self.path = self.home / "center.sqlite"
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS observation (
                pub TEXT, profile TEXT, journal TEXT, state TEXT, stamp REAL, deadline REAL,
                PRIMARY KEY(pub,profile,journal));
            CREATE TABLE IF NOT EXISTS dimension (
                pub TEXT, profile TEXT, axis TEXT, value TEXT, stamp REAL,
                PRIMARY KEY(pub,profile,axis));
            CREATE TABLE IF NOT EXISTS sample (
                pub TEXT, journal TEXT, url TEXT, kind TEXT, stamp REAL, PRIMARY KEY(pub,journal));
            CREATE TABLE IF NOT EXISTS article_access (
                pub TEXT, url TEXT, journal TEXT, kind TEXT, restricted INTEGER, readable INTEGER,
                PRIMARY KEY(pub,url));
            CREATE TABLE IF NOT EXISTS live (id INTEGER PRIMARY KEY, data TEXT, token TEXT, action TEXT);
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def task(self):
        with exclusive(self.home):
            try:
                yield
            finally:
                with self.db() as db:
                    db.execute("DELETE FROM live")

    def publish(self, report, active, event, token):
        if report["status"] != "running":
            return
        queue = {}
        for row in report["results"]:
            pub = row["publisher"]
            item = queue.setdefault(pub, dict(count=0, profile=row.get("profile"), state="pending", journals=[]))
            item["count"] += 1
            journal = row.get("journal")
            if journal and journal not in item["journals"]:
                item["journals"].append(journal)
            state = "skipped" if row.get("skipped") else row["status"]
            # One ready open article must not hide a pending or blocked subscription check.
            if QUEUE_PRIORITY[state] > QUEUE_PRIORITY[item["state"]] or item["count"] == 1:
                item["state"] = state
        data = dict(phase=report["phase"], only=report["preflight_only"], event=event,
                    task_dir=report.get("task_dir"), downloads=report.get("downloads",{}),
                    inflight=report.get("inflight", {}), waiting=report.get("waiting", []),
                    stage_at=report.get("stage_at", {}), signins=report.get("signins", []),
                    sso_limit=report.get("sso_limit", 1), sso_active=report.get("sso_active", []),
                    school_phase=report.get("school_phase"),
                    work_pages=report.get("work_pages", []), peak=report.get("peak_work_pages", 0),
                    since=report.get("started_at_utc"), workers=report.get("parallel_limit", 1),
                    mode=report.get("auth_mode", "smart"),
                    verifying_login=bool(event == "verification" and active and active.get("login_requested")),
                    unattended=report.get("unattended_download", False),
                    current=active["publisher"] if active else report.get("current_platform"), queue=queue)
        with self.db() as db:
            db.execute("""INSERT INTO live VALUES(1,?,?,NULL) ON CONFLICT(id) DO UPDATE SET
             data=excluded.data, token=excluded.token, action=CASE WHEN live.token=excluded.token
             THEN live.action ELSE NULL END""", (json.dumps(data), token))

    def command(self, token, action):
        if not token or not isinstance(action, str):
            return False
        with self.db() as db:
            if action.startswith("focus:"):
                row = db.execute("SELECT data FROM live WHERE token=?", (token,)).fetchone()
                if not row or action[6:] not in json.loads(row[0]).get("waiting", []):
                    return False
            elif action not in ("skip", "resume"):
                return False
            return db.execute("UPDATE live SET action=? WHERE token=? AND action IS NULL",
                              (action, token)).rowcount == 1

    def consume(self):
        with self.db() as db:
            row = db.execute("SELECT action FROM live WHERE action IS NOT NULL").fetchone()
            if row:
                db.execute("UPDATE live SET action=NULL")
                return row[0]

    def remember(self, row):
        pub, profile = row["publisher"], row["profile"]
        journal = row.get("journal", "").strip()[:200]
        url = row.get("url", "")
        kind = row.get("access_kind", "")
        code = row.get("code")
        if row.get("reused") or row.get("stopped_by") or row.get("blocked_by_sample"):
            return
        now = time()
        state = FAILURES.get(code)
        if not state and row.get("status") == "error" and not row.get("checked"):
            state = "failed"
        if row.get("skipped"):
            state = "verify" if row.get("skip_event") == "verification" else "login_needed" if row.get("login_requested") else "stale"
        elif not state and (row.get("checked") or row["status"] == "ok"):
            if kind == "open":
                state = "open"
            elif kind == "available":
                state = "login" if row.get("login_confirmed") else "available"
        deadline = row.get("retry_not_before_utc")
        until = datetime.fromisoformat(deadline).timestamp() if deadline else 0
        with self.db() as db:
            db.executemany("INSERT OR REPLACE INTO dimension VALUES(?,?,?,?,?)",
                           [(pub, profile, key, value, now) for key, value in observations(row).items()])
            self._learn(db, row)
            if public_sample(url) and code != "unsupported_url":
                db.execute("""INSERT INTO sample VALUES(?,?,?,?,?) ON CONFLICT(pub,journal)
                    DO UPDATE SET url=excluded.url,kind=excluded.kind,stamp=excluded.stamp
                    WHERE excluded.kind='available' OR sample.kind!='available'""",
                    (pub, journal, url, kind, now))
            if not state:
                return
            if code == "article_entitlement":
                # An individual restriction cannot revoke an observed platform login.
                return
            for label in {journal, ""}:
                old = db.execute("SELECT * FROM observation WHERE pub=? AND profile=? AND journal=?",
                                 (pub,profile,label)).fetchone()
                if old and old["deadline"] > now:
                    continue
                if old and state == "open" and old["state"] != "open":
                    continue
                # A successful sample recheck refreshes access, not identity.
                # Keep its actual evidence and time even after a recent login.
                db.execute("INSERT OR REPLACE INTO observation VALUES(?,?,?,?,?,?)",
                           (pub,profile,label,state,now,until))

    @staticmethod
    def _learn(db, row):
        """Remember article properties, never a session or an authorization decision."""
        pub, url = row["publisher"], row.get("url", "")
        if (pub in PUBLIC or row.get("skipped") or row.get("stopped_by") or row.get("reused")
                or not public_sample(url) or browser_publisher(url) != pub):
            return
        code = row.get("code")
        if code in {"unsupported_url", "accepted_no_pdf"}:
            db.execute("DELETE FROM article_access WHERE pub=? AND url=?", (pub, url))
            db.execute("UPDATE sample SET kind='retired' WHERE pub=? AND url=?", (pub, url))
            return
        kind = row.get("access_kind")
        if code == "authentication_required":
            kind = "needs_auth"
        elif code or not (row.get("checked") or row.get("status") == "ok"):
            return
        if kind not in {"open", "available", "needs_auth"}:
            return
        # A forced sign-in or an accessible button alone is not a paywall.
        restricted = kind == "needs_auth" or bool(row.get("required_login"))
        db.execute("""INSERT INTO article_access VALUES(?,?,?,?,?,?)
            ON CONFLICT(pub,url) DO UPDATE SET kind=excluded.kind,
            journal=coalesce(nullif(excluded.journal,''), article_access.journal),
            restricted=CASE WHEN excluded.kind='open' THEN 0 ELSE max(restricted,excluded.restricted) END,
            readable=CASE WHEN excluded.kind='open' THEN 0 ELSE max(readable,excluded.readable) END""",
            (pub, url, row.get("journal","").strip()[:200], kind,
             int(restricted and kind != "open"), int(kind == "available")))

    def fixed_sample(self, pub):
        # UPSERT preserves rowid. Later articles do not displace a working sample.
        with self.db() as db:
            row = db.execute("""SELECT pub,url,journal,kind FROM article_access
                WHERE pub=? AND restricted AND readable ORDER BY rowid LIMIT 1""", (pub,)).fetchone()
            # Only a probe target. Never manufacture readable/available evidence.
            seed = CATALOG.get(pub)
            if row is None and seed and seed["role"] == "subscription_candidate":
                row = db.execute("""SELECT pub,url,journal,kind FROM sample
                    WHERE pub=? AND url=? AND kind NOT IN ('open','retired')
                    AND NOT EXISTS (SELECT 1 FROM article_access
                                    WHERE pub=? AND url=? AND kind='open') LIMIT 1""",
                    (pub, seed["url"], pub, seed["url"])).fetchone()
        if row and public_sample(row["url"]) and browser_publisher(row["url"]) == pub:
            return dict(row)

    def known_open(self, pub):
        with self.db() as db:
            return {r[0] for r in db.execute(
                "SELECT url FROM article_access WHERE pub=? AND kind='open'", (pub,))}

    def representatives(self, group):
        """Rank actual task rows for a live check, preserving delivery order."""
        pub = group[0]["publisher"]
        with self.db() as db:
            known = {r["url"]: r["kind"] for r in db.execute(
                "SELECT url,kind FROM sample WHERE pub=?", (pub,))}
            known.update(db.execute("SELECT url,kind FROM article_access WHERE pub=?", (pub,)))
            db.executemany("INSERT OR IGNORE INTO sample VALUES(?,?,?,'',0)",
                           [(pub, r.get("journal",""), r["url"]) for r in group
                            if public_sample(r["url"])])
        rank = {"available":0, "needs_auth":0, "open":2}
        return sorted(group, key=lambda r: rank.get(known.get(r["url"]),1))

    def observation(self, pub, profile):
        with self.db() as db:
            row = db.execute("SELECT * FROM observation WHERE pub=? AND profile=? AND journal=''",
                             (pub,profile)).fetchone()
        return self.describe(row)

    @staticmethod
    def describe(row):
        if not row:
            return dict(state="unknown", stamp=0, deadline=0)
        state = row["state"]
        if (state in GOOD | {"open"} and not 0 <= time()-row["stamp"] < FRESH or
                state == "limited" and row["deadline"] and time() >= row["deadline"]):
            state = "stale"
        return dict(state=state, stamp=row["stamp"], deadline=row["deadline"])

    def seed_catalog(self, downloads):
        # Built-in URLs have no access state. Keep locally learned samples.
        with self.db() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version >= 4:
                return
            for pub, entry in CATALOG.items():
                url = entry["url"]
                if not public_sample(url) or browser_publisher(url) != pub:
                    raise TaskError(f"内置样本与平台不匹配：{pub}")
                db.execute("INSERT OR IGNORE INTO sample VALUES(?,?,?,'',0)",
                           (pub, entry["journal"], url))
            if version >= 2:
                db.execute("PRAGMA user_version=4")
                return
        samples = {}
        history = []
        for path in sorted(downloads.rglob("multi-results.json"), key=lambda p:p.stat().st_mtime):
            try:
                report = json.loads(path.read_text(encoding="utf8"))
                for row in report["results"]:
                    pub, url = row["publisher"], row["url"]
                    if (pub not in BATCH_PUBLISHERS or not public_sample(url)
                            or browser_publisher(url) != pub or row.get("code") == "unsupported_url"):
                        continue
                    journal = row.get("journal", "").strip()[:200]
                    kind = row.get("access_kind", "")
                    if kind or row.get("code") == "authentication_required":
                        # Only smart preflights with a login transition establish both facts.
                        transitioned = (report.get("auth_mode") == "smart" and row.get("checked")
                                        and row.get("login_requested") and row.get("login_confirmed"))
                        history.append(dict(row, required_login=row.get("required_login") or transitioned))
                    if kind not in {"available", "open", "needs_auth"}:
                        kind = ""
                    score = (kind == "available", kind != "open", bool(row.get("checked")))
                    if (pub,journal) not in samples or samples[pub,journal][0] < score:
                        samples[pub,journal] = (score, url, kind)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        with self.db() as db:
            db.executemany("INSERT OR IGNORE INTO sample VALUES(?,?,?,?,0)",
                           [(pub,j,url,kind) for (pub,j),(_,url,kind) in samples.items()])
            for row in history:
                self._learn(db, row)
            db.execute("PRAGMA user_version=4")

    def sample(self, pub, journal=None):
        if journal is None:
            fixed = self.fixed_sample(pub)
            if fixed:
                return fixed
        with self.db() as db:
            row = db.execute("""SELECT * FROM sample WHERE pub=? AND kind!='retired' AND (? IS NULL OR journal=?)
                 ORDER BY kind='available' DESC, kind='needs_auth' DESC,
                          kind='open' ASC, stamp DESC LIMIT 1""", (pub,journal,journal)).fetchone()
            return dict(row) if row else None

    def snapshot(self):
        with self.db() as db:
            live = db.execute("SELECT * FROM live").fetchone()
            ob = {(r["pub"],r["profile"],r["journal"]): r for r in db.execute("SELECT * FROM observation")}
            axes = {(r["pub"],r["profile"],r["axis"]): r for r in db.execute("SELECT * FROM dimension")}
            samples = list(db.execute("SELECT pub,journal FROM sample WHERE kind!='retired' ORDER BY journal"))
        task = None
        if live:
            try:
                with exclusive(self.home):
                    pass
            except Busy:
                task = dict(json.loads(live["data"]), token=live["token"], sent=bool(live["action"]))
        items = []
        for pub in sorted(BATCH_PUBLISHERS):
            profiles = ["individual"]
            if pub in SHAREABLE:
                profiles.append("shared")
            names = {r["journal"] for r in samples if r["pub"] == pub}
            queue = task["queue"].get(pub) if task else None
            default = profile_for(pub, SHARED_BROWSER)
            if queue and queue.get("profile"):
                default = queue["profile"]
            for profile in profiles:
                info = self.describe(ob.get((pub,profile,"")))
                journals = sorted((names | set(queue["journals"] if queue else [])) - {""})
                def journal_status(name):
                    status = self.describe(ob.get((pub,profile,name)))
                    if info["state"] in {"login_needed","verify","denied","limited"} and status["state"] in GOOD:
                        status["state"] = "stale"
                    return status
                # Older installations have only one aggregate observation. Migrate
                # only the fact it proves, retaining its time instead of refreshing it.
                old = ob.get((pub, profile, ""))
                prior = {"denied": ("verification", "访问受限"), "limited": ("verification", "平台限流"),
                         "verify": ("verification", "需人工验证"), "network": ("network", "连接异常"),
                         "login": ("identity", "已确认"), "login_needed": ("identity", "登录待核实"),
                         "open": ("article", "公开"), "available": ("article", "可访问")}
                dimensions = {}
                for key in DIMENSIONS:
                    entry = axes.get((pub, profile, key))
                    value, stamp = (entry["value"], entry["stamp"]) if entry else ("未检测", 0)
                    if not entry and old and old["state"] in prior and prior[old["state"]][0] == key:
                        value, stamp = prior[old["state"]][1], old["stamp"]
                    if key == "verification" and info["state"] == "limited" and value == "访问受限":
                        value = "平台限流"
                    dimensions[key] = dict(value=value, stamp=stamp, stale=bool(stamp and not 0 <= time()-stamp < FRESH))
                items.append(dict(pub=pub, dimensions=dimensions, profile=profile, default=profile==default, public=pub in PUBLIC, browser_only=pub in BROWSER_ONLY,
                                  observed=ob[pub,profile,""]["state"] if (pub,profile,"") in ob else "unknown",
                                  optional=pub in EXTENDED_SHARED, pilot=pub in EXTENDED_SHARED,
                                  sample=bool(names), journals=[dict(name=j, sample=j in names,
                                  **journal_status(j)) for j in journals], **info))
        return dict(task=task, items=items, fresh=FRESH)
