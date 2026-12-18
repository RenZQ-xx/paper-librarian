"""Read a local paper's bibliography without fetching or following any PDF links."""
from collections import defaultdict
from dataclasses import dataclass
import re
import shutil
import subprocess
import unicodedata
from urllib.parse import quote, unquote, urlsplit

from defusedxml.ElementTree import fromstring
from pypdf import PdfReader

from .resolver import TaskError


@dataclass(frozen=True)
class Line:
    page: int
    x: float
    y: float
    right: float
    height: float
    text: str


_HEADING = re.compile(r"(?:\d+\.?\s+)?(?:references|bibliography|literature cited|参考文献)[:：]?", re.I)
_END = re.compile(r"^(?:publisher['’]s note|authors and affiliations|acknowledg(?:e)?ments|"
                  r"author biographies|appendix(?: [A-Z])?$|supplementary information)", re.I)
_MARKERS = (re.compile(r"^\[(\d{1,4})\]\s*"), re.compile(r"^(\d{1,4})[.)]\s+"),
            re.compile(r"^(\d{1,4})\s+(?=[^\W\d_])"))


def _lines(page, n):
    """Restore column order and reunite numbers/superscripts with their line."""
    w, h = float(page.get("width")), float(page.get("height"))
    parts = []
    for line in page.findall(".//{*}line"):
        x, y, r, b = (float(line.get(k)) for k in ("xMin", "yMin", "xMax", "yMax"))
        if y < .06*h or y > .948*h or x > .96*w:
            continue
        text = " ".join(word.text or "" for word in line).strip()
        text = re.sub(r"[ﬀ-ﬆ]", lambda m: unicodedata.normalize("NFKC", m[0]), text)
        if text and not (y > .92*h and re.fullmatch(r"\d+(?: \d+)?", text)):
            parts.append((x, y, r, b, text.replace("\u200b", "")))
    two = (any(x > .5*w for x, *_ in parts)
           and sum(x < .47*w and r > .53*w for x, _, r, *_ in parts) < 3)
    groups = []
    for x, y, r, b, text in sorted(parts, key=lambda v: (two and v[0] > w/2, v[1])):
        col = int(two and x > w/2)
        if not groups or col != groups[-1][0] or y - groups[-1][1] > 3.8:
            groups.append((col, y, []))
        groups[-1][2].append((x, r, b, text))
    for _, y, group in groups:
        yield Line(n, min(group)[0], y, max(v[1] for v in group),
                   max(v[2] for v in group)-y, " ".join(v[-1] for v in sorted(group)))


def _doi_links(page):
    """Only exact DOI resolver URIs. Rectangles use bottom-left PDF coordinates."""
    if page.rotation:
        return
    for obj in page.annotations or ():
        try:
            link = obj.get_object()
            action = link["/A"]
            if link["/Subtype"] != "/Link" or action["/S"] != "/URI":
                continue
            url = urlsplit(str(action["/URI"]))
            if url.scheme not in ("http", "https") or url.netloc.lower() not in ("doi.org", "dx.doi.org"):
                continue
            doi = unquote(url.path[1:]).lower()
            if not re.fullmatch(r"10\.\d{4,9}/[-._;()/:a-z0-9<>]+", doi):
                continue
            doi = quote(doi, safe="/;():")
            x, y, r, b = map(float, link["/Rect"])
            left, top = float(page.mediabox.left), float(page.mediabox.top)
            yield doi, min(x, r)-left, max(x, r)-left, top-max(y, b), top-min(y, b)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue


def _join(lines, words=()):
    text = ""
    for line in lines:
        if text.endswith("\xad"):
            text = text[:-1]
        elif text.endswith("-") and line:
            left = re.search(r"([a-zA-Z]+)-$", text)
            right = re.match(r"[a-z]+", line)
            if left and right and (left[1]+right[0]).lower() in words:
                text = text[:-1]
        elif text and not text.endswith("-"):
            text += " "
        text += line
    return unicodedata.normalize("NFC", text.strip())


