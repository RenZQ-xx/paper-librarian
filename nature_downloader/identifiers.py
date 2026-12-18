"""Conservative identifier evidence for new plans. No browser or session access."""
from collections import defaultdict
from dataclasses import dataclass
import json
import re
import time
import unicodedata
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .resolver import ARXIV_ID


@dataclass(frozen=True)
class Evidence:
    url: str
    source: str
    review: str = ""


def normalized(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.sub("[‐‑‒–—]", "-", text).split()).strip(" .。")


def searchable(title):
    return (12 <= len(title) <= 450 and sum(c.isalnum() for c in title) >= 10
            and not re.search(r"(?i)https?:|www\.|@|\\|[?#=](?=\S)|^/|[\x00-\x1f]|10\.\d{4,}/", title))


def volume_fields(text):
    """Untitled journal citations, e.g. 'A. Author, J. Example 12, 34 (2001)'."""
    match = re.fullmatch(r"(.+), ([^,]+?) (\d{1,5})(?:\(\d+\))?,\s*"
                         r"([a-zA-Z]?\d+[a-zA-Z]?)(?:[-–]\d+)? \(((?:18|19|20)\d\d)\)\.?", text)
    if not match:
        return {}
    authors, journal, volume, page, year = match.groups()
    first = re.split(r",| and ", authors, 1)[0]
    surname = re.fullmatch(r"(?:[A-Z]\.[ -]*)+([^\d.,]+)", first)
    if not surname or re.search(r'["“”]', authors):
        return {}
    return dict(author=surname[1], journal=journal, year=year, volume=volume, page=page)


def _surname(author):
    first = re.split(r",| and ", author, 1)[0].strip()
    return re.sub(r"^(?:[A-Z]\.[ -]*)+", "", first)


def bibliography_query(record):
    """Only send the five validated fields. Do not send free-form missing-title text."""
    author = _surname(record.get("author", ""))
    journal = record.get("journal", "").strip()
    year = str(record.get("year", ""))
    volume = record.get("volume", "")
    page = re.split(r"[-–—]", record.get("page", ""))[0]
    if (re.fullmatch(r"[^\W\d_][\w.’' -]{0,59}", author)
            and re.fullmatch(r"[\w .&'’()\-:]{2,100}", journal)
            and not _venue(journal).startswith("arxiv") and _venue(journal)
            and re.fullmatch(r"(?:18|19|20)\d{2}", year)
            and re.fullmatch(r"\d{1,5}", volume)
            and re.fullmatch(r"[a-zA-Z]?\d{1,10}[a-zA-Z]?", page)):
        return " ".join((author, journal, year, volume, page))
    return ""


def citation_fields(text):
    """Split common journal references. Never use a volume/page string as a title."""
    year = r"\(((?:18|19|20)\d{2})[a-z]?\)"
    byline = re.match(r"(?:[A-Z]\.|[^.,]{2,35}, [A-Z]\.|[^,]+ [A-Z]+ \(\d{4}[a-z]?\))", text)
    if not re.search(year, text):
        if (byline and ", " in text) or text.count(". ") >= 2 or (len(text) > 250 and ". " in text):
            return dict(unparsed_citation=True)
        return {}
    # Author AB, Other CD (2020a) Article title. Journal 12(3):45–56
    dated = re.fullmatch(r"([^\d]+?)\s+" + year + r"\s+(.+?)\.\s+(.+)", text)
    if dated:
        authors, date, title, tail = dated.groups()
        journal = re.split(r"\s+\d+[:(,]", tail, 1)[0]
        if journal != tail and not tail.startswith("In:"):
            return dict(author=authors.split(",")[0], year=date, title=title, journal=journal)
        return dict(unparsed_citation=True)
    # A. Author, B. Other, Article title, Journal 12 (3) (2020) 45.
    numbered = re.fullmatch(r"(.+), ([^,]+?) \d+(?: \([^)]+\))? " + year + r" .+", text)
    if numbered:
        head, journal, date = numbered.groups()
        parts = head.split(", ")
        for i, part in enumerate(parts):
            if not re.match(r"[A-Z]\.|et al\.$", part):
                if i:
                    return dict(author=parts[0], year=date, title=", ".join(parts[i:]), journal=journal)
                break
    end = re.fullmatch(r"(.+) \d+(?:\([^)]*\))?, [^,]+ " + year + r"\.?", text)
    if end:
        head, date = end.groups()
        # Initials first with a quoted title, or surname first with a period separator.
        parts = (re.fullmatch(r'(.+?), [“"](.+?)[,.]?[”"],? (.+)', head)
                 or re.fullmatch(r"([^.,]+, [A-Z]\..*?)(?<=\.) (?!& |[A-Z]\.|et al\.)(.+?)\. (.+)", head))
        if parts:
            authors, title, journal = parts.groups()
            first = re.split(r",| and ", authors, 1)[0]
            return dict(author=first, year=date, title=title, journal=journal)
    if byline or end or numbered:
        return dict(unparsed_citation=True)
    return {}


