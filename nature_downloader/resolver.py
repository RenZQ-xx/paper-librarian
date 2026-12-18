import re
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import trusted_pdf


class TaskError(Exception):
    """A failure that can be displayed without exposing authentication URLs."""

    code = "download_failed"


class UnsupportedArticle(TaskError):
    code = "unsupported_url"


NATURE_HOSTS = {"nature.com", "www.nature.com"}
SCIENCE_HOSTS = {"science.org", "www.science.org"}
SCIENCEDIRECT_HOSTS = {"sciencedirect.com", "www.sciencedirect.com"}
PNAS_HOSTS = {"pnas.org", "www.pnas.org"}
OPTICA_HOSTS = {"opg.optica.org"}
WILEY_HOSTS = {"onlinelibrary.wiley.com", "www.onlinelibrary.wiley.com", "advanced.onlinelibrary.wiley.com"}
OXFORD_HOSTS = {"academic.oup.com"}
IEEE_HOSTS = {"ieeexplore.ieee.org"}
ACM_HOSTS = {"dl.acm.org"}
QUANTUM_HOSTS = {"quantum-journal.org", "www.quantum-journal.org"}
QIC_HOSTS = {"reference-global.com", "reference-global.com:443", "sciendo.com"}
OPTICS_JOURNAL_HOSTS = {"opticsjournal.net", "www.opticsjournal.net", "researching.cn", "www.researching.cn"}
IOP_HOSTS = {"iopscience.iop.org"}
AIP_HOSTS = {"pubs.aip.org"}
APS_HOSTS = {"journals.aps.org"}
SPRINGER_HOSTS = {"link.springer.com"}
DOI_HOSTS = {"doi.org", "dx.doi.org"}
ARXIV_HOSTS = {"arxiv.org", "www.arxiv.org"}
ARXIV_ID = re.compile(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9-]*(?:\.[A-Z]{2})?/[0-9]{7})(?:v[1-9][0-9]*)?")
ARXIV_VERSION = re.compile(r"v[1-9][0-9]*$")
ARTICLE_PATH = re.compile(r"/articles/([a-zA-Z0-9][a-zA-Z0-9._-]*)/?")
SCIENCE_PATH = re.compile(r"/doi/(?:abs/|full/)?10\.1126/(science\.[a-zA-Z0-9][a-zA-Z0-9._-]*)/?", re.IGNORECASE)
# Older journals use a 16-digit PII. Leading zeros are significant.
SD_PII = re.compile(r"(?:S[0-9X]{16}|[0-9]{16})")
SCIENCEDIRECT_PATH = re.compile(rf"/science/article/(?:abs/)?pii/({SD_PII.pattern})/?", re.IGNORECASE)
ELSEVIER_LINKINGHUB_PATH = re.compile(rf"/retrieve/pii/({SD_PII.pattern})/?", re.IGNORECASE)
PNAS_PATH = re.compile(r"/doi/(?:abs/|full/)?10\.1073/(pnas\.[a-z0-9][a-z0-9._-]*)/?", re.IGNORECASE)
OPTICA_ARTICLE_PATH = re.compile(r"/(?:([a-z][a-z0-9-]*)/)?(?:abstract|fulltext)\.cfm", re.IGNORECASE)
OPTICA_URI = re.compile(r"([a-z][a-z0-9-]*)-\d+-\d+-[a-z]*\d+[a-z0-9]*", re.IGNORECASE)
OPTICA_CONFERENCE_URI = re.compile(
    r"([a-z][a-z0-9_-]*)-\d{4}-[a-z][a-z0-9]*(?:[._]\d+)?", re.IGNORECASE,
)
WILEY_ARTICLE_PATH = re.compile(
    r"/doi/(?:abs/|full/|reader/|epdf/)?(10\.\d{4,9}/[^/?#\\\s]+(?:/[^/?#\\\s]+)*)/?",
    re.IGNORECASE,
)
WILEY_BOOK_PATH = re.compile(r"/(?:doi/)?book/(10\.1002/\d{13})/?", re.I)
DGB = "De Gruyter Brill"
# 10.2478 is shared with Sciendo. Keep its QIC and unrelated routes separate.
DGB_DOI = re.compile(r"10\.(?:1515/[a-z][a-z0-9._-]{0,55}(?:-\d{4}-\d{2,8}|\.\d{4}(?:\.\d+){1,4})"
                     r"|2478/bf\d{8})", re.I | re.ASCII)
