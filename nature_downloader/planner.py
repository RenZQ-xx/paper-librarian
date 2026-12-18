"""Turn a bibliography into a stable, reviewable list of public article routes."""
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit, unquote

from .article_routes import BATCH_PUBLISHERS
from .optica_routes import public_url as optica_url
from .permissions import PUBLIC, SHAREABLE
from .ustc import BROWSER_ONLY
from .resolver import (DOI_HOSTS, LEGACY_AAS_DOI, TaskError, browser_publisher,
                       resolve_input, ARXIV_ID)

DOI = re.compile(r'(?i)(?<!\w)10\.\d{4,9}/[^\s<>"，。；|\]]+')
URL = re.compile(r'https?://[^\s<>"，。；|\]]+', re.I)
ARXIV = re.compile(r'(?i)\barxiv\s*:\s*([\w.-]+(?:/\d+)?(?:v\d+)?)')
NUMBER = re.compile(r'^\s*(?:\[(\d+)\]|(\d+)[.、)）](?!\d))\s*')
ARROW = re.compile(r"->|=>|→|⇒|⟶")
DOI_TOKEN = re.compile(r"(?i)(?<!\S)(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.\d{4,9}/[^\s?#<>]+$")
HEADERS = {
    "ref": ("ref", "原编号", "编号", "序号", "id", "key"),
    "title": ("title", "标题", "论文标题", "题名", "原文引文", "reference", "citation"),
    "journal": ("journal", "期刊", "期刊名", "刊名", "刊物或来源", "venue", "container-title", "booktitle"),
    "url": ("url", "链接", "网址", "论文链接", "复测输入", "link"),
    "doi": ("doi", "doi链接", "doi link"),
    "arxiv": ("arxiv", "arxiv id", "eprint", "arxiv编号"),
    "pdf": ("本地 pdf", "本地pdf", "pdf", "pdf_path", "pdf path", "本地文件"),
    "author": ("author", "authors", "作者", "第一作者"),
    "year": ("year", "年份", "出版年"),
    "volume": ("volume", "卷", "卷号", "vol"),
    "page": ("page", "pages", "first-page", "article-number", "页码", "起始页", "文章号"),
}
REASONS = {"missing": "没有 DOI 或论文入口", "unsupported": "平台或论文路径尚未接入",
           "ambiguous": "同一条出现多个 DOI，请拆分", "index": "索引页尚未匹配论文标识",
           "invalid": "入口格式无法识别", "lookup": "索引查询未完成", "duplicate": "重复条目"}
ROUTES = {"browser": "平台单独复核", "shared": "科大共享", "individual": "独立配置", "public": "公开免费",
          "held": "入口待解决"}


def _field(value):
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value if value is not None else "").strip()


def _columns(record):
    if not isinstance(record, dict):
        return _line(_field(record))
    src = {str(k).strip().casefold(): _field(v) for k, v in record.items()}
    fields = {k: next((src[a] for a in names if src.get(a)), "") for k, names in HEADERS.items()}
    if not fields["arxiv"] and not fields["url"]:
        fields["url"] = src.get("arxiv 链接") or src.get("arxiv链接", "")
    if not any(fields.values()):
        return _line(" ".join(src.values()))
    for key in ("url","doi","title"):
        fields[key] = _links(fields[key])
    return fields


def _links(text):
    """Decode Markdown destinations, never DOI-looking text inside a redirect."""
    has_arrow = bool(ARROW.search(text))
    def expand(m):
        label, target = m.groups()
        if label.lower().startswith("http") or DOI.fullmatch(label) or has_arrow:
            return target
        return label + " " + target
    text = re.sub(r"\\([()._:])", r"\1", text)
    return re.sub(r'\[([^\]]*)\]\((https?://[^\s\[\]]+)\)', expand, text, flags=re.I)


def _corrected(text):
    parts = ARROW.split(text)
    if len(parts) != 2:
        return None
    left, right = (part.strip() for part in parts)
    old = DOI_TOKEN.search(left)
    if old and DOI_TOKEN.fullmatch(right) and not DOI.search(left[:old.start()]):
        return left[:old.start()] + right
    return None