_STAMP = re.compile(r"\barXiv:\s*(\S+v[1-9]\d*)\s+(?:\[[^]]{1,40}\]\s+)?"
                    r"\d{1,2}\s+[A-Za-z]{3}\s+\d{4}\b", re.I)
_DOI = re.compile(r"(?:\bdoi\s*:\s*|digital object identi\s*fier\s+|https?://(?:dx\.)?doi\.org/)"
                  r"(10\.\d{4,9}/[-._;()/:a-z0-9]+)", re.I)


def _compact(text):
    # Some PDF fonts render an fi ligature as a form feed.
    return re.sub(r"\s+", "", normalized(text.replace("\f", "fi")))


def pdf_evidence(directory, record):
    """Only inspect an explicitly named local PDF within the input tree."""
    name = record.get("pdf")
    if not name or name.startswith(("\\\\", "//")) or not name.lower().endswith(".pdf"):
        return None
    try:
        base = directory.resolve()
        path = base / name
        if (not path.is_relative_to(base) or ".." in path.parts or path.is_reserved()
                or ":" in str(path.relative_to(base)) or not path.resolve().is_relative_to(base)
                or not path.is_file() or path.stat().st_size > 64 * 1024**2):
            return None
        from pypdf import PdfReader
        with path.open("rb") as stream:
            pdf = PdfReader(stream)
            page = pdf.pages[0].extract_text()
            title = (pdf.metadata or {}).get("/Title", "")
    except Exception:
        # Damaged, encrypted or unreadable files must not abort other records.
        return None
    text = unicodedata.normalize("NFKC", page)
    front = re.split(r"(?im)^\s*(?:references|bibliography)\s*$", text[:5000])[0]
    ids = {i for i in _STAMP.findall(text) if ARXIV_ID.fullmatch(i)}
    dois = {i.rstrip(".,;").lower() for i in _DOI.findall(front)}
    if len(ids) + len(dois) != 1:
        return None
    wanted = _compact(record["title"])
    heading = _compact(_STAMP.sub("", text)[:650])
    matches = wanted == _compact(str(title)) or 0 <= heading.find(wanted) <= 90
    reason = "" if matches else "PDF 首页与清单题名不符，请核对"
    if ids:
        venue = _venue(record.get("journal", ""))
        if venue and not venue.startswith("arxiv"):
            reason = reason or "本地仅发现预印本，需核对期刊版本"
        return Evidence("https://arxiv.org/abs/" + ids.pop(), "本地 PDF · arXiv 版本戳", reason)
    if not re.search(r"(?i)(?:\bdoi\s*:|digital object identi\s*fier)\s*10\.", front):
        reason = reason or "首页仅见 DOI 链接，请确认是否为本文"
    return Evidence("https://doi.org/" + dois.pop(), "本地 PDF · 首页 DOI", reason)


def history_index(downloads, wanted):
    """Use only successful result rows, never a pending plan or a free-form CSV."""
    found = defaultdict(list)
    if downloads and wanted:
        for pattern in ("*/multi-results.json", "*/*/multi-results.json"):
            for file in downloads.glob(pattern):
                try:
                    data = json.loads(file.read_text("utf-8-sig"))
                except (ValueError, OSError):
                    continue
                rows = data.get("results") if isinstance(data, dict) else None
                for row in rows if isinstance(rows, list) else ():
                    if (isinstance(row, dict) and row.get("status") == "ok"
                            and isinstance(row.get("title"), str) and isinstance(row.get("url"), str)):
                        key = normalized(row["title"])
                        if key in wanted:
                            found[key].append(row)
    return found