DGB_HOSTS = {prefix + host + port for prefix in ("", "www.")
             for host in ("degruyterbrill.com", "degruyter.com") for port in ("", ":443")}


def degruyter_doi(url: str, *, pdf=False) -> str | None:
    path = unquote(publisher_path(url, DGB_HOSTS) or "")
    route = r"/document/doi/(.+)/pdf" if pdf else r"/(?:document/)?doi/(.+?)(?:/html|/pdf)?/?"
    match = re.fullmatch(route, path)
    if match and DGB_DOI.fullmatch(match[1]):
        return match[1].casefold()
    return None


MDPI = "MDPI"
MDPI_HOSTS = {"www.mdpi.com", "mdpi.com"}
# Journal codes vary. Older registrations also include an ISSN or a volume path.
MDPI_DOI = re.compile(r"10\.3390/(?:[a-z][a-z0-9.-]{0,64}\d[a-z0-9.-]{1,32}|"
                      r"\d{4}-\d{3}[\dx])(?:/[a-z0-9][a-z0-9.-]{0,63}){0,5}", re.I | re.ASCII)
MDPI_PATH = re.compile(r"/(\d{4}-\d{3}[\dX]/\d{1,5}/(?:\d{1,5}|[sS]\d{1,4})/[a-zA-Z]?\d{1,9})"
                       r"(?:/htm|/pdf)?/?", re.I | re.ASCII)


def mdpi_page(url):
    match = MDPI_PATH.fullmatch(publisher_path(url, MDPI_HOSTS) or "")
    return "https://www.mdpi.com/" + match[1].upper() if match else None


RINTON = "Rinton Press"
ROYAL = "Royal Society"
LMU = "LMU edoc"
RFC = "RFC Editor"
WS = "World Scientific"
TF = "Taylor & Francis"
UVA = "UvA-DARE"
PHYSICS_TODAY = "Physics Today"
NAIST = "NAIST Digital Library"
# This journal migrated off pubs.aip.org. Its DOI prefix is shared with AIP.
PT_FEATURES = {
    "10.1063/1.881201": "cavity-quantum-electrodynamics",
    "10.1063/1.881356": "optical-processes-in-microcavities",
}
ADDITIONAL_PROFILES = {
    trusted_pdf.PUBLISHER: "trusted_pdf_profile",
    DGB: "degruyter_profile",
    MDPI: "mdpi_profile",
    ROYAL: "royalsociety_profile",
    NAIST: "naist_profile",
    PHYSICS_TODAY: "physicstoday_profile",
    RINTON: "rinton_profile", LMU: "lmu_profile", RFC: "rfc_profile",
    WS: "worldscientific_profile", TF: "tandfonline_profile", UVA: "uva_profile",
}
RINTON_KEY = r"qic[1-9]\d*\.\d+(?:-\d+){1,2}"
NEW_DOIS = {
    DGB: DGB_DOI,
    MDPI: MDPI_DOI,
    ROYAL: re.compile(r"10\.1098/(?:rspa|rspb|rsta|rstb|rspl|rstl|rsnr|rsif|rsfs|rsos|rsob|rsbm|rsbl|rscl|notrs|biogr)\.(?:\d{4}\.)?\d{3,8}", re.I),
    RINTON: re.compile(rf"10\.26421/{RINTON_KEY}", re.I),
    LMU: re.compile(r"10\.5282/edoc\.[1-9]\d*", re.I),
    RFC: re.compile(r"10\.17487/rfc[1-9]\d*", re.I),
    WS: re.compile(r"10\.1142/s[0-9x]{8,24}", re.I),
    TF: re.compile(r"10\.1080/[0-9][a-z0-9.-]*", re.I),
}
ADDITIONAL_PAGES = {
    "royalsocietypublishing.org": (ROYAL, rf"/doi/(?:abs/|full/)?({NEW_DOIS[ROYAL].pattern})/?", ""),
    "library.naist.jp": (NAIST, r"/opac/article/([1-9]\d*)/?", ""),
    "physicstoday.aip.org": (PHYSICS_TODAY, r"/features/([a-z0-9]+(?:-[a-z0-9]+)*)/?", ""),
    "www.rintonpress.com": (RINTON, rf"/journals/doi/({RINTON_KEY})\.html", "10.26421/"),
    "edoc.ub.uni-muenchen.de": (LMU, r"/(?:id/eprint/)?([1-9]\d*)/?", "10.5282/edoc."),
    "www.rfc-editor.org": (RFC, r"/info/(rfc[1-9]\d*)/?", "10.17487/"),
    "www.worldscientific.com": (WS, rf"/doi/(?:abs/|full/)?({NEW_DOIS[WS].pattern})/?", ""),
    "www.tandfonline.com": (TF, rf"/doi/(?:abs/|full/)?({NEW_DOIS[TF].pattern})/?", ""),
    "dare.uva.nl": (UVA, r"/id/([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})/?", ""),
}


