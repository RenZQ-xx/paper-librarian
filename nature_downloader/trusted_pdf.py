"""Curated public documents and versioned, licensed PMC Open Access objects."""
from dataclasses import dataclass, replace
from hashlib import md5, sha256
from io import BytesIO
import re
import unicodedata
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


PUBLISHER = "Trusted PDF"


@dataclass(frozen=True)
class Document:
    key: str
    source: str
    url: str
    digest: str
    title: str
    pages: int
    doi: str = ""
    aliases: tuple[str, ...] = ()
    printed_doi: bool = True

    @property
    def canonical(self):
        # Keep explicit archive links usable once a publisher gets a native route.
        if self.doi.startswith("10.3390/"):
            return self.url
        return "https://doi.org/" + self.doi if self.doi else self.url

    def verify(self, data):
        from .resolver import TaskError
        from pypdf import PdfReader

        if not data.startswith(b"%PDF-") or (self.digest and sha256(data).hexdigest() != self.digest):
            raise TaskError("可信入口文件与已核验版本不符，未保存。")
        try:
            reader = PdfReader(BytesIO(data), strict=True)
            count = len(reader.pages)
            front = reader.pages[0].extract_text()
        except Exception:
            raise TaskError("无法核对可信 PDF 的首页。") from None
        if (self.pages and count != self.pages) or _text(self.title) not in _text(front[:1500]):
            raise TaskError("可信 PDF 题名或页数不符。")
        if self.doi and self.printed_doi and not re.search(
                r"(?<!\w)" + re.escape(self.doi) + r"(?![\w/-])", front, re.I):
            raise TaskError("可信 PDF 首页未确认请求的 DOI。")


def _text(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"\s+", "", re.sub(r"[‐‑‒–—]", "-", value))


MIT_THESIS = Document(
    "mit-1721.1-38960", "MIT DSpace",
    "https://dspace.mit.edu/bitstreams/93cfb26a-8a74-4eb8-973f-c83bb99fb039/download",
    "85c35d249132840b3ca87d3bf52f7e3bca01dcd526fffcd0ebbdcd4bcf35fefd",
    "Adaptive Protocols for the Quantum Depolarizing Channel", 85,
    aliases=("https://dspace.mit.edu/entities/publication/76e32bcc-9d7b-45f7-bd9c-a4aaa4b49de5",
             "https://hdl.handle.net/1721.1/38960", "https://dspace.mit.edu/handle/1721.1/38960"),
)


# Public archive records, never signed links. A changed object needs fresh review.
DOCUMENTS = (
    Document(
        "csrn-2025-a53", "ZČU",
        "https://naos-be.zcu.cz/server/api/core/bitstreams/c7b80a28-c2f6-470e-8471-138bf123ef3c/content",
        "9c8255042be21e43fcc928519d914a95cfbdef44d805cf7dc801e92860633040",
        "Adaptive Entanglement Purification for Real-Time Quantum Noise Mitigation in Fiber-Optic Qubit Channels",
        10, "10.24132/csrn.2025-a53",
        ("https://wscg.zcu.cz/QC-2025/papers-CSRN/A53.pdf", "https://hdl.handle.net/11025/62931"),
    ),
    Document(
        "sbccq-2026-23032", "SBC OpenLib",
        "https://sol.sbc.org.br/index.php/sbccq/article/download/43261/43027",
        "cd8fab1064ae353a03176178a26939141bafea65448c22a7f136236938ee507e",
        "Estratégia de Purificação de Links Virtuais para Redes de Entrelaçamento Quânticas",
        12, "10.5753/sbccq.2026.23032",
        ("https://sol.sbc.org.br/index.php/sbccq/article/view/43261",), printed_doi=False,
    ),
    Document(
        "pmc10303354-1", "PubMed Central",
        "https://pmc-oa-opendata.s3.amazonaws.com/PMC10303354.1/PMC10303354.1.pdf",
        "29ff315cd99a6959367fce38c8b82762fd9fcbf2c2cab766d5410ba2cbca089e",
        "Optimal High-Dimensional Entanglement Concentration for Pure Bipartite Systems",
        18, "10.3390/mi14061207", ("https://pmc.ncbi.nlm.nih.gov/articles/PMC10303354/",),
    ),
    MIT_THESIS,
)


