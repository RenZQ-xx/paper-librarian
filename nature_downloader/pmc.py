import json
import logging
import re
import unicodedata
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import urlopen
from xml.etree import ElementTree

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .downloader import save_pdf
from .resolver import DOI_HOSTS, TaskError, oxford_article_id
from .validator import validate_pdf

log = logging.getLogger(__name__)
SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
ARCHIVE = "https://pmc-oa-opendata.s3.amazonaws.com/"
OXFORD_DOI = re.compile(r"10\.1093/[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*", re.IGNORECASE)
PMCID = re.compile(r"PMC[1-9][0-9]*")
OPEN_LICENSES = {"CC0", "CC BY", "CC BY-SA", "CC BY-ND", "CC BY-NC", "CC BY-NC-SA", "CC BY-NC-ND"}


def _explicit_doi(url: str) -> str | None:
    parts = urlsplit(url)
    path = unquote(parts.path).strip("/").casefold()
    if parts.netloc.lower() in DOI_HOSTS and OXFORD_DOI.fullmatch(path):
        return path
    if oxford_article_id(url) is not None and "/doi/" in path:
        doi, _, _ = path.split("/doi/", 1)[1].rpartition("/")
        if OXFORD_DOI.fullmatch(doi):
            return doi
    return None


def _read(url: str) -> bytes:
    with urlopen(url, timeout=12) as response:
        return response.read()


def _find_pmcid(doi: str) -> str | None:
    query = urlencode({"query": f'DOI:"{doi}" AND IN_PMC:y', "format": "json"})
    results = json.loads(_read(f"{SEARCH}?{query}"))["resultList"]["result"]
    ids = {
        entry["pmcid"] for entry in results
        if entry.get("doi", "").casefold() == doi and PMCID.fullmatch(entry.get("pmcid", ""))
    }
    if len(ids) == 1:
        return ids.pop()
    return None


def _latest_version(pmcid: str) -> str | None:
    query = urlencode({"list-type": "2", "prefix": f"{pmcid}.", "delimiter": "/"})
    listing = ElementTree.fromstring(_read(f"{ARCHIVE}?{query}"))
    pattern = re.compile(rf"{pmcid}\.([1-9][0-9]*)/")
    versions = [int(match[1]) for node in listing.findall(".//{*}CommonPrefixes/{*}Prefix")
                if (match := pattern.fullmatch(node.text or ""))]
    if versions:
        return f"{pmcid}.{max(versions)}"
    return None


def _compact(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _published_entry(pmcid: str, doi: str) -> tuple[str, str] | None:
    version = _latest_version(pmcid)
    if version is None:
        return None
    key = f"{version}/{version}"
    record = json.loads(_read(f"{ARCHIVE}{key}.json"))
    title = _compact(record.get("title") or "")
    pdf = urlsplit(record.get("pdf_url") or "")
    if (
        record.get("pmcid") != pmcid
        or (record.get("doi") or "").casefold() != doi
        or record.get("is_manuscript") is not False
        or record.get("is_retracted") is not False
        or record.get("license_code") not in OPEN_LICENSES
        or not title
        or (pdf.scheme, pdf.netloc, pdf.path) != ("s3", "pmc-oa-opendata", f"/{key}.pdf")
    ):
        return None
    return f"{ARCHIVE}{key}.pdf", title


def _published_pdf(pmcid: str, doi: str) -> bytes | None:
    entry = _published_entry(pmcid, doi)
    if not entry:
        return None
    location, title = entry
    data = _read(location)
    validate_pdf(data)
    first = PdfReader(BytesIO(data), strict=True).pages[0]
    text = _compact(first.extract_text() or "")
    if _compact(doi) in text and title in text:
        return data
    return None


def open_entry(doi: str) -> tuple[str, str, str] | None:
    """Preflight only. Check publication status and license without fetching a PDF."""
    try:
        pmcid = _find_pmcid(doi)
        entry = _published_entry(pmcid, doi) if pmcid else None
        if entry:
            return f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/", *entry
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ElementTree.ParseError):
        log.info("档案｜PubMed Central 元数据暂不可用。")
    return None


def download_open_archive(url: str, output_dir: Path) -> tuple[Path, str] | None:
    doi = _explicit_doi(url)
    if doi is None:
        return None
    try:
        pmcid = _find_pmcid(doi)
        if pmcid is None:
            return None
        data = _published_pdf(pmcid, doi)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ElementTree.ParseError, PyPdfError, TaskError):
        log.info("档案｜未能从 PubMed Central 取得已校验的公开正式版。")
        return None
    if data is None:
        return None
    log.info("档案｜从美国国家医学图书馆的 PubMed Central 取得开放获取正式版 %s。", pmcid)
    return save_pdf(data, output_dir, f"pmc-{pmcid}"), f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