def additional_page(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url)
    if doi := degruyter_doi(url):
        return DGB, doi
    if parts.scheme == "https" and parts.netloc.lower() == "royalsocietypublishing.org":
        # The migrated Silverchair path carries a record id, not a DOI.
        match = re.fullmatch(r"/([a-z]{2,10})/article(?:-abstract)?/\d+/[\w.-]+/[\w.-]+/(\d+)(?:/[^/]+)?/?", parts.path, re.I)
        if match:
            return ROYAL, f"{match[1].lower()}-{match[2]}"
    rule = ADDITIONAL_PAGES.get(parts.netloc.casefold())
    if parts.scheme == "https" and rule:
        publisher, pattern, prefix = rule
        match = re.fullmatch(pattern, unquote(parts.path), re.I)
        if match:
            return publisher, prefix + match[1].casefold()
    return None


# Old link.springer.de directory numbers are not reversible DOI identifiers.
# Translate only verified pairs, never guess from the page or issue number.
# Crossref has two registrations for Treussart et al., EPJ D 1, 235–238.
# The original DOI leads to a retired server. Springer reports the PL DOI.
SPRINGER_ARCHIVE = {
    "/link/service/journals/10053/bibs/8001003/80010235.htm": "10.1007/PL00021556",
}
SPRINGER_DOI_ALIASES = {"10.1007/s100530050087": "10.1007/PL00021556"}
SPRINGER_LEGACY_ARTICLE = re.compile(
    r"10\.1007/(?:(?:BF|PL)[0-9]{8}|s[0-9]{12}|s[0-9]{5}-[0-9]{3}-[0-9]{4}-[0-9x])", re.I
)
BELL_LABS_DOI = re.compile(r"10\.1002/bltj\.[0-9]+", re.I)
# Other titles sharing these prefixes can be hosted outside IOPscience.
IOP_ARCHIVE_DOI = re.compile(r"10\.(?:1238/Physica|1143/JJAP)\.[a-z0-9][a-z0-9._-]*", re.I)


def legacy_article_doi(url: str) -> str | None:
    """Keep the DOI check on migrated articles even in interactive single mode."""
    parts = urlsplit(url)
    if parts.netloc.lower() not in DOI_HOSTS:
        return None
    doi = unquote(parts.path).strip("/").casefold()
    if (DGB_DOI.fullmatch(doi) or MDPI_DOI.fullmatch(doi) or NEW_DOIS[ROYAL].fullmatch(doi) or doi in PT_FEATURES or BELL_LABS_DOI.fullmatch(doi) or IOP_ARCHIVE_DOI.fullmatch(doi)
            or SPRINGER_LEGACY_ARTICLE.fullmatch(doi) or doi.startswith(("10.1116/", "10.1109/"))
            or re.fullmatch(r"10\.1016/[0-9]{4}-[0-9x]{4}\([0-9]{2}\)[0-9]{5}-[0-9x]", doi)):
        return doi
    return None


def official_landing(url: str) -> str:
    """Use the HTTPS form of legacy HTTP registrations and the canonical archive ID."""
    parts = urlsplit(url)
    if parts.netloc.lower() not in DOI_HOSTS:
        return url
    doi = unquote(parts.path).lstrip("/").casefold()
    suffix = doi.partition("/")[2]
    if QUANTUM_DOI_PATH.fullmatch("/" + doi):
        return f"https://quantum-journal.org/papers/{suffix}/"
    if doi in PT_FEATURES:
        return "https://physicstoday.aip.org/features/" + PT_FEATURES[doi]
    if SPRINGER_LEGACY_ARTICLE.fullmatch(doi):
        suffix = suffix.upper() if suffix.startswith(("bf", "pl")) else suffix
        return f"https://link.springer.com/article/10.1007/{suffix}"
    if DGB_DOI.fullmatch(doi):
        key = doi.upper() if doi.startswith("10.2478/") else doi
        return f"https://www.degruyterbrill.com/document/doi/{key}/html"
    if NEW_DOIS[RINTON].fullmatch(doi):
        return f"https://www.rintonpress.com/journals/doi/{suffix.upper()}.html"
    if NEW_DOIS[LMU].fullmatch(doi):
        return f"https://edoc.ub.uni-muenchen.de/{suffix.split('.')[1]}/"
    if NEW_DOIS[RFC].fullmatch(doi):
        return f"https://www.rfc-editor.org/info/{suffix}"
    if NEW_DOIS[TF].fullmatch(doi):
        return f"https://www.tandfonline.com/doi/abs/{doi}"
    if NEW_DOIS[WS].fullmatch(doi):
        return f"https://www.worldscientific.com/doi/abs/10.1142/{suffix.upper()}"
    if re.fullmatch(r"10\.1134/s[0-9x]{16}", doi):
        return f"https://link.springer.com/article/10.1134/{suffix.upper()}"
    return url