def _line(line):
    line = _links(line.strip())
    match = NUMBER.match(line)
    ref = (match[1] or match[2]) if match else ""
    body = line[match.end():] if match else line
    body = re.sub(r'^(?:[-*•]\s+|\[[^\]]+\]\s*(?=\(\d{4}\)))', '', body)
    citation = re.fullmatch(r"[(（](\d{4})[)）]\s*(.+?)\s+—\s+(.+?)\s+·\s+(.+?)(?:\s+·\s+(.+))?", body)
    if citation:
        return dict(ref=ref, year=citation[1], title=citation[2], author=citation[3],
                    journal=citation[4], text=citation[5] or citation[2])
    title = URL.sub("", _corrected(body) or body)
    title = DOI.sub("", ARXIV.sub("", title)).strip(" \t,.;—–-:|")
    year = re.match(r"^\((\d{4})\)\s+", title)
    if year:
        return dict(ref=ref, year=year[1], title=title[year.end():], text=body)
    return dict(ref=ref, title="" if title.lower() == "doi" else title, text=body)


def _table(matrix):
    rows = iter(matrix)
    names = next(rows, ())
    header = [str(k).strip().casefold() for k in names]
    known = any(k in header for aliases in HEADERS.values() for k in aliases)
    if names and not known:
        yield _line(" ".join(map(_field, names)))
    for row in rows:
        if not any(map(_field, row)):
            continue
        yield _columns(dict(zip(header, row))) if known else _line(" ".join(map(_field, row)))


def _pdf_records(path, prefix=""):
    from .reference_pdf import references
    for number, page, text, dois in references(path):
        record = _line(f"[{number}] {text}")
        record.update(ref=prefix+str(number), reference_page=page, citation=record["title"])
        if dois:
            record["doi"] = " ".join(dois)
            record["embedded"] = True
        yield record


def records(source):
    ext = source.suffix.lower()
    if ext == ".pdf":
        yield from _pdf_records(source)
        return
    if ext == ".xlsx":
        from openpyxl import load_workbook
        book = load_workbook(source, read_only=True, data_only=True)
        try:
            for sheet in book.worksheets:
                if sheet.sheet_state == "visible":
                    yield from _table(sheet.values)
        finally:
            book.close()
        return
    raw = source.read_bytes()
    try:
        text = raw.decode("utf-16" if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else "utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gb18030")
    text = text.strip()
    if ext == ".json" or re.match(r'(?:\[\s*[\{"\]]|\{\s*")', text):
        values = json.loads(text)
        if isinstance(values, dict) and "reference_pdfs" in values:
            base = source.parent.resolve()
            names = values["reference_pdfs"]
            if not isinstance(names, list):
                raise TaskError("reference_pdfs 应为来源 PDF 相对路径列表。")
            for index, name in enumerate(names, 1):
                if (not isinstance(name, str) or name.startswith(("/", "\\")) or ":" in name
                        or not name.lower().endswith(".pdf") or ".." in Path(name).parts or Path(name).is_reserved()
                        or not (base/name).resolve().is_relative_to(base)):
                    raise TaskError("来源 PDF 必须位于清单目录或子目录中。")
                yield from _pdf_records(base/name, f"{index}-")
            return
        if isinstance(values, dict):
            values = values.get("results", values.get("items", [values]))
        if not isinstance(values, list):
            raise TaskError("JSON 应为文献列表。")
        yield from map(_columns, values)
    elif ext in (".csv", ".tsv") or "\t" in text.partition("\n")[0]:
        head = text.partition("\n")[0]
        delim = "\t" if "\t" in head else ";" if head.count(";") > head.count(",") else ","
        yield from _table(csv.reader(io.StringIO(text), delimiter=delim))
    elif ext == ".ris" or text.startswith("TY  -"):
        for block in re.split(r"(?m)^ER\s+-.*$", text):
            fields = dict(re.findall(r"(?m)^(\w\w)\s+-\s*(.+)$", block))
            if fields:
                yield _columns(dict(doi=fields.get("DO"), url=fields.get("UR"), ref=fields.get("ID"),
                                    title=fields.get("TI") or fields.get("T1"), year=fields.get("PY"),
                                    volume=fields.get("VL"), page=fields.get("SP"),
                                    author=next(iter(re.findall(r"(?m)^AU\s+-\s*(.+)$", block)), ""),
                                    journal=fields.get("JO") or fields.get("JF") or fields.get("T2")))
    elif ext == ".bib" or re.match(r"@\w+\s*[{(]", text):
        for b in re.split(r"(?m)^\s*(?=@\w+\s*[{(])", text):
            match = re.match(r"@\w+\s*[{(]\s*([^,]+),", b)
            if match:
                fields = dict(re.findall(r'(\w+)\s*=\s*[{"](.+?)[}"]\s*(?=,|\s*[})]\s*$)', b, re.S))
                yield _columns(dict(fields, ref=match[1]))
    else:
        text = text.replace(r"https\:", "https:").replace(r"\.", ".")
        # A grouped reference export labels each list with the citing paper's DOI.
        # Drop only complete headers immediately before a new numbered list.
        text = re.sub(r"(?m)^.+ et al\. \(\d{4}\)\s*·\s*\d+ 条[^\n]*\n[^\n]+\n"
                      r"[^\n]+·[ \t]+https://doi\.org/10\.\d{4,9}/\S+\s*(?=\[1\] )", "", text)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        numbered = sum(bool(NUMBER.match(line)) for line in lines) > 1
        pending = ""
        for line in lines:
            if (pending and numbered and NUMBER.match(pending) and not NUMBER.match(line)
                    and not re.match(r"[(（]\d{4}[)）]", line)
                    and not URL.search(pending) and not DOI.search(pending)):
                pending += " " + line
                continue
            if pending:
                yield _line(pending)
            pending = line
        if pending:
            yield _line(pending)