def legacy_archive(url):
    """Old Trusted PDF jobs stored the DOI instead of the versioned PMC URL."""
    return next((doc.url for doc in DOCUMENTS if doc.doi.startswith("10.3390/")
                 and url.casefold() == "https://doi.org/" + doc.doi), None)


def lookup(url):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or parts.query or parts.fragment:
        return None
    public = "https://" + parts.netloc.lower() + parts.path
    for doc in DOCUMENTS:
        if public in (doc.url, *doc.aliases) or (doc.doi and public.casefold() == doc.canonical):
            return doc
    if match := PMC_PATH.fullmatch(public):
        return Document(match[1].lower() + "-" + match[2], "PubMed Central", public, "", "", 0)


PMC_PATH = re.compile(r"https://pmc-oa-opendata\.s3\.amazonaws\.com/"
                      r"(PMC[1-9]\d{0,11})\.([1-9]\d{0,4})/\1\.\2\.pdf")


def thesis_record(record):
    # A thesis can have no DOI. Match all three fields before using a registered handle.
    if (record.get("year") == "2007" and record.get("journal", "").split(" (")[0].casefold() == "dspace@mit"
            and _text(record["title"]) == _text(MIT_THESIS.title)):
        return MIT_THESIS.aliases[0]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _archive_bytes(doc):
    """Fetch a public repository object without browser cookies or redirects."""
    from .browser import check_status
    from .resolver import TaskError
    from http.client import HTTPException

    try:
        with build_opener(_NoRedirect()).open(doc.url, timeout=30) as response:
            if response.status != 200:
                raise TaskError("可信档案未返回完整文件。")
            return response.read(32 * 1024 * 1024 + 1)
    except HTTPError as exc:
        with exc:
            check_status(exc.code, "下载可信档案", response_host=urlsplit(doc.url).hostname,
                         retry_after=exc.headers.get("Retry-After"))
            raise TaskError("可信档案出现未登记的重定向。") from None
    except (HTTPException, OSError):
        raise TaskError("可信档案暂时无法连接或传输不完整。") from None


def _pmc_info(page, doc):
    """Resolve a versioned object only through its own official metadata."""
    from .browser import check_status
    from .network import network_error
    from .pmc import OPEN_LICENSES
    from .resolver import TaskError
    from playwright.sync_api import Error

    match = PMC_PATH.fullmatch(doc.url)
    record, number = match.groups()
    try:
        response = page.context.request.get(doc.url[:-4] + ".json", max_redirects=0, timeout=20000)
        try:
            check_status(response.status, "核对公开档案", response_host=urlsplit(doc.url).hostname,
                         retry_after=response.headers.get("retry-after"))
            if response.status != 200:
                raise TaskError("未取得对应版本的公开档案元数据。")
            item = response.json()
        finally:
            response.dispose()
    except Error as exc:
        raise network_error(exc) from None
    except ValueError:
        raise TaskError("公开档案元数据格式无效。") from None
    if not isinstance(item, dict):
        raise TaskError("公开档案未提供有效记录。")
    doi = str(item.get("doi") or "").casefold()
    title = item.get("title")
    version = f"{record}.{number}"
    expected = f"s3://pmc-oa-opendata/{version}/{version}.pdf"
    if (item.get("pmcid") != record or item.get("version") != int(number)
            or item.get("is_pmc_openaccess") is not True or item.get("is_manuscript") is not False
            or item.get("is_retracted") is not False or str(item.get("license_code")) not in OPEN_LICENSES
            or not isinstance(title, str) or not title.strip()
            or not re.fullmatch(r"10\.\d{4,9}/[-._;()/:a-z0-9]+", doi)
            or (doc.doi and doc.doi != doi)):
        raise TaskError("公开档案未确认该 DOI 的开放授权正式版。")
    checksum = re.fullmatch(re.escape(expected) + r"\?md5=([a-f0-9]{32})", str(item.get("pdf_url")))
    if not checksum:
        raise TaskError("公开档案的版本路径或文件校验值不匹配。")
    return replace(doc, title=title, doi=doi), checksum[1]