OXFORD_ARTICLE_PATH = re.compile(
    r"/([a-z][a-z0-9-]*)/(?:advance-)?article(?:-abstract)?/(?:[^/?#\\]+/)*([1-9]\d{5,})/?",
    re.IGNORECASE,
)
IEEE_ARTICLE_PATH = re.compile(r"/(?:abstract/)?document/([1-9][0-9]*)/?")
ACM_DOI = r"10\.1145/[0-9]+(?:\.[0-9]+)*"
ACM_DOI_PATH = re.compile(rf"/{ACM_DOI}", re.IGNORECASE)
ACM_ARTICLE_PATH = re.compile(rf"/doi/(?:abs/|full/)?({ACM_DOI})/?", re.IGNORECASE)
QUANTUM_IDENTIFIER = r"q-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]+"
QUANTUM_ARTICLE_PATH = re.compile(rf"/papers/({QUANTUM_IDENTIFIER})/?", re.IGNORECASE)
QUANTUM_DOI_PATH = re.compile(rf"/10\.22331/{QUANTUM_IDENTIFIER}", re.IGNORECASE)
QIC_DOI = r"10\.2478/qic-\d{4}-\d{4,}"
QIC_DOI_PATH = re.compile(rf"/{QIC_DOI}", re.IGNORECASE)
QIC_ARTICLE_PATH = re.compile(rf"/article/({QIC_DOI})/?", re.IGNORECASE)
JQO_DOI_PATH = re.compile(r"/10\.3788/(?:jqo|asqo)\d{7,9}\.\d{4,7}/?", re.IGNORECASE)
OPTICS_ARTICLE_ID = re.compile(r"oj[a-z0-9]{12,38}", re.IGNORECASE)
OPTICS_ARTICLE_PATH = re.compile(
    rf"/articles/({OPTICS_ARTICLE_ID.pattern})(?:/(?:abstract|fulltext))?/?", re.IGNORECASE,
)
OPTICS_ARTICLE_ALIASES = {"oj130930000306jpmspv": "oj79741b11c1516193"}
DOI_SEGMENT = r"[a-z0-9][a-z0-9._:;()+-]*"
SEGMENTED_DOI = rf"10\.\d{{4,9}}/{DOI_SEGMENT}(?:/{DOI_SEGMENT})*"
IOP_DOI = re.compile(SEGMENTED_DOI, re.IGNORECASE)
IOP_DOI_PREFIXES = {"10.1088", "10.1209", "10.1149", "10.3847", "10.35848", "10.7567"}
LEGACY_AAS_DOI = re.compile(r"/10\.1086/\d+")
AIP_DOI = re.compile(r"10\.(?:1063|1116)/[a-z0-9][a-z0-9._-]*", re.IGNORECASE)
AIP_ARTICLE_PATH = re.compile(
    r"(/(?:(?:aip|avs)/)?[a-z0-9-]+)/article(?:-abstract)?/((?:[a-z0-9._-]+/){3})?([0-9]{5,})(?:/[^/]+)?/?",
    re.IGNORECASE,
)
APS_PATH = re.compile(r"/([a-z][a-z0-9-]*)/(?:abstract|full|accepted)/10\.1103/([a-z0-9][a-z0-9.-]*)/?", re.IGNORECASE)
APS_REDIRECT_PATH = re.compile(r"/(?:doi|article)/10\.1103/[a-z0-9][a-z0-9.-]*/?", re.IGNORECASE)
SPRINGER_PATH = re.compile(rf"/(?:article|chapter)/({SEGMENTED_DOI})/?", re.IGNORECASE)
DOI_PATH = re.compile(r"/10\.\d{4,9}/[!-~]+")


def publisher_path(url: str, hosts: set[str]) -> str | None:
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.netloc.lower() in hosts:
        return parts.path
    return None