def _trim(value):
    value = value.strip().rstrip(".,;:，。；”'\\")
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1]
    return value


def _public(value):
    from .trusted_pdf import lookup
    parts = urlsplit(value)
    if ((parts.query or parts.fragment) and parts.netloc.lower() not in DOI_HOSTS
            and lookup(urlunsplit(("https", parts.netloc, parts.path, "", "")))):
        return ""
    if not parts.hostname or parts.username or parts.password:
        return ""
    if parts.netloc.lower() == "opg.optica.org" and parts.query:
        return optica_url(value) or ""
    return urlunsplit(("https", parts.netloc.lower(), parts.path, "", ""))


def route(value):
    if value.lower().startswith(("https://", "http://")):
        value = _public(value)
    parts = urlsplit(value)
    if parts.netloc in DOI_HOSTS and LEGACY_AAS_DOI.fullmatch(parts.path):
        # Keep the legacy resolver's network operation in the delivery phase.
        return "IOPscience", "https://doi.org"+parts.path
    url = resolve_input(value)
    pub = browser_publisher(url)
    if pub not in BATCH_PUBLISHERS:
        raise ValueError
    return pub, url


def _candidates(record):
    body = record.get("text") or record.get("title", "")
    # An incomplete or chained correction must never fall back to the old DOI.
    for field in (body, record.get("url",""), record.get("doi","")):
        parts = ARROW.split(field)
        if len(parts) > 1 and any(DOI_TOKEN.search(s.strip()) for s in parts[:-1]):
            return [], "ambiguous"
    urls = [_trim(u) for u in URL.findall(record.get("url","") + " " + body)]
    # Don't interpret a DOI inside an arbitrary redirect parameter as an article.
    plain = URL.sub("", body)
    dois = [_trim(v) for v in DOI.findall(record.get("doi","") + " " + plain)]
    for url in urls:
        if re.match(r"(?i)^https?://(?:dx\.)?doi\.org/", url):
            dois.append(url.split("/", 3)[-1].split("?")[0].split("#")[0])
    if len({d.casefold() for d in dois}) > 1:
        return [], "ambiguous"
    if dois:
        from .trusted_pdf import lookup
        for url in urls:
            try:
                trusted = lookup(url)
            except ValueError:
                continue
            if trusted and trusted.doi != dois[0].casefold():
                # Do not let an unrelated direct file replace an explicit DOI.
                return [], "ambiguous"
    values = ["https://doi.org/"+d for d in dois] + urls
    for val in [record.get("arxiv", ""), record.get("url",""), plain.strip(), *ARXIV.findall(plain)]:
        if ARXIV_ID.fullmatch(val):
            values.append(val)
    if not values:
        values.extend("https://doi.org/"+_trim(d) for d in DOI.findall(record.get("url","")))
    return values, ("unsupported" if values else "missing")