def _section(lines):
    headings = [i for i, line in enumerate(lines) if _HEADING.fullmatch(line.text)]
    if headings:
        start = headings[-1]+1
        if start < len(lines):
            marker = next((m for m in _MARKERS if m.match(lines[start].text)), None)
            return start, marker
    # Some journals start references directly after acknowledgments.
    # Require a sequence with publication years, not an arbitrary numbered list.
    for i in range(len(lines)-1, -1, -1):
        for marker in _MARKERS:
            first = marker.match(lines[i].text)
            if not first or first[1] != "1":
                continue
            sample = lines[i:i+40]
            numbers = [int(m[1]) for line in sample if (m := marker.match(line.text))]
            years = sum(bool(re.search(r"\b(?:18|19|20)\d\d\b", v.text)) for v in sample)
            if numbers[:3] == [1, 2, 3] and years >= 3:
                return i, marker
    raise TaskError("未找到可识别的参考文献区，请提供带文本层的 PDF 或单独导出引文清单。")


def _entries(lines):
    start, marker = _section(lines)
    margin = lines[start].x
    entries = []
    for line in lines[start:]:
        if _END.match(line.text):
            break
        text = line.text
        if marker:
            match = marker.match(text)
            if match:
                number = int(match[1])
                if number != len(entries)+1:
                    raise TaskError(f"PDF 第 {line.page} 页引文编号不连续，请核对第 {len(entries)+1} 条。")
                entries.append(([], []))
                text = text[match.end():]
        elif abs(line.x-margin) < 3:
            entries.append(([], []))
        if entries:
            entries[-1][0].append(text)
            entries[-1][1].append(line)
    if not marker and (not entries or not all(re.search(r"\((?:18|19|20)\d\d[a-z]?\)", _join(parts))
                                               for parts, _ in entries)):
        raise TaskError("无法按缩进可靠区分未编号的引文，请核对原文或导出参考文献清单。")
    return entries


def _attach(entries, pdf):
    by_page = defaultdict(list)
    for index, (_, lines) in enumerate(entries):
        for line in lines:
            by_page[line.page].append((index, line))
    links = defaultdict(set)
    for page, rows in by_page.items():
        for doi, x, r, top, bottom in _doi_links(pdf.pages[page-1]):
            hits = {i for i, line in rows if x < line.right and r > line.x
                    and top-0.5 <= line.y+line.height/2 <= bottom+0.5}
            if len(hits) == 1:
                links[hits.pop()].add(doi)
    return links


def references(path):
    """Yield (original index, first page, citation, embedded DOIs)."""
    tool = shutil.which("pdftotext")
    if not tool:
        raise TaskError("请安装 Poppler 并将 pdftotext 加入 PATH，或导入已提取的引文清单。")
    try:
        if path.stat().st_size > 128 * 1024**2:
            raise TaskError("参考文献来源 PDF 超过 128 MiB，请拆分后导入。")
        with path.open("rb") as stream:
            proc = subprocess.run([tool, "-bbox-layout", "-enc", "UTF-8", "-", "-"],
                                  stdin=stream, capture_output=True, timeout=90,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
            root = fromstring(re.sub(rb"[\x00-\x08\x0b-\x1f]", b"", proc.stdout))
            lines = [line for n, page in enumerate(root.findall(".//{*}page"), 1) for line in _lines(page, n)]
            entries = _entries(lines)
            stream.seek(0)
            links = _attach(entries, PdfReader(stream))
    except TaskError:
        raise
    except Exception as exc:
        raise TaskError("无法读取参考文献 PDF，请检查文件、文本层及 pdftotext 是否可用。") from exc
    # Rejoin hard hyphens only if the document itself attests the unbroken word.
    words = set(re.findall(r"[a-z]{4,}", " ".join(line.text for line in lines).lower()))
    for i, (parts, group) in enumerate(entries):
        yield i+1, group[0].page, _join(parts, words), sorted(links[i])