def arxiv_path(url: str) -> str | None:
    return publisher_path(url, ARXIV_HOSTS)


def arxiv_id(url: str) -> str | None:
    path = arxiv_path(url) or ""
    if path.startswith("/abs/"):
        candidate = path.removeprefix("/abs/").removesuffix("/")
    elif path.startswith("/pdf/"):
        candidate = path.removeprefix("/pdf/").removesuffix("/").removesuffix(".pdf")
    else:
        return None
    return candidate if ARXIV_ID.fullmatch(candidate) else None


def arxiv_matches(expected: str, candidate: str) -> bool:
    return expected == candidate or (
        ARXIV_VERSION.search(expected) is None and expected == ARXIV_VERSION.sub("", candidate)
    )


def nature_path(url: str) -> str | None:
    return publisher_path(url, NATURE_HOSTS)


def science_path(url: str) -> str | None:
    return publisher_path(url, SCIENCE_HOSTS)


def sciencedirect_path(url: str) -> str | None:
    return publisher_path(url, SCIENCEDIRECT_HOSTS)


def sciencedirect_pii(url: str) -> str | None:
    match = SCIENCEDIRECT_PATH.fullmatch(sciencedirect_path(url) or "")
    return match[1].upper() if match else None


def elsevier_linkinghub_pii(url: str) -> str | None:
    path = publisher_path(url, {"linkinghub.elsevier.com"})
    match = ELSEVIER_LINKINGHUB_PATH.fullmatch(path or "")
    return match[1].upper() if match else None


def pnas_path(url: str) -> str | None:
    return publisher_path(url, PNAS_HOSTS)


def optica_path(url: str) -> str | None:
    return publisher_path(url, OPTICA_HOSTS)


def optica_query(url: str) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        fields.setdefault(key.lower(), []).append(value.lower())
    return fields


def optica_article_id(url: str) -> str | None:
    route = OPTICA_ARTICLE_PATH.fullmatch(optica_path(url) or "")
    if not route:
        return None
    values = optica_query(url).get("uri", [])
    if len(values) != 1:
        return None
    match = OPTICA_URI.fullmatch(values[0]) or OPTICA_CONFERENCE_URI.fullmatch(values[0])
    if match and (route[1] is None or route[1].lower() == match[1]):
        return values[0]
    return None


def optica_abstract_url(url: str) -> str | None:
    """Construct the public abstract URL from the site's observed article URI."""
    if optica_path(url) is None:
        return None
    parts = urlsplit(url)
    values = [
        value for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.casefold() == "uri"
    ]
    if len(values) != 1:
        return None
    uri = values[0]
    journal = OPTICA_URI.fullmatch(uri)
    if journal:
        path = f"/{journal[1].lower()}/abstract.cfm"
        uri = uri.lower()
    elif OPTICA_CONFERENCE_URI.fullmatch(uri):
        # Conference documents use the root abstract endpoint and keep the paper
        # code's published spelling, including capitalization and punctuation.
        path = "/abstract.cfm"
    else:
        return None
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode({"uri": uri}), ""))


def wiley_path(url: str) -> str | None:
    path = publisher_path(url, WILEY_HOSTS)
    return unquote(path) if path is not None else None


def wiley_doi(url: str) -> str | None:
    path = wiley_path(url) or ""
    match = WILEY_ARTICLE_PATH.fullmatch(path) or WILEY_BOOK_PATH.fullmatch(path)
    if match and not match[1].lower().endswith(".pdf"):
        return match[1].lower()
    return None


def oxford_path(url: str) -> str | None:
    return publisher_path(url, OXFORD_HOSTS)


def oxford_article_id(url: str) -> str | None:
    route = OXFORD_ARTICLE_PATH.fullmatch(oxford_path(url) or "")
    return route[2] if route else None


def ieee_path(url: str) -> str | None:
    return publisher_path(url, IEEE_HOSTS)


def ieee_article_id(url: str) -> str | None:
    route = IEEE_ARTICLE_PATH.fullmatch(ieee_path(url) or "")
    return route[1] if route else None


def acm_doi(url: str) -> str | None:
    match = ACM_ARTICLE_PATH.fullmatch(publisher_path(url, ACM_HOSTS) or "")
    return match[1].casefold() if match else None


def quantum_path(url: str) -> str | None:
    return publisher_path(url, QUANTUM_HOSTS)


def quantum_article_id(url: str) -> str | None:
    route = QUANTUM_ARTICLE_PATH.fullmatch(quantum_path(url) or "")
    return route[1].lower() if route else None