def _venue(value):
    name = normalized(value.strip("* "))
    return "" if name in {"unknown", "unknown journal", "未知", "n/a"} else name


def _year(record):
    match = re.search(r"\b(?:18|19|20)\d\d\b", str(record.get("year", "")))
    return match[0] if match else ""


def history_evidence(hits, record):
    venue, year = _venue(record.get("journal", "")), _year(record)
    choices = {}
    for row in hits:
        other = _venue(str(row.get("journal") or ""))
        if venue and other and not (venue == other or (len(venue) >= 20 and other.startswith(venue)
                                                      and record["journal"].endswith("..."))):
            continue
        if year and _year(row) and year != _year(row):
            continue
        author = record.get("author")
        if author and row.get("author") and normalized(author) != normalized(str(row["author"])):
            continue
        url = row["url"]
        if venue and not venue.startswith("arxiv") and url.lower().startswith(
                ("https://arxiv.org/", "https://doi.org/10.48550/arxiv.")):
            continue
        if not url.startswith("https://") or any(c in url for c in "?#@"):
            continue
        choices[url.casefold().rstrip("/")] = url
    if len(choices) == 1:
        return Evidence(next(iter(choices.values())), "历史下载 · 同题名")
    if choices:
        return Evidence("", "历史下载", "历史中存在多个同名入口，请核对")


def _journal_matches(wanted, actual):
    if wanted.replace(".", "") == actual.replace(".", ""):
        return True
    # Only expand explicit abbreviations with accompanying whole words.
    words, other = wanted.split(), actual.split()
    return (len(words) == len(other) and any(a == b for a, b in zip(words, other))
            and all(a == b or (a.endswith(".") and len(a) >= 4 and b.startswith(a[:-1]))
                    for a, b in zip(words, other)))


def _abbreviation(wanted, actual):
    # Allow "Am. J. Phys." for "American Journal of Physics" only with volume/page evidence.
    short = wanted.split()
    full = [v for v in actual.split() if v not in {"of", "the", "and"}]
    return (len(short) == len(full) >= 2 and "." in wanted and any(len(w.rstrip(".")) >= 3 for w in short)
            and all(a == b or (a.endswith(".") or i == len(short)-1)
                    and b.startswith(a.rstrip(".")) for i, (a, b) in enumerate(zip(short, full))))


def _crossref(items, record, *, bibliography=False):
    year, venue = _year(record), _venue(record.get("journal", ""))
    author = normalized(record.get("author", ""))
    if bibliography:
        author = normalized(_surname(record["author"]))
    choices, candidates = {}, {}
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in {"journal-article", "proceedings-article"}:
            continue
        titles = item.get("title")
        if not bibliography and (not isinstance(titles, list) or not titles
                                 or normalized(str(titles[0])) != normalized(record["title"])):
            continue
        doi = str(item.get("DOI", "")).lower()
        if not re.fullmatch(r"10\.\d{4,9}/[-._;()/:a-z0-9]+", doi):
            continue
        years = {str(parts[0]) for key in ("published", "published-online", "published-print")
                 for parts in (item.get(key) or {}).get("date-parts", []) if parts}
        venues = {_venue(str(v)) for k in ("container-title", "short-container-title")
                  for v in item.get(k) or []}
        authors = item.get("author") or [{}]
        family = normalized(str(authors[0].get("family") or ""))
        if bibliography:
            page = re.split(r"[-–—]", record["page"])[0].casefold()
            pages = {re.split(r"[-–—]", str(item.get(k) or ""))[0].casefold()
                     for k in ("page", "article-number")}
            if family != author or year not in years or page not in pages:
                continue
            venue_ok = any(_journal_matches(venue, v) or _abbreviation(venue, v) for v in venues)
            volume_ok = record["volume"] == str(item.get("volume", ""))
            if venue_ok and volume_ok:
                choices[doi] = "https://doi.org/" + doi
            elif venue_ok or volume_ok:
                candidates[doi] = "https://doi.org/" + doi
            continue
        if (year and year not in years
                or author and (not family or not re.search(r"(?<!\w)" + re.escape(family) + r"(?!\w)", author))):
            continue
        if venue and not any(_journal_matches(venue, v) for v in venues):
            candidates[doi] = "https://doi.org/" + doi
            continue
        choices[doi] = "https://doi.org/" + doi
    if len(choices) == 1:
        return Evidence(next(iter(choices.values())), "Crossref · 作者刊名年卷页匹配" if bibliography else "Crossref · 题名匹配")
    if choices:
        return Evidence("", "Crossref", "多个 DOI 同时匹配，请核对")
    if len(candidates) == 1:
        return Evidence(next(iter(candidates.values())), "Crossref", "候选的刊名或卷号未能核实，请核对")