def _key(url):
    path = unquote(urlsplit(url).path)
    doi = DOI.search(path)
    if doi:
        return doi[0].casefold()
    return url.casefold()


def _title_key(value):
    """Ignore formatting, but keep numbers, formulas and version-specific words."""
    title = unicodedata.normalize("NFC", value).casefold()
    title = re.sub(r"[‐‑‒–—]", "-", title)
    title = " ".join(title.split()).strip(" .。:：,，;；-")
    if not any(c.isalnum() for c in title) or ARXIV_ID.fullmatch(title):
        return ""
    return title


def _classify_entries(entries):
    """Decide only after seeing all titles, including those after a bare DOI."""
    counts = Counter()
    for group in entries.values():
        titles = {}
        for row in group:
            key = _title_key(row["title"])
            if key:
                titles.setdefault(key, row["index"])
        if len(titles) > 1:
            # A mistaken identifier can be on either row.
            first, second = list(titles)[:2]
            for row in group:
                peer = second if _title_key(row["title"]) == first else first
                row.update(status="held", route="held", publisher="入口待解决",
                           code="identifier_conflict", conflict_with=titles[peer])
            continue
        primary = group[0]
        primary.update(status="pending", part=1)
        counts[primary["publisher"]] += 1
        for row in group[1:]:
            row.update(status="duplicate", duplicate_of=primary["index"], code="duplicate")
    return counts


def _read(path, fallback):
    try:
        return json.loads(path.read_text("utf-8-sig"))
    except (ValueError, OSError):
        return fallback


def local_catalog(downloads):
    """Reuse exact public identifiers, never title similarity or article numbering alone."""
    catalog = {}
    for index in downloads.glob("*/input.json"):
        root = index.parent
        inputs = _read(index, [])
        if not isinstance(inputs, list):
            continue
        known = {r["ref"]:r for r in inputs if isinstance(r, dict) and
                 isinstance(r.get("url"), str) and re.fullmatch(r"[\w.-]+", str(r.get("ref","")))}
        verified = _read(root/"verified.json", {})
        for path in root.glob("*/multi-results.json"):
            data = _read(path, {})
            if not isinstance(data,dict):
                continue
            for r in data.get("results", []):
                ref = r.get("ref")
                if ref not in known:
                    continue
                src = known[ref]
                key = src["url"].casefold()
                if key == r["url"].casefold():
                    catalog[key] = r
                elif ("semanticscholar.org/paper/" in key and r.get("status") == "ok" and
                      isinstance(verified,dict) and verified.get(ref,{}).get("match") is True and
                      src.get("title") and src["title"] == r.get("title")):
                    catalog[key] = r
    return catalog


def _assign(row, pub, url):
    row.update(url=url, publisher=pub, route="public" if pub in PUBLIC else
               "browser" if pub in BROWSER_ONLY else "shared" if pub in SHAREABLE else "individual")