def qic_doi(url: str) -> str | None:
    route = QIC_ARTICLE_PATH.fullmatch(publisher_path(url, QIC_HOSTS) or "")
    return route[1].lower() if route else None


def optics_journal_article_id(url: str) -> str | None:
    path = publisher_path(url, OPTICS_JOURNAL_HOSTS) or ""
    article = OPTICS_ARTICLE_PATH.fullmatch(path)
    if article:
        identifier = article[1].lower()
        return OPTICS_ARTICLE_ALIASES.get(identifier, identifier)
    if path.casefold() == "/abstract.htm":
        ids = [value for key, value in parse_qsl(urlsplit(url).query) if key == "id"]
        if len(ids) == 1 and OPTICS_ARTICLE_ID.fullmatch(ids[0]):
            identifier = ids[0].lower()
            return OPTICS_ARTICLE_ALIASES.get(identifier, identifier)
    return None


def iop_path(url: str) -> str | None:
    path = publisher_path(url, IOP_HOSTS)
    return unquote(path) if path is not None else None


def aip_path(url: str) -> str | None:
    return publisher_path(url, AIP_HOSTS)


def _aip_article_id(url: str) -> str | None:
    path = aip_path(url)
    match = AIP_ARTICLE_PATH.fullmatch(path or "")
    if match and path and not path.lower().rstrip("/").endswith(".pdf"):
        return match[3]
    return None


def aps_path(url: str) -> str | None:
    return publisher_path(url, APS_HOSTS)


def springer_path(url: str) -> str | None:
    path = publisher_path(url, SPRINGER_HOSTS)
    return unquote(path) if path is not None else None


def springer_doi(url: str) -> str | None:
    match = SPRINGER_PATH.fullmatch(springer_path(url) or "")
    if match and not match[1].lower().endswith(".pdf"):
        return match[1].lower()
    return None


def _science_article_id(path: str | None) -> str | None:
    match = SCIENCE_PATH.fullmatch(path or "")
    if match and not match[1].lower().endswith(".pdf"):
        return match[1].lower()
    return None


def _pnas_article_id(path: str | None) -> str | None:
    match = PNAS_PATH.fullmatch(path or "")
    if match and not match[1].lower().endswith(".pdf"):
        return match[1].lower()
    return None


def _iop_doi(path: str) -> str | None:
    value = path.removeprefix("/article/").removeprefix("/").rstrip("/")
    if IOP_DOI.fullmatch(value) and not value.lower().endswith(("/pdf", "/meta", ".pdf")):
        return value.lower()
    return None


def iop_doi(url: str) -> str | None:
    path = iop_path(url)
    return _iop_doi(path) if path and path.startswith("/article/") else None


class _ObserveDOIRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def _legacy_aas_destination(url: str, doi_path: str) -> str:
    # The old AAS archive shares its DOI prefix with other Chicago publications.
    request = Request(url, method="HEAD")
    try:
        with build_opener(_ObserveDOIRedirect()).open(request, timeout=10):
            return url
    except HTTPError as exc:
        with exc:
            if 300 <= exc.code < 400:
                destination = exc.headers.get("Location", "")
                if iop_doi(destination) == doi_path[1:]:
                    return destination
                return url
            raise TaskError(f"查询旧版 DOI 的出版平台失败（HTTP {exc.code}）。") from None
    except (URLError, TimeoutError):
        raise TaskError("无法查询旧版 DOI 的出版平台。请使用出版社论文直链。") from None