def _arxiv(entries, record):
    author = normalized(record.get("author", ""))
    year = _year(record)
    choices = set()
    for item in entries:
        if normalized(item.findtext("{*}title") or "") != normalized(record["title"]):
            continue
        if year and year != (item.findtext("{*}published") or "")[:4]:
            continue
        first = normalized(item.findtext("{*}author/{*}name") or "")
        if author and (not first or not re.search(r"(?<!\w)" + re.escape(first.split()[-1]) + r"(?!\w)", author)):
            continue
        match = re.fullmatch(r"https?://arxiv\.org/abs/(\S+)", item.findtext("{*}id") or "")
        if match and ARXIV_ID.fullmatch(match[1]):
            choices.add("https://arxiv.org/abs/" + match[1])
    if len(choices) == 1:
        return Evidence(choices.pop(), "arXiv · 题名匹配")
    if choices:
        return Evidence("", "arXiv", "多个 arXiv 编号匹配，请核对")


class TitleLookup:
    """Per-import cache with shared Crossref request pacing and stop state."""
    def __init__(self):
        self.cache = {}
        self.stopped = set()
        self.next_request = {}

    def _fetch(self, provider, title, *, bibliography=False):
        arxiv = provider == "arXiv"
        if arxiv:
            query = urlencode({"search_query": 'ti:"' + title.replace('"', ' ') + '"', "max_results": 10})
            endpoint = "https://export.arxiv.org/api/query?"
        elif bibliography:
            query = urlencode({"query.bibliographic": title, "rows": 10,
                               "select": "DOI,author,volume,page,article-number,container-title,"
                                         "short-container-title,published,published-print,published-online,type"})
            endpoint = "https://api.crossref.org/works?"
        else:
            query = urlencode({"query.title": title, "rows": 10})
            endpoint = "https://api.crossref.org/works?"
        request = Request(endpoint + query, headers={"User-Agent": "PaperLibrarian/1.0"})
        time.sleep(max(0, self.next_request.get(provider, 0) - time.monotonic()))
        self.next_request[provider] = time.monotonic() + (3.1 if arxiv else 1)
        with urlopen(request, timeout=10) as response:
            payload = response.read(2_000_000)
        if arxiv:
            from defusedxml.ElementTree import fromstring
            return fromstring(payload).findall("{*}entry")
        return json.loads(payload)["message"]["items"]

    def search(self, record, *, citation=""):
        from xml.etree.ElementTree import ParseError
        title = citation or record["title"]
        # Never search for a preprint as a fallback for a journal article.
        arxiv = _venue(record.get("journal", "")).startswith("arxiv")
        provider = "arXiv" if arxiv else "Crossref"
        key = provider, bool(citation), normalized(title)
        try:
            if key not in self.cache and provider not in self.stopped:
                self.cache[key] = self._fetch(provider, title, bibliography=bool(citation))
            if isinstance(self.cache.get(key), list):
                if citation:
                    return (_crossref(self.cache[key], record, bibliography=True)
                            or Evidence("", provider, "未找到作者、刊名、年份、卷号和起始页一致的 DOI"))
                match = (_arxiv if arxiv else _crossref)(self.cache[key], record)
                return match or Evidence("", provider, "未找到题名和书目信息一致的标识符")
        except HTTPError as exc:
            if exc.code in {403, 429} or exc.code >= 500:
                self.stopped.add(provider)
            self.cache[key] = None
        except OSError:
            self.stopped.add(provider)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, ParseError):
            self.cache[key] = None
        return Evidence("", provider, "题名查询未完成，请稍后重试")