def _complete(rows, inputs, directory, downloads, online):
    from .trusted_pdf import thesis_record
    from .identifiers import (Evidence, TitleLookup, bibliography_query, history_evidence, history_index,
                              normalized, pdf_evidence, searchable)

    missing = [(row, rec) for row, rec in zip(rows, inputs)
               if row.get("code") in {"missing", "index", "lookup"}
               and not rec.get("doi") and not rec.get("arxiv")
               and (not rec.get("url") or row.get("code") != "missing")
               and (searchable(rec.get("title", "")) or (not rec.get("title") and bibliography_query(rec)))]
    history = history_index(downloads, {normalized(r["title"]) for r, _ in missing})
    lookup = TitleLookup() if online else None
    versions = set()
    for row, rec in missing:
        has_title = bool(row["title"])
        evidence = pdf_evidence(directory, rec) if has_title else None
        if has_title and not evidence and (thesis := thesis_record(rec)):
            evidence = Evidence(thesis, "MIT DSpace")
        if has_title and not evidence:
            evidence = history_evidence(history[normalized(row["title"])], rec)
        if not evidence and lookup and not rec.get("unparsed_citation"):
            evidence = lookup.search(rec, citation="" if has_title else bibliography_query(rec))
        if not evidence:
            continue
        row["identifier_source"] = evidence.source
        if evidence.review:
            row.update(identifier_reason=evidence.review, candidate_url=evidence.url)
            continue
        if row.get("url"):
            row["index_url"] = row["url"]
            row["original_url"] = row["url"]
        try:
            pub, url = route(evidence.url)
        except (ValueError, TaskError, UnicodeError):
            if evidence.url.startswith("https://doi.org/"):
                row.update(url=evidence.url, code="unsupported")
            else:
                row["identifier_reason"] = "历史入口未通过平台检查"
            continue
        _assign(row, pub, url)
        row.pop("code", None)
        row["match"] = "自动补全 · " + evidence.source
        if pub == "arXiv":
            versions.add(re.sub(r"v\d+$", "", url))

    # An arXiv bibliography may carry the later proceedings DOI. Keep it for
    # attribution, and only use a verified arXiv edition for an explicit arXiv row.
    from .arxiv import bibliography_version
    for row, rec in zip(rows, inputs):
        if row.get("code") != "unsupported":
            continue
        replacement = bibliography_version(rec, row["url"], directory)
        if replacement:
            pub, url = route(replacement.url)
            row.update(original_url=row["url"], identifier_source=replacement.source,
                       match="自动补全 · " + replacement.source)
            row.pop("code")
            _assign(row, pub, url)
            versions.add(re.sub(r"v\d+$", "", url))

    # A new versioned record can share its base ID with a different title.
    # Only pin an unversioned sibling when its own PDF independently confirms it.
    for row, rec in zip(rows, inputs):
        if row["url"] not in versions or row.get("identifier_source") or not rec.get("title"):
            continue
        evidence = pdf_evidence(directory, rec)
        if (evidence and not evidence.review
                and re.fullmatch(re.escape(row["url"]) + r"v\d+", evidence.url)):
            row.update(original_url=row["url"], url=evidence.url, identifier_source=evidence.source,
                       match="自动补全 · arXiv 版本")


def _reference_fields(record):
    from .identifiers import citation_fields, searchable, volume_fields
    title = record.get("title", "")
    if not searchable(title) or any(record.get(k) for k in ("author", "year", "journal", "volume", "page")):
        return
    fields = citation_fields(title)
    if fields.get("title") and searchable(fields["title"]):
        record.update(fields, citation=title)
    elif volume := volume_fields(title):
        record.update(volume, title="", citation=title)
    elif fields or record.get("reference_page"):
        record["unparsed_citation"] = True