def browser_publisher(url: str) -> str | None:
    if mdpi_page(url):
        return MDPI
    if trusted_pdf.lookup(url):
        return trusted_pdf.PUBLISHER
    extra = additional_page(url)
    if extra:
        return extra[0]
    if arxiv_id(url) is not None:
        return "arXiv"
    parts = urlsplit(url)
    if parts.netloc.lower() in DOI_HOSTS:
        path = unquote(parts.path)
        if path.lower().startswith('/10.1038/'):
            return 'Nature'
        for publisher, rule in NEW_DOIS.items():
            if rule.fullmatch(path.removeprefix("/")):
                return publisher
        if path.lower().startswith(('/10.1007/','/10.1023/','/10.1140/','/10.1134/')):
            return 'Springer Nature Link'
        if path.lower().startswith("/10.1103/"):
            return "APS"
        if _science_article_id(f"/doi{path}") is not None:
            return "Science"
        if path.startswith("/10.1016/"):
            return "ScienceDirect"
        if _pnas_article_id(f"/doi{path}") is not None:
            return "PNAS"
        if path.lower().startswith("/10.1364/"):
            return "Optica Publishing Group"
        if BELL_LABS_DOI.fullmatch(path[1:]):
            return "IEEE Xplore"
        if path.startswith("/10.1002/"):
            return "Wiley Online Library"
        if path.startswith("/10.1093/"):
            return "Oxford Academic"
        if path.startswith("/10.1109/"):
            return "IEEE Xplore"
        if ACM_DOI_PATH.fullmatch(path):
            return "ACM Digital Library"
        if QUANTUM_DOI_PATH.fullmatch(path):
            return "Quantum"
        if QIC_DOI_PATH.fullmatch(path):
            return "Quantum Information & Computation"
        if JQO_DOI_PATH.fullmatch(path):
            return "中国光学期刊网"
        doi = _iop_doi(path)
        if doi is not None and (doi.partition("/")[0] in IOP_DOI_PREFIXES or IOP_ARCHIVE_DOI.fullmatch(doi)):
            return "IOPscience"
        if path.strip("/").casefold() in PT_FEATURES:
            return PHYSICS_TODAY
        if AIP_DOI.fullmatch(path[1:]) and not path.lower().endswith(".pdf"):
            return "AIP Publishing"
    if ARTICLE_PATH.fullmatch(nature_path(url) or "") and not (nature_path(url) or '').lower().endswith('.pdf'):
        return 'Nature'
    if springer_doi(url) is not None:
        return 'Springer Nature Link'
    if APS_PATH.fullmatch(aps_path(url) or "") or (
        parts.netloc.lower() == "link.aps.org" and APS_REDIRECT_PATH.fullmatch(parts.path)
    ):
        return "APS"
    if _science_article_id(science_path(url)) is not None:
        return "Science"
    if sciencedirect_pii(url) is not None:
        return "ScienceDirect"
    if _pnas_article_id(pnas_path(url)) is not None:
        return "PNAS"
    if optica_article_id(url) is not None:
        return "Optica Publishing Group"
    if wiley_doi(url) is not None:
        return "Wiley Online Library"
    if oxford_article_id(url) is not None:
        return "Oxford Academic"
    if ieee_article_id(url) is not None:
        return "IEEE Xplore"
    if acm_doi(url) is not None:
        return "ACM Digital Library"
    if quantum_article_id(url) is not None:
        return "Quantum"
    if qic_doi(url) is not None:
        return "Quantum Information & Computation"
    if optics_journal_article_id(url) is not None:
        return "中国光学期刊网"
    if iop_doi(url) is not None:
        return "IOPscience"
    if _aip_article_id(url) is not None:
        return "AIP Publishing"
    return None


@dataclass(frozen=True)
class Article:
    id: str
    url: str
    publisher: str

    def matches(self, url: str) -> bool:
        try:
            other = identify_article(url)
        except (UnsupportedArticle, ValueError):
            return False
        return (self.publisher, self.id) == (other.publisher, other.id)


def resolve_input(value: str) -> str:
    try:
        value = value.strip()
        identifier = value[6:].strip() if value[:6].casefold() == "arxiv:" else value
        if ARXIV_ID.fullmatch(identifier):
            return f"https://arxiv.org/abs/{identifier}"
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"}:
            raise ValueError
        if doi := degruyter_doi(urlunsplit(("https", parts.netloc, parts.path, "", ""))):
            return "https://doi.org/" + doi
        if landing := mdpi_page(urlunsplit(("https", parts.netloc, parts.path, "", ""))):
            return landing
        if document := trusted_pdf.lookup(value):
            return document.canonical
        host = parts.netloc.lower()
        # Canonicalize before grouping and caching so that the DOI check still
        # compares the actual landing page with exactly one expected DOI.
        if host == "link.springer.de" and parts.path in SPRINGER_ARCHIVE:
            return "https://doi.org/" + SPRINGER_ARCHIVE[parts.path]
        if host in DOI_HOSTS | SPRINGER_HOSTS:
            doi = unquote(parts.path).removeprefix("/").rstrip("/")
            if host in SPRINGER_HOSTS:
                doi = doi.removeprefix("article/")
            if host in DOI_HOSTS and DGB_DOI.fullmatch(doi):
                return "https://doi.org/" + doi.casefold()
            alias = SPRINGER_DOI_ALIASES.get(doi.casefold())
            if alias:
                return "https://doi.org/" + alias
            if host in SPRINGER_HOSTS and SPRINGER_LEGACY_ARTICLE.fullmatch(parts.path[1:]):
                return "https://doi.org" + parts.path
        pii = elsevier_linkinghub_pii(value)
        if pii:
            return "https://www.sciencedirect.com/science/article/pii/" + pii
        if parts.netloc.lower() in DOI_HOSTS and DOI_PATH.fullmatch(parts.path):
            prefix = "/10.48550/arxiv."
            if parts.path.casefold().startswith(prefix) and ARXIV_ID.fullmatch(parts.path[len(prefix):]):
                return f"https://arxiv.org/abs/{parts.path[len(prefix):]}"
            url = urlunsplit(("https", "doi.org", parts.path, parts.query, ""))
            if LEGACY_AAS_DOI.fullmatch(parts.path):
                return _legacy_aas_destination(url, parts.path)
            return url
        url = urlunsplit(("https", parts.netloc, parts.path, parts.query, ""))
        if trusted_pdf.lookup(url):
            raise ValueError
        if (identifier := arxiv_id(url)) is not None:
            return f"https://arxiv.org/abs/{identifier}"
        if parts.netloc.lower() == "link.aps.org" and APS_REDIRECT_PATH.fullmatch(parts.path):
            return url
        identify_article(url)
        return url
    except ValueError:
        raise UnsupportedArticle("请输入受支持的期刊论文页 URL 或 doi.org 链接。") from None