def _local_thesis(doc):
    """An optional, user-local copy of the checksum-pinned thesis, never a path from a CSV."""
    from .paths import USER_HOME
    path = USER_HOME / "data" / "trusted-pdf" / (doc.key + ".pdf")
    try:
        if not path.is_file() or path.stat().st_size > 32 * 1024**2:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    return data if sha256(data).hexdigest() == doc.digest else None


def _mit_thesis(page, doc, timeout, metrics):
    from .browser import check_status
    from .pdf_viewer import read_native_pdf_download
    from .resolver import TaskError

    record = doc.aliases[0]
    response = page.goto(record, wait_until="domcontentloaded", timeout=45000)
    if response is None or page.url != record:
        raise TaskError("MIT DSpace 学位论文记录未确认。")
    check_status(response.status, "打开 MIT DSpace 记录")
    link = page.locator(f'a[href="{doc.url}"], a[href="{urlsplit(doc.url).path}"]').filter(visible=True)
    if link.count() != 1 or _text(doc.title) not in _text(page.locator("h1").first.inner_text(timeout=5000)):
        raise TaskError("MIT DSpace 的题名或公开下载入口与登记不符。")

    def matches(url):
        # MIT issues a temporary signed redirect. Never cache or log that URL.
        target = urlsplit(url)
        return url == doc.url or (
            target.scheme == "https" and re.fullmatch(r"cf[0-9]{3}\.cdn\.4science\.cloud", target.netloc)
            and target.path == "/4s-assetstore-prod--mit--dspace/1978560027583840694249528852828924262")

    return read_native_pdf_download(
        page, link, doc.source, matches_pdf=matches, matches_delivery=lambda u: u == doc.url,
        verification_timeout=timeout, metrics=metrics, use_keyboard=False, timeout_ms=45000)


def deliver(page, url, output_dir, expected_doi, metrics, check_only, on_ready, *, verification_timeout=None):
    from .downloader import request_pdf, save_pdf
    from .resolver import TaskError

    doc = lookup(url)
    checksum = None
    if doc and PMC_PATH.fullmatch(doc.url):
        doc, checksum = _pmc_info(page, doc)
    if not doc or (expected_doi and expected_doi.casefold() != doc.doi):
        raise TaskError("未登记的 PDF 入口或请求 DOI 与登记不符。")
    if metrics is not None:
        metrics.update(article_url=url, access_kind="open", source=doc.source,
                       source_url=doc.url, version="published")
        if doc.doi:
            metrics["article_doi"] = doc.doi
    if check_only:
        return None
    if on_ready:
        on_ready()
    if doc == MIT_THESIS:
        data = _local_thesis(doc)
        if data is None:
            data = _mit_thesis(page, doc, verification_timeout, metrics)
        elif metrics is not None:
            metrics.update(source="MIT DSpace (verified local copy)")
    elif urlsplit(doc.url).hostname == "naos-be.zcu.cz":
        from .archive_io import archive_request
        data = archive_request(page, _archive_bytes, doc)
    else:
        data = request_pdf(page, doc.url, metrics=metrics, max_redirects=0)
    if checksum and md5(data, usedforsecurity=False).hexdigest() != checksum:
        raise TaskError("PDF 与官方档案校验值不一致。")
    doc.verify(data)
    return save_pdf(data, output_dir, doc.key, metrics=metrics)