def plan(source, *, catalog=None, progress=None, lookup=False, downloads=None, lookup_titles=False):
    from zipfile import BadZipFile
    from xml.etree.ElementTree import ParseError
    try:
        inputs = list(records(source))
    except (BadZipFile, ParseError, csv.Error, KeyError, ValueError) as exc:
        raise TaskError("无法解析文献清单，请检查文件格式。") from exc
    if not inputs:
        raise TaskError("清单里没有文献条目。")
    entries, rows = defaultdict(list), []
    catalog = catalog or {}
    if lookup:
        _lookup_indexes(inputs, catalog)
    for i, record in enumerate(inputs, 1):
        if progress:
            progress(i, len(inputs))
        corrected_entry = False
        for field in ("text", "url", "doi", "title"):
            if field == "title" and record.get("text"):
                continue
            corrected = _corrected(record.get(field,""))
            if corrected:
                record[field] = corrected
                corrected_entry = True
        candidates, reason = _candidates(record)
        if not candidates or record.get("reference_page"):
            _reference_fields(record)
        row = dict(index=i, ref=(record.get("ref") or str(i))[:64],
                   title=record.get("title","")[:600], journal=record.get("journal","")[:200],
                   status="held", route="held", publisher="入口待解决", url="")
        for key in ("reference_page", "citation", "volume", "page", "author", "year"):
            if record.get(key):
                row[key] = record[key][:600] if isinstance(record[key], str) else record[key]
        if record.get("embedded"):
            row["identifier_source"] = "PDF · 参考文献内嵌 DOI"
        rows.append(row)
        if corrected_entry:
            row["match"] = "采用箭头后的 DOI"
        for value in candidates:
            try:
                public = _public(value) if value.lower().startswith("http") else value
                if not public:
                    continue
                if not row["url"]:
                    row["url"] = public
                meta = catalog.get(public.casefold(), {})
                if _index_id(public):
                    reason = "index"
                    if not meta.get("url"):
                        reason = meta.get("reason", reason)
                        continue
                    row["index_url"] = public
                    value = meta["url"]
                pub, url = route(value)
            except (ValueError, TaskError, UnicodeError):
                continue
            for key in ("title","journal"):
                if not row[key] and meta.get(key):
                    row[key] = meta[key]
            if row.get("index_url"):
                row["match"] = meta.get("match_source", "历史核验")
            _assign(row, pub, url)
            if pub == "IOPscience" and LEGACY_AAS_DOI.fullmatch(urlsplit(url).path):
                row["match"] = "旧版 DOI，执行时核对出版平台"
            break
        else:
            row["code"] = reason
            if reason == "ambiguous":
                if record.get("embedded"):
                    row["identifier_reason"] = "同一条引文包含多个 DOI，请核对"
                body = " ".join(record.get(k,"") for k in ("doi","url","text","title"))
                row["url"] = " · ".join(dict.fromkeys(_trim(d.split("?")[0]) for d in DOI.findall(body)))[:600]
    _complete(rows, inputs, source.parent, downloads, lookup_titles)
    for row in rows:
        if row["route"] != "held":
            entries[_key(row["url"])].append(row)
    counts = _classify_entries(entries)
    return dict(version=2, name=source.stem, created=datetime.now(timezone.utc).isoformat(),
                total=len(rows), executable=sum(counts.values()), platforms=len(counts),
                parts=len(counts), results=rows,
                completed_identifiers=sum(bool(r.get("identifier_source") and not r.get("identifier_reason"))
                                          for r in rows),
                identifier_reviews=sum(bool(r.get("identifier_reason")) for r in rows))


def _index_id(url):
    m = re.fullmatch(r"https://(?:www\.)?semanticscholar\.org/paper/(?:[^/]+/)?([a-f0-9]{40})/?", url, re.I)
    return m[1].lower() if m else None


def _lookup_indexes(inputs, catalog):
    """Explicit opt-in. Send only public paper IDs to the fixed metadata service."""
    from urllib.request import Request, urlopen
    from time import sleep
    keys = {}
    for r in inputs:
        for u in _candidates(r)[0]:
            try:
                key = _public(u).casefold()
            except ValueError:
                continue
            if key not in catalog and (identifier := _index_id(key)):
                keys.setdefault(identifier, []).append(key)
                catalog[key] = {"reason":"lookup"}
    for start in range(0, len(keys), 100):
        if start:
            sleep(1)
        ids = list(keys)[start:start+100]
        request = Request("https://api.semanticscholar.org/graph/v1/paper/batch?fields=title,venue,externalIds",
                          data=json.dumps({"ids":ids}).encode(), headers={"Content-Type":"application/json"})
        try:
            with urlopen(request, timeout=12) as response:
                results = json.load(response)
        except (OSError, ValueError):
            break
        if not isinstance(results, list):
            break
        for paper in results:
            if not isinstance(paper, dict) or paper.get("paperId") not in ids:
                continue
            ext = paper.get("externalIds") or {}
            if not isinstance(ext, dict):
                continue
            doi, arxiv = _field(ext.get("DOI")), _field(ext.get("ArXiv"))
            url = ("https://doi.org/"+doi if DOI.fullmatch(doi) else
                   "https://arxiv.org/abs/"+arxiv if ARXIV_ID.fullmatch(arxiv) else "")
            for key in keys[paper["paperId"]]:
                catalog[key] = dict(url=url, title=_field(paper.get("title"))[:600],
                                    journal=_field(paper.get("venue"))[:200], match_source="索引匹配")