def identify_article(url: str) -> Article:
    if landing := mdpi_page(url):
        return Article("mdpi-" + landing.split("/", 3)[3].replace("/", "-"), landing, MDPI)
    if document := trusted_pdf.lookup(url):
        return Article(document.key, document.canonical, trusted_pdf.PUBLISHER)
    extra = additional_page(url)
    if extra:
        publisher, identifier = extra
        prefix = ADDITIONAL_PROFILES[publisher].removesuffix("_profile")
        return Article(f"{prefix}-{quote(identifier, safe='')}", url, publisher)
    if (identifier := arxiv_id(url)) is not None:
        return Article(f"arxiv-{quote(identifier, safe='')}", url, "arXiv")
    match = ARTICLE_PATH.fullmatch(nature_path(url) or "")
    if match and not match[1].lower().endswith(".pdf"):
        return Article(match[1], url, "Nature")
    science_id = _science_article_id(science_path(url))
    if science_id is not None:
        return Article(science_id, url, "Science")
    pii = sciencedirect_pii(url)
    if pii is not None:
        return Article(f"sciencedirect-{pii}", url, "ScienceDirect")
    pnas_id = _pnas_article_id(pnas_path(url))
    if pnas_id is not None:
        return Article(pnas_id, url, "PNAS")
    optica_id = optica_article_id(url)
    if optica_id is not None:
        return Article(f"optica-{optica_id}", url, "Optica Publishing Group")
    wiley = wiley_doi(url)
    if wiley is not None:
        return Article(f"wiley-{quote(wiley, safe='')}", url, "Wiley Online Library")
    oxford = oxford_article_id(url)
    if oxford is not None:
        return Article(f"oxford-{oxford}", url, "Oxford Academic")
    ieee = ieee_article_id(url)
    if ieee is not None:
        return Article(f"ieee-{ieee}", url, "IEEE Xplore")
    acm = acm_doi(url)
    if acm is not None:
        return Article(f"acm-{acm.split('/', 1)[1]}", url, "ACM Digital Library")
    quantum = quantum_article_id(url)
    if quantum is not None:
        return Article(quantum, url, "Quantum")
    qic = qic_doi(url)
    if qic is not None:
        return Article(f"qic-{qic.split('/', 1)[1]}", url, "Quantum Information & Computation")
    optics_id = optics_journal_article_id(url)
    if optics_id is not None:
        return Article(optics_id, url, "中国光学期刊网")
    iop = iop_doi(url)
    if iop is not None:
        return Article(f"iop-{quote(iop, safe='')}", url, "IOPscience")
    aip = _aip_article_id(url)
    if aip is not None:
        return Article(f"aip-{aip}", url, "AIP Publishing")
    match = APS_PATH.fullmatch(aps_path(url) or "")
    if match and not match[2].lower().endswith(".pdf"):
        return Article(f"aps-{match[2].lower()}", url, "APS")
    doi = springer_doi(url)
    if doi is not None:
        return Article(f"springer-{quote(doi, safe='')}", url, "Springer Nature Link")
    raise UnsupportedArticle("目标地址不是受支持的期刊论文页。")
