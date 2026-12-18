import json
import socket
import ssl
import threading
import unittest
from collections import Counter
from contextlib import nullcontext, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, unquote, urlsplit

from playwright.sync_api import BrowserType, Error, Page, sync_playwright
from pypdf import PdfWriter

from nature_downloader.__main__ import run_agent
from nature_downloader.auth import AuthenticationRequired
from nature_downloader.batch import run_batch
from nature_downloader.browser import AccessStopped, BrowserVerificationRequired, RateLimited, browser_session, visit
from nature_downloader.downloader import PDFNetworkError
from nature_downloader.pdf_viewer import set_pdf_download_preference
from nature_downloader.ieee import ieee_institution_login_url
from nature_downloader.iopscience import iop_institution_login_url
from nature_downloader.resolver import TaskError, browser_publisher, identify_article, resolve_input
from nature_downloader.workflow import process_article


IOP_OPEN = "iop-10.1088%2F1361-648x%2Fopen"
IOP_SUBSCRIBED = "iop-10.1088%2F1361-648x%2Fsubscribed"
EPL_OPEN = "iop-10.1209%2F0295-5075%2Faea63f"
EPL_SUBSCRIBED = "iop-10.1209%2F0295-5075%2F125%2F40004"
AIP_ARTICLE_ROUTE = "/aip/apq/article/2/1/016119/3336094/Bell-test"
AIP_PDF_ROUTE = "/aip/apq/article-pdf/doi/10.1063/5.0239623/20398813/016119_1_5.0239623.pdf"
PNAS_ARTICLE_ROUTE = "/doi/10.1073/pnas.1714936115"
PNAS_PDF_ROUTE = "/doi/pdf/10.1073/pnas.1714936115"
PNAS_SUPPLEMENT_ROUTE = "/doi/suppl/10.1073/pnas.1714936115/suppl_file/supporting.pdf"
OPTICA_SUB_URI = "ol-46-7-1632"
OPTICA_OPEN_URI = "oe-29-6-9363"
OPTICA_SUB_ARTICLE = f"/ol/abstract.cfm?uri={OPTICA_SUB_URI}"
OPTICA_OPEN_ARTICLE = f"/oe/fulltext.cfm?URI={OPTICA_OPEN_URI}"
OPTICA_SUB_PDF = f"/ol/viewmedia.cfm?uri={OPTICA_SUB_URI}&seq=0"
OPTICA_OPEN_PDF = f"/oe/viewmedia.cfm?uri={OPTICA_OPEN_URI}&seq=0"
OPTICA_SUPPLEMENT = f"/oe/viewmedia.cfm?uri={OPTICA_OPEN_URI}&seq=1"
WILEY_OPEN_DOI = "10.1002/que2.45"
WILEY_SUB_DOI = "10.1002/que2.58"
WILEY_OPEN_ARTICLE = f"/doi/full/{WILEY_OPEN_DOI}"
WILEY_SUB_ARTICLE = f"/doi/abs/{WILEY_SUB_DOI}"
WILEY_BOOK_DOI = "10.1002/9783527618637"
WILEY_CHAPTER_DOI = f"{WILEY_BOOK_DOI}.ch11"
WILEY_CHAPTER_ARTICLE = f"/doi/{WILEY_CHAPTER_DOI}"
ARXIV_TEST_ID = "2503.14712v3"
ARXIV_TEST_ABS = f"/abs/{ARXIV_TEST_ID}"
ARXIV_TEST_PDF = f"/pdf/{ARXIV_TEST_ID}"
OXFORD_OPEN_DOI = "10.1093/nsr/nwac228"
OXFORD_SUB_DOI = "10.1093/pasj/psag141"
OXFORD_OPEN_ARTICLE = "/nsr/article/10/4/nwac228/6769862"
OXFORD_SUB_ARTICLE = f"/pasj/advance-article-abstract/doi/{OXFORD_SUB_DOI}/9002730"
OXFORD_OPEN_PDF = "/nsr/article-pdf/10/4/nwac228/50241880/nwac228.pdf"
OXFORD_SUB_PDF = f"/pasj/advance-article-pdf/doi/{OXFORD_SUB_DOI}/9047084/psag141.pdf"
OXFORD_OTHER_PDF = "/nsr/article-pdf/10/4/unrelated/1000/unrelated.pdf"
IEEE_SUB_ID = "9829311"
IEEE_OPEN_ID = "11737464"
QUANTUM_ID = "q-2019-02-18-123"
QUANTUM_ARTICLE = f"/papers/{QUANTUM_ID}/"
QUANTUM_PDF = f"{QUANTUM_ARTICLE}pdf/"
QUANTUM_OTHER_PDF = "/papers/q-2019-02-18-124/pdf/"
SD_PII = "S0166361522001300"
SD_ARTICLE_ROUTE = f"/science/article/abs/pii/{SD_PII}"
SD_LINKING_ROUTE = f"/retrieve/pii/{SD_PII}"
SD_PDF_ROUTE = f"/science/article/pii/{SD_PII}/pdfft"
SD_ASSET_ROUTE = f"/sd-assets/{SD_PII}/main.pdf"


def make_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    data = BytesIO()
    writer.write(data)
    return data.getvalue()


def article_path(article_id):
    if article_id.startswith("iop-"):
        return f"/article/{unquote(article_id.removeprefix('iop-'))}"
    if article_id.startswith("springer-"):
        return f"/article/{article_id.removeprefix('springer-')}"
    if article_id.startswith("aps-"):
        return f"/rmp/abstract/10.1103/{article_id.removeprefix('aps-')}"
    if article_id.startswith("science."):
        return f"/doi/10.1126/{article_id}"
    return f"/articles/{article_id}"


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits[self.path] += 1
        if self.path == QUANTUM_ARTICLE:
            html = (
                '<a href="https://arxiv.org/pdf/1712.09762">Get full text pdf</a>'
                f'<a href="{QUANTUM_OTHER_PDF}">Get full text pdf</a>'
                f'<a href="{QUANTUM_PDF}">Get full text pdf</a>'
            )
            self.reply(200, "text/html", html.encode())
            return
        if self.path == QUANTUM_PDF:
            status = getattr(self.server, "quantum_status", 200)
            if status != 200 or getattr(self.server, "quantum_html", False):
                self.reply(status, "text/html", b"<p>Not a PDF</p>")
            else:
                self.reply(200, "application/pdf", self.server.pdf)
            return
        ieee_id = self.path.removeprefix("/document/").rstrip("/")
        if self.path.startswith("/document/") and ieee_id in {IEEE_OPEN_ID, IEEE_SUB_ID}:
            public = ieee_id == IEEE_OPEN_ID
            session = getattr(self.server, "ieee_session", "current")
            entitled = public or f"ieee_verified={session}" in self.headers.get("Cookie", "")
            status = "<p>Open Access</p>" if public else ""
            institution = '<a href="/ieee-login">Institutional Sign In</a>'
            if entitled:
                controls = (
                    '<a href="/stamp/stamp.jsp?arnumber=9999999">PDF</a>'
                    f'<a href="/stamp/stamp.jsp?tp=&amp;arnumber={ieee_id}" aria-label="PDF (opens reader)">PDF</a>'
                )
            else:
                controls = '<a href="#">PDF</a><button>Sign in to Continue Reading</button>'
            self.reply(200, "text/html", f"{institution}{status}{controls}".encode())
            return
        if self.path == "/ieee-login":
            self.reply(200, "text/html", b'<a href="/ieee-confirm">Test university</a>')
            return
        if self.path == "/ieee-confirm":
            self.send_response(302)
            self.send_header("Set-Cookie", "ieee_verified=current; Path=/; Max-Age=3600; HttpOnly")
            self.send_header("Location", f"/document/{IEEE_SUB_ID}/")
            self.end_headers()
            return
        path = urlsplit(self.path)
        if path.path == "/stamp/stamp.jsp":
            numbers = parse_qs(path.query).get("arnumber", [])
            if len(numbers) == 1 and numbers[0] in {IEEE_OPEN_ID, IEEE_SUB_ID}:
                page = f'<iframe width="100%" height="800" src="/ielx7/journal/issue/0{numbers[0]}.pdf"></iframe>'
                self.reply(200, "text/html", page.encode())
                return
        if path.path in {f"/ielx7/journal/issue/0{number}.pdf" for number in (IEEE_OPEN_ID, IEEE_SUB_ID)}:
            self.reply(200, "application/pdf", self.server.pdf)
            return
        if self.path in {OXFORD_OPEN_ARTICLE, OXFORD_SUB_ARTICLE}:
            public = self.path == OXFORD_OPEN_ARTICLE
            doi, pdf = (OXFORD_OPEN_DOI, OXFORD_OPEN_PDF) if public else (OXFORD_SUB_DOI, OXFORD_SUB_PDF)
            session = getattr(self.server, "oxford_session", "current")
            allowed = public or f"oxford_verified={session}" in self.headers.get("Cookie", "")
            if not public and allowed and getattr(self.server, "oxford_challenge_after_login", False):
                if "oxford_site_verified=yes" not in self.headers.get("Cookie", ""):
                    html = b'<a href="/oxford-verify">Complete browser verification</a>'
                    self.reply(403, "text/html", html, cf_mitigated="challenge")
                    return
            if allowed:
                controls = (
                    f'<a href="{OXFORD_OTHER_PDF}">PDF</a>'
                    f'<a href="{pdf}" aria-label="PDF (opens in a new tab)">PDF</a>'
                )
                if public:
                    controls += '<p>This is an Open Access article</p>'
            else:
                controls = '<p>You do not currently have access to this article.</p>'
            html = (
                f'<meta name="citation_doi" content="{doi}">{controls}'
                '<a href="/oxford-discovery">Sign in through your institution</a>'
            )
            self.reply(200, "text/html", html.encode())
            return
        if self.path == "/oxford-discovery":
            self.reply(200, "text/html", b'<a href="/oxford-institution">Test university</a>')
            return
        if self.path == "/oxford-institution":
            session = getattr(self.server, "oxford_session", "current")
            self.send_response(302)
            self.send_header("Set-Cookie", f"oxford_verified={session}; Path=/; Max-Age=3600; HttpOnly")
            self.send_header("Location", OXFORD_SUB_ARTICLE)
            self.end_headers()
            return
        if self.path == "/oxford-verify":
            self.send_response(302)
            self.send_header("Set-Cookie", "oxford_site_verified=yes; Path=/; Max-Age=3600; HttpOnly")
            self.send_header("Location", OXFORD_SUB_ARTICLE)
            self.end_headers()
            return
        if self.path in {OXFORD_OPEN_PDF, OXFORD_SUB_PDF}:
            session = getattr(self.server, "oxford_session", "current")
            if self.path == OXFORD_SUB_PDF and f"oxford_verified={session}" not in self.headers.get("Cookie", ""):
                self.reply(403, "text/html", b"Forbidden")
            elif getattr(self.server, "oxford_pdf_limited", False):
                self.reply(429, "text/html", b"Too many requests")
            else:
                self.reply(200, "application/pdf", self.server.pdf)
            return
        if self.path == ARXIV_TEST_ABS:
            href = getattr(self.server, "arxiv_pdf_href", ARXIV_TEST_PDF)
            html = f'<a class="download-pdf" href="{href}">View PDF</a>'
            self.reply(200, "text/html", html.encode())
            return
        if self.path == ARXIV_TEST_PDF:
            if getattr(self.server, "arxiv_redirect_pdf", False):
                self.send_response(302)
                self.send_header("Location", "/pdf/2503.14712v2")
                self.end_headers()
            else:
                self.reply(200, "application/pdf", self.server.pdf)
            return
        if self.path in {WILEY_OPEN_ARTICLE, WILEY_SUB_ARTICLE}:
            public = self.path == WILEY_OPEN_ARTICLE
            doi = WILEY_OPEN_DOI if public else WILEY_SUB_DOI
            entitled = "wiley_verified=yes" in self.headers.get("Cookie", "")
            status = "Open Access" if public else ("Full Access" if entitled else "")
            html = (
                f'<p>{status}</p><a href="/action/ssostart">Institutional Login</a>'
                '<a href="/doi/pdf/10.1002/que2.000">Download PDF</a>'
                f'<a href="/doi/pdf/{doi}">Download PDF</a>'
            )
            self.reply(200, "text/html", html.encode())
            return
        if self.path == WILEY_CHAPTER_ARTICLE:
            status = "Full Access" if "wiley_verified=yes" in self.headers.get("Cookie", "") else ""
            html = (
                f'<p>{status}</p><a href="/action/ssostart">Institutional Login</a>'
                f'<a href="/doi/pdf/{WILEY_BOOK_DOI}">PDF</a>'
            )
            self.reply(200, "text/html", html.encode())
            return
        if self.path == f"/doi/book/{WILEY_BOOK_DOI}":
            html = f'<a href="/doi/epdf/{WILEY_BOOK_DOI}.ch12">PDF</a>'
            if not getattr(self.server, "wiley_chapter_missing", False):
                html += f'<a href="/doi/epdf/{WILEY_CHAPTER_DOI}" aria-label="Read chapter as PDF">PDF</a>'
            self.reply(200, "text/html", html.encode())
            return
        if self.path == f"/doi/epdf/{WILEY_CHAPTER_DOI}":
            if getattr(self.server, "wiley_chapter_denied", False):
                self.reply(403, "text/html", b"Forbidden")
            else:
                html = f'<iframe src="/doi/pdfdirect/{WILEY_CHAPTER_DOI}"></iframe>'
                self.reply(200, "text/html", html.encode())
            return
        if self.path == "/action/ssostart":
            self.reply(200, "text/html", b'<a href="/wiley-institution">Test university</a>')
            return
        if self.path == "/wiley-institution":
            self.send_response(302)
            self.send_header("Set-Cookie", "wiley_verified=yes; Path=/; Max-Age=3600; HttpOnly")
            self.send_header("Location", WILEY_SUB_ARTICLE)
            self.end_headers()
            return
        if self.path == f"/doi/pdf/{WILEY_SUB_DOI}":
            self.send_response(302)
            self.send_header("Location", f"/doi/epdf/{WILEY_SUB_DOI}")
            self.end_headers()
            return
        if self.path == f"/doi/epdf/{WILEY_SUB_DOI}":
            html = (
                f'<a href="/doi/ftr/{WILEY_SUB_DOI}">Get Full Access</a>'
                f'<iframe src="/doi/pdfdirect/{WILEY_SUB_DOI}"></iframe>'
            )
            self.reply(200, "text/html", html.encode())
            return
        if self.path == f"/doi/pdf/{WILEY_OPEN_DOI}":
            self.reply(200, "text/html", f'<iframe src="/doi/pdfdirect/{WILEY_OPEN_DOI}"></iframe>'.encode())
            return
        if self.path in {f"/doi/pdfdirect/{doi}" for doi in (WILEY_OPEN_DOI, WILEY_SUB_DOI, WILEY_CHAPTER_DOI)}:
            self.reply(200, "application/pdf", self.server.pdf)
            return
        if self.path == OPTICA_OPEN_ARTICLE and getattr(self.server, "optica_verification", False):
            self.send_response(302)
            self.send_header("Location", "/optica-browser-verification")
            self.end_headers()
            return
        if self.path == "/optica-browser-verification":
            self.reply(200, "text/html", b"<h1>Manual browser verification</h1>")
            return
        if self.path in {OPTICA_SUB_ARTICLE, OPTICA_OPEN_ARTICLE}:
            if self.path == OPTICA_OPEN_ARTICLE:
                html = (
                    f'<p>Open Access</p><a href="{OPTICA_SUPPLEMENT}">PDF Article</a>'
                    f'<a href="{OPTICA_OPEN_PDF}">PDF Article</a>'
                )
            else:
                signed_in = "optica_verified=yes" in self.headers.get("Cookie", "")
                gate = "<p>Accessible</p>" if signed_in else '<p>Not Accessible</p><a href="/optica-login">LOGIN</a>'
                html = f'{gate}<a href="{OPTICA_SUB_PDF}" target="_blank">Get PDF</a>'
            doi = "10.1364/OE.420348" if self.path == OPTICA_OPEN_ARTICLE else "10.1364/OL.417851"
            html = f'<meta name="citation_doi" content="{doi}">' + html
            self.reply(200, "text/html", html.encode())
            return
        if self.path == "/optica-login":
            self.reply(200, "text/html", b'<a href="/optica-institution">Institutional Login</a>')
            return
        if self.path == "/optica-institution":
            self.send_response(302)
            self.send_header("Set-Cookie", "optica_verified=yes; Path=/; Max-Age=3600; HttpOnly")
            self.send_header("Location", OPTICA_SUB_ARTICLE)
            self.end_headers()
            return
        if self.path in {OPTICA_SUB_PDF, OPTICA_OPEN_PDF}:
            self.send_response(302)
            target = (
                f"/view_article.cfm?uri={OPTICA_SUB_URI}" if self.path == OPTICA_SUB_PDF
                else f"/directpdfaccess/session/{OPTICA_OPEN_URI}.pdf"
            )
            self.send_header("Location", target)
            self.end_headers()
            return
        for uri in (OPTICA_SUB_URI, OPTICA_OPEN_URI):
            if self.path == f"/view_article.cfm?uri={uri}":
                self.reply(200, "text/html", f'<script>location.href="/directpdfaccess/session/{uri}.pdf"</script>'.encode())
                return
            if self.path == f"/directpdfaccess/session/{uri}.pdf":
                self.reply(200, "application/pdf", self.server.pdf)
                return
        if self.path == SD_LINKING_ROUTE:
            html = f'<script>setTimeout(() => {{ location.href = "{SD_ARTICLE_ROUTE}"; }}, 250)</script>'
            self.reply(200, "text/html", html.encode())
            return
        if self.path == SD_ARTICLE_ROUTE:
            if "sd_verified=yes" in self.headers.get("Cookie", ""):
                pdf_path = getattr(self.server, "sd_path", SD_PDF_ROUTE)
                html = (f'<meta name="citation_doi" content="10.1016/j.compind.2022.103733">'
                        '<a href="/science/article/pii/S0304397501003759/pdfft">View PDF</a>'
                        f'<a href="{pdf_path}" aria-label="View PDF. Opens in a new window." target="_blank">View PDF</a>')
            else:
                html = '<a href="/confirm-sciencedirect">Sign in</a><button>Purchase PDF</button>'
            self.reply(200, "text/html", html.encode())
            return
        if self.path == "/confirm-sciencedirect":
            self.send_response(302)
            self.send_header("Set-Cookie", "sd_verified=yes; Path=/; Max-Age=3600; HttpOnly")
            self.send_header("Location", SD_ARTICLE_ROUTE)
            self.end_headers()
            return
        if self.path == getattr(self.server, "sd_path", SD_PDF_ROUTE):
            self.reply(200, "text/html", f'<script>location.href="{SD_ASSET_ROUTE}"</script>'.encode())
            return
        if self.path == SD_ASSET_ROUTE:
            if getattr(self.server, "sd_rate_limited", False):
                self.reply(429, "text/html", b"Too many requests")
            else:
                self.reply(200, "application/pdf", self.server.pdf)
            return
        if self.path == PNAS_ARTICLE_ROUTE:
            html = (
                f'<meta name="citation_pdf_url" content="{PNAS_PDF_ROUTE}">'
                '<a href="/action/ssostart">Institutional Login</a>'
                f'<a href="{PNAS_SUPPLEMENT_ROUTE}">Download PDF</a>'
                '<a href="/doi/epdf/10.1073/pnas.1714936115">PDF View PDF</a>'
                f'<a href="{PNAS_PDF_ROUTE}">Download PDF</a>'
            )
            self.reply(200, "text/html", html.encode())
            return
        if self.path == PNAS_PDF_ROUTE:
            self.reply(200, "application/pdf", self.server.pdf)
            return
        if self.path == "/confirm-aip-browser":
            self.send_response(302)
            self.send_header("Set-Cookie", "aip_verified=yes; Path=/; HttpOnly")
            self.send_header("Location", AIP_ARTICLE_ROUTE)
            self.end_headers()
            return
        if self.path == AIP_ARTICLE_ROUTE:
            if "aip_verified=yes" not in self.headers.get("Cookie", ""):
                self.reply(
                    403, "text/html", b'<a href="/confirm-aip-browser">Complete test verification</a>',
                    cf_mitigated="challenge",
                )
                return
            html = (
                '<meta name="citation_doi" content="10.1063/5.0239623">'
                '<main><p>Open Access</p>'
                '<a href="/aip/apq/article-pdf/doi/10.1063/5.0239624/other.pdf">PDF</a>'
                f'<a target="_blank" href="{AIP_PDF_ROUTE}">Download PDF</a></main>'
            )
            self.reply(200, "text/html", html.encode())
            return
        if self.path == AIP_PDF_ROUTE:
            self.reply(200, "application/pdf", self.server.pdf)
            return
        if self.path == "/confirm-browser":
            self.send_response(302)
            self.send_header("Set-Cookie", "local_browser_verified=yes; Path=/; HttpOnly")
            self.send_header("Location", article_path("science.challenge"))
            self.end_headers()
            return
        if self.path == "/confirm-aps-browser":
            self.send_response(302)
            self.send_header("Set-Cookie", "aps_browser_verified=yes; Path=/; HttpOnly")
            self.send_header("Location", "/rmp/abstract/10.1103/revmodphys.83.33")
            self.end_headers()
            return
        if (
            self.path == "/rmp/abstract/10.1103/revmodphys.83.33"
            and getattr(self.server, "aps_challenge", False)
            and "aps_browser_verified=yes" not in self.headers.get("Cookie", "")
        ):
            self.reply(403, "text/html", b'<a href="/confirm-aps-browser">Complete APS verification</a>', cf_mitigated="challenge")
            return
        if self.path.startswith("/institution/"):
            article_id = self.path.rsplit("/", 1)[-1]
            self.send_response(302)
            lifetime = "; Max-Age=3600" if self.server.persist_cookie else ""
            self.send_header("Set-Cookie", f"institution={self.server.session}; Path=/; HttpOnly{lifetime}")
            location = "/close-popup" if article_id == "popup" else article_path(article_id)
            self.send_header("Location", location)
            self.end_headers()
            return
        if self.path.startswith("/institution-login/"):
            article_id = self.path.rsplit("/", 1)[-1]
            page = f'<a href="/institution/{article_id}">Login via OpenAthens/Shibboleth</a>'
            self.reply(200, "text/html", page.encode())
            return
        if self.path == "/close-popup":
            self.reply(200, "text/html", b"<script>window.close()</script>")
            return

        article_id = self.path.rsplit("/", 1)[-1].removesuffix(".pdf")
        if self.path == article_path("science.challenge") and "local_browser_verified=yes" not in self.headers.get("Cookie", ""):
            self.reply(
                403, "text/html", b'<a href="/confirm-browser">Complete test verification</a>',
                cf_mitigated="challenge",
            )
            return
        iop = self.path.startswith(("/article/10.1088/", "/article/10.1209/"))
        if iop:
            route = self.path.removeprefix("/article/").removesuffix("/pdf")
            article_id = f"iop-{quote(route.lower(), safe='')}"
        springer = not iop and self.path.startswith(("/article/", "/content/pdf/"))
        if springer:
            route = self.path.removeprefix("/article/").removeprefix("/content/pdf/").removesuffix(".pdf")
            article_id = f"springer-{quote(unquote(route).lower(), safe='')}"
        aps = self.path.startswith("/rmp/")
        if aps:
            article_id = f"aps-{article_id.lower()}"
        science = article_id.startswith("science.")
        public = article_id in {
            "public", "invalid", "denied", "button", "science.open", "science.challenge", IOP_OPEN, EPL_OPEN,
        }
        allowed = public or f"institution={self.server.session}" in self.headers.get("Cookie", "")
        if self.path.endswith(".pdf") or self.path.startswith(("/doi/pdf/", "/rmp/pdf/")) or (iop and self.path.endswith("/pdf")):
            if aps and getattr(self.server, "aps_disconnects_remaining", 0):
                self.server.aps_disconnects_remaining -= 1
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if article_id == "denied":
                self.reply(429, "text/html", b"Too many requests")
            elif article_id == "invalid" or not allowed:
                self.reply(200, "text/html", b"<html>Institution sign-in</html>")
            else:
                self.reply(200, "application/pdf", self.server.pdf, article_id == "button")
            return

        if iop:
            pdf_url = f"{article_path(article_id)}/pdf"
        elif springer:
            pdf_url = f"/content/pdf/{article_id.removeprefix('springer-')}.pdf"
        elif aps:
            pdf_url = f"/rmp/pdf/10.1103/{article_id.removeprefix('aps-')}"
        elif science:
            pdf_url = f"/doi/pdf/10.1126/{article_id}"
        else:
            pdf_url = f"/articles/{article_id}.pdf"
        meta = f'<meta name="citation_pdf_url" content="{pdf_url}">'
        if article_id == EPL_SUBSCRIBED and not allowed:
            body = (
                "<h2>Access this article</h2>"
                "<p>The computer you are using is not registered by an institution with a subscription to this article."
                "<br>Please choose one of the options below.</p>"
                '<a href="/institution-login/epl">IOPscience login</a>'
            )
        elif iop and not allowed:
            body = (
                "<p>The computer you are using is not registered by an institution with a subscription to this article. "
                "Please choose one of the options below.</p>"
            )
        elif iop:
            badge = "<p>Open Access</p>" if public else ""
            body = f'{badge}<a target="_blank" href="{pdf_url}">PDF Opens in a new tab.</a>'
        elif springer and not allowed:
            body = (
                "<p>This is a preview of subscription content, to check access.</p>"
                f'<a href="/institution/{article_id}">Log in via an institution</a>'
            )
        elif aps and not allowed:
            body = (
                '<h1>Authorization Required</h1>'
                '<button onclick="document.querySelector(\'#institution\').hidden = false">Sign in</button>'
                f'<a id="institution" hidden href="/institution/{article_id}">Sign in via your Institution</a>'
                f'<a href="{pdf_url}">PDF</a>'
            )
        elif science and not allowed:
            access_label = "Check Access" if article_id == "science.first" else "Get Access"
            body = (
                f'<a href="/institution/{article_id}">{access_label}</a>'
                f'<a href="{pdf_url}">PDF</a>'
            )
        elif not allowed:
            target = ' target="_blank"' if article_id == "popup" else ""
            body = (
                "<p>This is a preview of subscription content</p>"
                f'<a href="/institution/{article_id}"{target}>Access through your institution</a>'
            )
        elif article_id == "button":
            meta = ""
            body = f"""<button onclick="location.href='{pdf_url}'">Download PDF</button>"""
        else:
            badge = "<p>Open access</p>" if article_id in {"public", "science.open"} else ""
            body = f'{badge}<a href="{pdf_url}">Download PDF</a>'
        access = "Yes" if allowed else "No"
        html = f'<meta name="access" content="{access}">{meta}<main>{body}</main>'
        self.reply(200, "text/html", html.encode())

    def reply(self, status, content_type, data, attachment=False, *, cf_mitigated=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if attachment:
            self.send_header("Content-Disposition", 'attachment; filename="article.pdf"')
        if cf_mitigated:
            self.send_header("cf-mitigated", cf_mitigated)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name)
        self.profile = root / "profile"
        self.output = root / "downloads"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        self.server.hits = Counter()
        self.server.pdf = make_pdf()
        self.server.session = "first"
        self.server.persist_cookie = True
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        for publisher in ("nature", "science", "aps", "springer"):
            for module in ("resolver", publisher):
                parser = self.local_springer_path if publisher == "springer" else self.local_path
                patcher = patch(f"nature_downloader.{module}.{publisher}_path", parser)
                patcher.start()
                self.addCleanup(patcher.stop)
        for module in ("resolver", "iopscience"):
            patcher = patch(f"nature_downloader.{module}.iop_path", self.local_path)
            patcher.start()
            self.addCleanup(patcher.stop)
        for module in ("resolver", "aip"):
            patcher = patch(f"nature_downloader.{module}.aip_path", self.local_path)
            patcher.start()
            self.addCleanup(patcher.stop)
        for module in ("resolver", "pnas"):
            patcher = patch(f"nature_downloader.{module}.pnas_path", self.local_path)
            patcher.start()
            self.addCleanup(patcher.stop)

    def local_path(self, url):
        if url.startswith(f"{self.origin}/"):
            return urlsplit(url).path
        return None

    def local_springer_path(self, url):
        path = self.local_path(url)
        return unquote(path) if path is not None else None

    def run_article(self, context, article_id, confirmation=None, timeout=10):
        return process_article(
            context,
            self.origin + article_path(article_id),
            self.output,
            confirmation or self.unexpected_prompt,
            timeout,
        )

    def unexpected_prompt(self):
        self.fail("This article should not prompt for authentication")

    def test_sciencedirect_reader_downloads_after_manual_login_and_reuses_it_after_restart(self):
        url = self.origin + SD_ARTICLE_ROUTE
        with (
            patch("nature_downloader.resolver.sciencedirect_path", self.local_path),
            patch("nature_downloader.sciencedirect.sciencedirect_path", self.local_path),
            patch("nature_downloader.sciencedirect._is_pdf_asset",
                  side_effect=lambda candidate, article: candidate == self.origin + SD_ASSET_ROUTE),
            sync_playwright() as playwright,
        ):
            def launch():
                return playwright.chromium.launch_persistent_context(self.profile, headless=False, no_viewport=True)

            with launch() as context:
                with (
                    patch("nature_downloader.browser.browser_publisher", return_value="ScienceDirect"),
                    patch("nature_downloader.browser.elsevier_linkinghub_pii",
                          side_effect=lambda candidate: SD_PII if candidate == self.origin + SD_LINKING_ROUTE else None),
                ):
                    article_page = context.pages[0]
                    visit(article_page, self.origin + SD_LINKING_ROUTE)
                    self.assertEqual(article_page.url, url)
                with self.assertRaises(AuthenticationRequired):
                    process_article(context, url, self.output, self.unexpected_prompt, None)
                self.assertEqual(self.server.hits[SD_PDF_ROUTE], 0)

                def authenticate():
                    context.pages[-1].get_by_role("link", name="Sign in", exact=True).click()
                    return False

                result = process_article(context, url, self.output, authenticate, 10)
                self.assertEqual(result.name, f"sciencedirect-{SD_PII}.pdf")
                self.assertEqual(result.read_bytes(), self.server.pdf)
            self.server.sd_path = SD_PDF_ROUTE.removesuffix("ft")
            with launch() as context:
                result = process_article(context, url, self.output, self.unexpected_prompt, None)
                self.assertEqual(result.read_bytes(), self.server.pdf)
                self.assertGreater(self.server.hits[self.server.sd_path], 0)
                self.assertEqual(self.server.hits["/science/article/pii/S0304397501003759/pdfft"], 0)
                self.server.sd_rate_limited = True
                with self.assertRaises(RateLimited):
                    process_article(context, url, self.output, self.unexpected_prompt, None)
                self.assertEqual(list(self.output.iterdir()), [result])
                self.assertEqual(result.read_bytes(), self.server.pdf)

    def test_sciencedirect_batch_reuses_native_preference_and_recovers_pdf_network(self):
        manifest=Path(self.profile).parent/'sd-urls.txt'
        url=self.origin+SD_ARTICLE_ROUTE
        manifest.write_text(url+'\n'+url+'\n',encoding='utf-8')
        interrupted=False
        def delivery(route):
            nonlocal interrupted
            if not interrupted:
                interrupted=True;route.abort('connectionreset')
            else:route.continue_()
        with (
            patch('nature_downloader.resolver.sciencedirect_path',self.local_path),
            patch('nature_downloader.sciencedirect.sciencedirect_path',self.local_path),
            patch('nature_downloader.sciencedirect._is_pdf_asset',side_effect=lambda candidate,article:candidate==self.origin+SD_ASSET_ROUTE),
            patch('nature_downloader.batch.resolve_input',side_effect=lambda value:value),
            sync_playwright() as playwright,
            playwright.chromium.launch_persistent_context(self.profile,headless=False) as context,
            patch('nature_downloader.batch.browser_session',return_value=nullcontext(context)) as session,
            patch('nature_downloader.pdf_viewer.set_pdf_download_preference',wraps=set_pdf_download_preference) as preference,
            redirect_stdout(StringIO()) as stdout,
        ):
            context.add_cookies([dict(name='sd_verified',value='yes',url=self.origin)])
            context.route('**'+SD_ASSET_ROUTE,delivery)
            self.assertEqual(run_batch(manifest,self.output,10),0,stdout.getvalue())
            result=json.loads(stdout.getvalue())
            self.assertEqual((result['downloaded'],result['network_recovered_articles']),(2,1))
            session.assert_called_once_with(publisher='ScienceDirect')
            self.assertEqual(preference.call_count,2)
            report=json.loads(Path(result['report_path']).read_text(encoding='utf-8'))
            for item in report['results']:
                self.assertEqual(Path(item['path']).read_bytes(),self.server.pdf)
                self.assertEqual(item['metrics']['pdf_attempts'][-1]['transport'],'cloakbrowser_native')
            hits=dict(self.server.hits)
            with redirect_stdout(StringIO()) as resumed_stdout:
                self.assertEqual(run_batch(manifest,self.output,10,resume=True),0,resumed_stdout.getvalue())
            resumed=json.loads(resumed_stdout.getvalue())
            self.assertEqual((resumed['reused_files'],resumed['new_downloads']),(2,0))
            self.assertEqual(dict(self.server.hits),hits)
            session.assert_called_once()

    def test_sciencedirect_wrong_doi_stops_before_pdf_request(self):
        with (
            patch('nature_downloader.resolver.sciencedirect_path',self.local_path),
            patch('nature_downloader.sciencedirect.sciencedirect_path',self.local_path),
            sync_playwright() as playwright,playwright.chromium.launch() as browser,
        ):
            context=browser.new_context()
            context.add_cookies([dict(name='sd_verified',value='yes',url=self.origin)])
            with self.assertRaisesRegex(TaskError,'DOI'):
                process_article(context,self.origin+SD_ARTICLE_ROUTE,self.output,self.unexpected_prompt,None,
                                expected_doi='10.1016/wrong')
            self.assertEqual(self.server.hits[SD_PDF_ROUTE],0)

    def test_login_resumes_and_persists_until_server_expiry(self):
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                self.assertEqual(self.run_article(context, "public").read_bytes(), self.server.pdf)

                def authenticate_in_original_tab():
                    self.assertEqual(self.server.hits["/articles/first.pdf"], 0)
                    context.pages[-1].get_by_role("link", name="Access through your institution").click()
                    return False

                self.assertEqual(
                    self.run_article(context, "first", authenticate_in_original_tab).read_bytes(),
                    self.server.pdf,
                )
                self.assertEqual(self.run_article(context, "second").read_bytes(), self.server.pdf)
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                self.assertEqual(self.run_article(context, "third").read_bytes(), self.server.pdf)
                self.server.session = "renewed"

                def authenticate_in_another_tab():
                    self.assertEqual(self.server.hits["/articles/expired.pdf"], 0)
                    tab = context.new_page()
                    tab.goto(f"{self.origin}/institution/expired")
                    tab.close()
                    return True

                self.assertEqual(
                    self.run_article(context, "expired", authenticate_in_another_tab).read_bytes(),
                    self.server.pdf,
                )
        self.assertEqual(self.server.hits["/institution/first"], 1)
        self.assertEqual(self.server.hits["/institution/second"], 0)
        self.assertEqual(self.server.hits["/institution/third"], 0)
        self.assertEqual(self.server.hits["/institution/expired"], 1)

    def test_session_cookie_survives_browser_restart(self):
        self.server.persist_cookie = False
        launch = BrowserType.launch_persistent_context

        def launch_headless(browser_type, **kwargs):
            kwargs["headless"] = True
            return launch(browser_type, channel="chromium", **kwargs)

        with (
            patch("nature_downloader.browser.PROFILE_DIR", self.profile),
            patch.object(BrowserType, "launch_persistent_context", launch_headless),
        ):
            with browser_session() as context:
                page = context.new_page()
                page.goto(f"{self.origin}/institution/first")
                page.close()
            with browser_session() as context:
                self.assertEqual(self.run_article(context, "second").read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits["/institution/first"], 1)
        self.assertEqual(self.server.hits["/institution/second"], 0)

    def test_science_check_access_precedes_pdf_and_reuses_login(self):
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                self.assertEqual(self.run_article(context, "science.open").read_bytes(), self.server.pdf)

                def authenticate():
                    self.assertEqual(self.server.hits["/doi/pdf/10.1126/science.first"], 0)
                    context.pages[-1].get_by_role("link", name="Check Access").click()
                    return False

                first = self.run_article(context, "science.first", authenticate)
                self.assertEqual(first.name, "science.first.pdf")
                self.assertEqual(first.read_bytes(), self.server.pdf)
                self.assertEqual(self.run_article(context, "science.second").read_bytes(), self.server.pdf)
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                self.assertEqual(self.run_article(context, "science.third").read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits["/institution/science.first"], 1)
        self.assertEqual(self.server.hits["/institution/science.second"], 0)
        self.assertEqual(self.server.hits["/institution/science.third"], 0)

    def test_iopscience_saves_inline_pdf_and_reuses_manual_login(self):
        pdf_route = f"{article_path(IOP_SUBSCRIBED)}/pdf"
        epl_pdf_route = f"{article_path(EPL_SUBSCRIBED)}/pdf"
        url = self.origin + article_path(IOP_SUBSCRIBED)
        login_route = f"/institution-login/{IOP_SUBSCRIBED}"
        login_url = self.origin + login_route
        with (
            sync_playwright() as playwright,
            patch.dict("nature_downloader.workflow.INSTITUTION_LOGIN_URLS", {"IOPscience": lambda article: login_url}),
        ):
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                self.assertEqual(self.run_article(context, IOP_OPEN).read_bytes(), self.server.pdf)
                self.assertEqual(self.run_article(context, EPL_OPEN).read_bytes(), self.server.pdf)
                with self.assertRaises(AuthenticationRequired):
                    self.run_article(context, EPL_SUBSCRIBED, timeout=None)

                with (
                    patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
                    patch("nature_downloader.__main__.resolve_input", return_value=url),
                    redirect_stdout(StringIO()) as stdout,
                ):
                    self.assertEqual(run_agent(url, self.output, None), 2)
                    result = json.loads(stdout.getvalue())
                    self.assertEqual(result["code"], "authentication_required")
                    self.assertEqual(result["login_url"], login_url)
                self.assertEqual(self.server.hits[login_route], 0)
                self.assertEqual(self.server.hits[pdf_route], 0)
                self.assertEqual(self.server.hits[epl_pdf_route], 0)

                def authenticate():
                    login = context.pages[-1]
                    self.assertEqual(login.url, login_url)
                    login.get_by_role("link", name="Login via OpenAthens/Shibboleth").click()
                    return False

                self.assertEqual(self.run_article(context, IOP_SUBSCRIBED, authenticate).read_bytes(), self.server.pdf)
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                self.assertEqual(self.run_article(context, IOP_SUBSCRIBED).read_bytes(), self.server.pdf)
                self.assertEqual(self.run_article(context, EPL_SUBSCRIBED).read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits[login_route], 1)
        self.assertEqual(self.server.hits[pdf_route], 2)
        self.assertEqual(self.server.hits[epl_pdf_route], 1)

    def test_aip_agent_waits_for_browser_verification_and_saves_the_original_pdf(self):
        url = self.origin + AIP_ARTICLE_ROUTE

        def complete_test_verification(page):
            verification = page.get_by_role("link", name="Complete test verification")
            if verification.is_visible():
                verification.click()

        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile, headless=False) as context:
                with (
                    patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
                    patch("nature_downloader.__main__.resolve_input", return_value=url),
                ):
                    with redirect_stdout(StringIO()) as stdout:
                        self.assertEqual(run_agent(url, self.output, None), 2)
                    self.assertEqual(json.loads(stdout.getvalue())["code"], "browser_verification_required")
                    self.assertEqual(self.server.hits[AIP_PDF_ROUTE], 0)
                    with patch.object(Page, "bring_to_front", complete_test_verification), redirect_stdout(StringIO()) as stdout:
                        self.assertEqual(run_agent(url, self.output, 10), 0)
                    self.assertEqual(json.loads(stdout.getvalue())["path"], str(self.output / "aip-3336094.pdf"))
                    self.assertEqual((self.output / "aip-3336094.pdf").read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits[AIP_PDF_ROUTE], 1)
        self.assertEqual(self.server.hits["/aip/apq/article-pdf/doi/10.1063/5.0239624/other.pdf"], 0)

    def test_pnas_agent_downloads_the_public_main_pdf_despite_an_institutional_login_link(self):
        url = self.origin + PNAS_ARTICLE_ROUTE
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                with (
                    patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
                    patch("nature_downloader.__main__.resolve_input", return_value=url),
                    redirect_stdout(StringIO()) as stdout,
                ):
                    self.assertEqual(run_agent(url, self.output, None), 0)
                target = self.output / "pnas.1714936115.pdf"
                self.assertEqual(json.loads(stdout.getvalue()), {"status": "ok", "path": str(target)})
                self.assertEqual(target.read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits[PNAS_PDF_ROUTE], 1)
        self.assertEqual(self.server.hits[PNAS_SUPPLEMENT_ROUTE], 0)
        self.assertEqual(self.server.hits["/action/ssostart"], 0)

    def test_optica_cookie_dialog_early_and_late(self):
        from nature_downloader.optica import _click_control, OpticaAdapter
        from nature_downloader.resolver import Article
        banner = """<div class="consent-studio" style="position:fixed;inset:0;z-index:9;background:white">
          <div role="dialog" class="consent-banner cookie-banner">
          <div id="ConsentStudioConsentModalTitle">Our website uses cookies</div>
          <button onclick="window.rejections++;this.closest('.consent-studio').remove()">Reject all</button>
          <button onclick="window.other++">Accept all</button></div></div>"""
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            url = "https://opg.optica.org/oe/abstract.cfm?uri=oe-34-19-35686"
            page.route("**/*",lambda route:route.fulfill(content_type="text/html",body="""
                <button id="pdf" onclick="window.clicks++">PDF Article</button>
                <button onclick="window.other++">Reject all</button>
                <script>window.clicks=window.other=window.rejections=0</script>""" + banner))
            page.goto(url)
            adapter = OpticaAdapter()
            adapter.inspect(page,Article("optica-oe-34-19-35686",url,"Optica Publishing Group"))
            self.assertEqual(page.evaluate("window.rejections"),1)
            page.evaluate("""html => {
                document.querySelector('#pdf').disabled=true;
                setTimeout(() => {
                    document.body.insertAdjacentHTML('beforeend',html);
                    document.querySelector('#pdf').disabled=false;
                },120)
            }""",banner)
            _click_control(page,page.locator("#pdf"),4000)
            self.assertEqual(page.evaluate("[window.rejections,window.clicks,window.other]"),[2,1,0])
            self.assertEqual(page._optica_cookie_rejections,2)
            page.goto("https://example.org/other")
            adapter.inspect(page,Article("optica-oe-34-19-35686",url,"Optica Publishing Group"))
            self.assertEqual(page.evaluate("window.rejections"),0)
            browser.close()

    def test_optica_blocked_pdf_control_is_distinct_from_network_timeout(self):
        from nature_downloader.pdf_viewer import wait_for_pdf_response, PDFControlBlocked
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content('<button id="pdf">PDF</button><div style="position:fixed;inset:0">Overlay</div>')
            button = page.locator("#pdf")
            metrics = {}
            with self.assertRaises(PDFControlBlocked):
                wait_for_pdf_response(page,button,"Optica Publishing Group",lambda _:False,lambda _:False,
                                      None,activate=lambda:button.click(timeout=550),
                                      network_errors=True,metrics=metrics)
            self.assertTrue(metrics["optica_pdf_click_error"])
            self.assertFalse(metrics["optica_pdf_request_seen"])
            browser.close()

    def test_optica_agent_checks_entitlement_and_reads_the_original_publisher_pdf(self):
        open_url = self.origin + OPTICA_OPEN_ARTICLE
        sub_url = self.origin + OPTICA_SUB_ARTICLE
        with (
            patch("nature_downloader.resolver.optica_path", self.local_path),
            patch("nature_downloader.optica.optica_path", self.local_path),
            patch("nature_downloader.browser._is_optica_verification",
                  side_effect=lambda url: url == self.origin + "/optica-browser-verification"),
            sync_playwright() as playwright,
        ):
            def launch():
                return playwright.chromium.launch_persistent_context(self.profile, headless=False)

            with launch() as context:
                self.server.optica_verification = True
                with (
                    patch("nature_downloader.__main__.resolve_input", return_value=open_url),
                    patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
                    redirect_stdout(StringIO()) as stdout,
                ):
                    self.assertEqual(run_agent(open_url, self.output, None), 2)
                    self.assertEqual(json.loads(stdout.getvalue())["code"], "browser_verification_required")
                self.assertEqual(self.server.hits[OPTICA_OPEN_PDF], 0)
                self.server.optica_verification = False
                with (
                    patch("nature_downloader.__main__.resolve_input", return_value=open_url),
                    patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
                    redirect_stdout(StringIO()) as stdout,
                ):
                    self.assertEqual(run_agent(open_url, self.output, None), 0)
                    result = json.loads(stdout.getvalue())
                    self.assertEqual(Path(result["path"]).read_bytes(), self.server.pdf)
                self.assertEqual(self.server.hits[OPTICA_SUPPLEMENT], 0)
                with self.assertRaises(AuthenticationRequired):
                    process_article(context, sub_url, self.output, self.unexpected_prompt, None)
                self.assertEqual(self.server.hits[OPTICA_SUB_PDF], 0)
                self.assertEqual(self.server.hits["/optica-login"], 0)

                def authenticate():
                    context.pages[-1].get_by_role("link", name="Institutional Login").click()
                    return False

                result = process_article(context, sub_url, self.output, authenticate, 10)
                self.assertEqual(result.name, f"optica-{OPTICA_SUB_URI}.pdf")
                self.assertEqual(result.read_bytes(), self.server.pdf)
            with launch() as context:
                result = process_article(context, sub_url, self.output, self.unexpected_prompt, None)
                self.assertEqual(result.read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits["/optica-institution"], 1)
        self.assertEqual(self.server.hits[OPTICA_SUB_PDF], 2)

    def test_optica_batch_reuses_preference_and_recovers_native_pdf_connection(self):
        urls=[self.origin+OPTICA_OPEN_ARTICLE,self.origin+OPTICA_SUB_ARTICLE]
        manifest=Path(self.profile).parent/"optica-urls.txt"
        manifest.write_text("\n".join(urls),encoding="utf-8")
        interrupted=False
        def delivery(route):
            nonlocal interrupted
            if not interrupted:
                interrupted=True
                route.abort("connectionreset")
            else:
                route.continue_()
        with (
            patch("nature_downloader.resolver.optica_path",self.local_path),
            patch("nature_downloader.optica.optica_path",self.local_path),
            patch("nature_downloader.batch.resolve_input",side_effect=lambda value:value),
            sync_playwright() as playwright,
            playwright.chromium.launch_persistent_context(self.profile,headless=False) as context,
            patch("nature_downloader.batch.browser_session",return_value=nullcontext(context)) as session,
            patch("nature_downloader.pdf_viewer.set_pdf_download_preference",wraps=set_pdf_download_preference) as preference,
            redirect_stdout(StringIO()) as stdout,
        ):
            context.add_cookies([dict(name="optica_verified",value="yes",url=self.origin)])
            restored_tabs=list(context.pages)+[context.new_page()]
            context.route("**/directpdfaccess/**",delivery)
            self.assertEqual(run_batch(manifest,self.output,10),0,stdout.getvalue())
            result=json.loads(stdout.getvalue())
            self.assertEqual((result["downloaded"],result["network_recovered_articles"]),(2,1))
            session.assert_called_once_with(publisher="Optica Publishing Group")
            self.assertEqual(preference.call_count,2)
            report=json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
            self.assertTrue(all(tab.is_closed() for tab in restored_tabs))
            self.assertEqual(report['metrics']['restored_tabs_closed'],len(restored_tabs))
            for item in report["results"]:
                self.assertEqual(Path(item["path"]).read_bytes(),self.server.pdf)
                self.assertIn("uri=",item["metrics"]["article_url"])
                self.assertEqual(item["metrics"]["pdf_attempts"][-1]["transport"],"cloakbrowser_native")
        self.assertEqual(self.server.hits[OPTICA_SUPPLEMENT],0)

    def test_optica_alternating_tabs_preserve_pdf_identity_and_cleanup(self):
        from nature_downloader.batch import execute_batch
        open_url = self.origin + OPTICA_OPEN_ARTICLE
        sub_url = self.origin + OPTICA_SUB_ARTICLE
        writer = PdfWriter()
        writer.add_blank_page(width=320, height=200)
        stream = BytesIO()
        writer.write(stream)
        alternate = stream.getvalue()
        self.assertNotEqual(self.server.pdf, alternate)
        with (
            patch("nature_downloader.resolver.optica_path", self.local_path),
            patch("nature_downloader.optica.optica_path", self.local_path),
            patch("nature_downloader.batch.resolve_input", side_effect=lambda value:value),
            patch.dict("os.environ", {"PAPER_LIBRARIAN_OPTICA_TABS":"compare"}),
            sync_playwright() as playwright,
            playwright.chromium.launch_persistent_context(self.profile, headless=False) as context,
            patch("nature_downloader.batch.browser_session", return_value=nullcontext(context)),
        ):
            context.add_cookies([dict(name="optica_verified", value="yes", url=self.origin)])
            context.route("**/directpdfaccess/session/" + OPTICA_SUB_URI + ".pdf",
                          lambda route: route.fulfill(content_type="application/pdf", body=alternate))
            for order in ([open_url, sub_url], [sub_url, open_url]):
                folder = self.output / ("open-first" if order[0] == open_url else "subscription-first")
                code, _, report = execute_batch(order, folder, None)
                self.assertEqual(code, 0, report)
                self.assertEqual([r["metrics"]["tab_mode"] for r in report["results"]], ["new", "reuse"])
                for row in report["results"]:
                    self.assertEqual(Path(row["path"]).read_bytes(),
                                     alternate if row["url"] == sub_url else self.server.pdf)
                self.assertEqual([p.url for p in context.pages], ["about:blank"])
        self.assertEqual(self.server.hits[OPTICA_SUPPLEMENT], 0)

    def test_optica_wrong_doi_is_rejected_before_pdf_request(self):
        with (
            patch("nature_downloader.resolver.optica_path",self.local_path),
            patch("nature_downloader.optica.optica_path",self.local_path),
            sync_playwright() as playwright,
            playwright.chromium.launch() as browser,
            browser.new_context() as context,
        ):
            with self.assertRaises(TaskError):
                process_article(context,self.origin+OPTICA_OPEN_ARTICLE,self.output,self.unexpected_prompt,None,
                                expected_doi="10.1364/OL.417851")
        self.assertEqual(self.server.hits[OPTICA_OPEN_PDF],0)

    def test_quantum_agent_uses_only_the_articles_official_pdf(self):
        url = self.origin + QUANTUM_ARTICLE
        with (
            patch("nature_downloader.resolver.quantum_path", self.local_path),
            patch("nature_downloader.quantum.quantum_path", self.local_path),
            sync_playwright() as playwright,
            playwright.chromium.launch() as browser,
            browser.new_context() as context,
            patch("nature_downloader.__main__.resolve_input", return_value=url),
            patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
        ):
            with redirect_stdout(StringIO()) as stdout:
                self.assertEqual(run_agent(url, self.output, None), 0)
                result = Path(json.loads(stdout.getvalue())["path"])
                self.assertEqual(result.name, f"{QUANTUM_ID}.pdf")
                self.assertEqual(result.read_bytes(), self.server.pdf)
            failed_output = self.output / "failed"
            for status, code in ((403, "access_denied"), (429, "rate_limited"), (200, "download_failed")):
                self.server.quantum_status = status
                self.server.quantum_html = True
                with self.subTest(status=status), redirect_stdout(StringIO()) as stdout:
                    self.assertEqual(run_agent(url, failed_output, None), 1)
                    self.assertEqual(json.loads(stdout.getvalue())["code"], code)
            self.assertFalse(failed_output.exists())
        self.assertEqual(self.server.hits[QUANTUM_PDF], 4)
        self.assertEqual(self.server.hits[QUANTUM_OTHER_PDF], 0)

    def test_ieee_agent_saves_the_embedded_pdf_and_reuses_institutional_login(self):
        open_url = f"{self.origin}/document/{IEEE_OPEN_ID}/"
        sub_url = f"{self.origin}/document/{IEEE_SUB_ID}/"
        sub_reader = f"/stamp/stamp.jsp?tp=&arnumber={IEEE_SUB_ID}"
        login_url = self.origin + "/ieee-login"
        with (
            patch("nature_downloader.resolver.ieee_path", self.local_path),
            patch("nature_downloader.ieee.ieee_path", self.local_path),
            patch("nature_downloader.workflow.INSTITUTION_LOGIN_URLS", {"IEEE Xplore": lambda article: login_url}),
            sync_playwright() as playwright,
        ):
            def launch():
                return playwright.chromium.launch_persistent_context(self.profile, headless=False)

            with launch() as context:
                with (
                    patch("nature_downloader.__main__.resolve_input", return_value=open_url),
                    patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
                    redirect_stdout(StringIO()) as stdout,
                ):
                    status = run_agent(open_url, self.output, None)
                    self.assertEqual(status, 0, stdout.getvalue())
                    file = Path(json.loads(stdout.getvalue())["path"])
                    self.assertEqual(file.name, f"ieee-{IEEE_OPEN_ID}.pdf")
                    self.assertEqual(file.read_bytes(), self.server.pdf)
                with self.assertRaises(AuthenticationRequired) as blocked:
                    process_article(context, sub_url, self.output, self.unexpected_prompt, None)
                self.assertEqual(blocked.exception.login_url, login_url)
                self.assertEqual(self.server.hits[sub_reader], 0)
                self.assertEqual(self.server.hits["/ieee-login"], 0)

                def authenticate():
                    context.pages[-1].get_by_role("link", name="Test university").click()
                    return False

                file = process_article(context, sub_url, self.output, authenticate, 10)
                self.assertEqual(file.name, f"ieee-{IEEE_SUB_ID}.pdf")
                self.assertEqual(file.read_bytes(), self.server.pdf)
            with launch() as context:
                file = process_article(context, sub_url, self.output, self.unexpected_prompt, None)
                self.assertEqual(file.read_bytes(), self.server.pdf)
                self.server.ieee_session = "renewed"
                with self.assertRaises(AuthenticationRequired):
                    process_article(context, sub_url, self.output, self.unexpected_prompt, None)
        self.assertEqual(self.server.hits["/stamp/stamp.jsp?arnumber=9999999"], 0)
        self.assertEqual(self.server.hits["/ieee-confirm"], 1)
        self.assertEqual(self.server.hits[sub_reader], 2)

    def test_oxford_agent_downloads_open_and_subscription_pdfs_with_session_reuse(self):
        open_url = self.origin + OXFORD_OPEN_ARTICLE
        sub_url = self.origin + OXFORD_SUB_ARTICLE
        with (
            patch("nature_downloader.resolver.oxford_path", self.local_path),
            patch("nature_downloader.oxford.oxford_path", self.local_path),
            sync_playwright() as playwright,
        ):
            def launch():
                return playwright.chromium.launch_persistent_context(self.profile, headless=False)

            with launch() as context:
                with (
                    patch("nature_downloader.__main__.resolve_input", return_value=open_url),
                    patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
                    redirect_stdout(StringIO()) as stdout,
                ):
                    self.assertEqual(run_agent(open_url, self.output, None), 0)
                    result = Path(json.loads(stdout.getvalue())["path"])
                    self.assertEqual(result.name, "oxford-6769862.pdf")
                    self.assertEqual(result.read_bytes(), self.server.pdf)
                with self.assertRaises(AuthenticationRequired):
                    process_article(context, sub_url, self.output, self.unexpected_prompt, None)
                self.assertEqual(self.server.hits[OXFORD_SUB_PDF], 0)
                self.assertEqual(self.server.hits["/oxford-discovery"], 0)
                self.server.oxford_challenge_after_login = True

                def authenticate():
                    tab = context.pages[-1]
                    verification = tab.get_by_role("link", name="Complete browser verification")
                    if verification.is_visible():
                        self.assertEqual(self.server.hits[OXFORD_SUB_PDF], 0)
                        verification.click()
                    else:
                        tab.get_by_role("link", name="Test university").click()
                    return False

                result = process_article(context, sub_url, self.output, authenticate, 10)
                self.assertEqual(result.name, "oxford-9002730.pdf")
                self.assertEqual(result.read_bytes(), self.server.pdf)
            with launch() as context:
                result = process_article(context, sub_url, self.output, self.unexpected_prompt, None)
                self.assertEqual(result.read_bytes(), self.server.pdf)
                self.server.oxford_session = "renewed"
                with self.assertRaises(AuthenticationRequired):
                    process_article(context, sub_url, self.output, self.unexpected_prompt, None)
                failed_output = self.output / "failed"
                self.server.oxford_pdf_limited = True
                with self.assertRaises(RateLimited):
                    process_article(context, open_url, failed_output, self.unexpected_prompt, None)
                self.server.oxford_pdf_limited = False
                self.server.pdf = b"Not a valid PDF"
                with self.assertRaises(TaskError):
                    process_article(context, open_url, failed_output, self.unexpected_prompt, None)
                self.assertFalse(any(failed_output.glob("*.pdf")))
        self.assertEqual(self.server.hits[OXFORD_OTHER_PDF], 0)
        self.assertEqual(self.server.hits["/oxford-institution"], 1)
        self.assertEqual(self.server.hits["/oxford-verify"], 1)
        self.assertEqual(self.server.hits[OXFORD_SUB_PDF], 2)

    def test_arxiv_workflow_downloads_only_the_requested_version(self):
        url = self.origin + ARXIV_TEST_ABS
        with (
            patch("nature_downloader.resolver.arxiv_path", self.local_path),
            sync_playwright() as playwright,
            playwright.chromium.launch_persistent_context(self.profile) as context,
        ):
            blank = context.pages[0]
            self.server.arxiv_pdf_href = "/pdf/2503.14712v2"
            with self.assertRaisesRegex(TaskError, "请求版本相符"):
                process_article(context, url, self.output, self.unexpected_prompt, None)
            self.assertEqual(self.server.hits["/pdf/2503.14712v2"], 0)
            self.assertEqual(context.pages, [blank])

            self.server.arxiv_pdf_href = ARXIV_TEST_PDF
            self.server.arxiv_redirect_pdf = True
            with self.assertRaisesRegex(TaskError, "PDF 入口发生重定向"):
                process_article(context, url, self.output, self.unexpected_prompt, None)
            self.assertEqual(self.server.hits["/pdf/2503.14712v2"], 0)
            self.assertEqual(context.pages, [blank])

            self.server.arxiv_redirect_pdf = False
            path = process_article(context, url, self.output, self.unexpected_prompt, None)
            self.assertEqual(path.name, f"arxiv-{ARXIV_TEST_ID}.pdf")
            self.assertEqual(path.read_bytes(), self.server.pdf)
            self.assertEqual(context.pages, [blank])

    def test_wiley_agent_reads_the_matching_pdf_from_the_publisher_preview(self):
        open_url = self.origin + WILEY_OPEN_ARTICLE
        sub_url = self.origin + WILEY_SUB_ARTICLE
        with (
            patch("nature_downloader.resolver.wiley_path", self.local_path),
            patch("nature_downloader.wiley.wiley_path", self.local_path),
            sync_playwright() as playwright,
        ):
            def launch():
                return playwright.chromium.launch_persistent_context(self.profile, headless=False)

            with launch() as context:
                with (
                    patch("nature_downloader.__main__.resolve_input", return_value=open_url),
                    patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
                    redirect_stdout(StringIO()) as stdout,
                ):
                    self.assertEqual(run_agent(open_url, self.output, None), 0)
                    self.assertEqual(Path(json.loads(stdout.getvalue())["path"]).read_bytes(), self.server.pdf)
                with self.assertRaises(AuthenticationRequired):
                    process_article(context, sub_url, self.output, self.unexpected_prompt, None)
                self.assertEqual(self.server.hits[f"/doi/pdf/{WILEY_SUB_DOI}"], 0)
                self.assertEqual(self.server.hits["/wiley-institution"], 0)

                def authenticate():
                    context.pages[-1].get_by_role("link", name="Test university").click()
                    return False

                result = process_article(context, sub_url, self.output, authenticate, 10)
                self.assertEqual(result.read_bytes(), self.server.pdf)
            with launch() as context:
                result = process_article(context, sub_url, self.output, self.unexpected_prompt, None)
                self.assertEqual(result.read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits["/wiley-institution"], 1)
        self.assertEqual(self.server.hits["/doi/pdf/10.1002/que2.000"], 0)
        self.assertEqual(self.server.hits["/action/ssostart"], 1)

    def test_wiley_uses_the_authorized_book_catalog_for_the_exact_chapter(self):
        url = self.origin + WILEY_CHAPTER_ARTICLE
        catalog = f"/doi/book/{WILEY_BOOK_DOI}"
        reader = f"/doi/epdf/{WILEY_CHAPTER_DOI}"
        with (
            patch("nature_downloader.resolver.wiley_path", self.local_path),
            patch("nature_downloader.wiley.wiley_path", self.local_path),
            sync_playwright() as playwright,
            playwright.chromium.launch_persistent_context(self.profile, headless=False) as context,
        ):
            with self.assertRaises(AuthenticationRequired):
                process_article(context, url, self.output, self.unexpected_prompt, None)
            self.assertEqual(self.server.hits[catalog], 0)
            context.add_cookies([{"name": "wiley_verified", "value": "yes", "url": self.origin}])
            blank = context.pages[0]
            result = process_article(context, url, self.output, self.unexpected_prompt, None)
            self.assertEqual(result.read_bytes(), self.server.pdf)
            self.assertEqual(context.pages, [blank])

            self.server.wiley_chapter_missing = True
            with self.assertRaisesRegex(TaskError, "没有找到该章节"):
                process_article(context, url, self.output, self.unexpected_prompt, None)
            self.assertEqual(context.pages, [blank])
            self.assertEqual(self.server.hits[reader], 1)

            self.server.wiley_chapter_missing = False
            self.server.wiley_chapter_denied = True
            with self.assertRaises(AccessStopped):
                process_article(context, url, self.output, self.unexpected_prompt, None)
            self.assertEqual(context.pages, [blank])
            self.assertEqual(self.server.hits[reader], 2)
        self.assertEqual(self.server.hits[f"/doi/pdf/{WILEY_BOOK_DOI}"], 0)
        self.assertEqual(self.server.hits[f"/doi/epdf/{WILEY_BOOK_DOI}.ch12"], 0)

    def test_aps_agent_reports_authentication_then_returns_verified_pdf_path(self):
        article_id = "aps-revmodphys.83.33"
        url = self.origin + article_path(article_id)
        pdf_route = "/rmp/pdf/10.1103/revmodphys.83.33"
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                with (
                    patch("nature_downloader.__main__.browser_session", return_value=nullcontext(context)),
                    patch("nature_downloader.__main__.resolve_input", side_effect=lambda value: value),
                ):
                    stdout = StringIO()
                    with redirect_stdout(stdout):
                        self.assertEqual(run_agent(url, self.output, None), 2)
                    self.assertEqual(json.loads(stdout.getvalue())["code"], "authentication_required")
                    self.assertEqual(self.server.hits[pdf_route], 0)

                    tab = context.new_page()
                    tab.goto(url)
                    tab.get_by_role("button", name="Sign in", exact=True).click()
                    tab.get_by_role("link", name="Sign in via your Institution", exact=True).click()
                    tab.close()
                    stdout = StringIO()
                    with redirect_stdout(stdout):
                        self.assertEqual(run_agent(url, self.output, None), 0)
                    result = json.loads(stdout.getvalue())
                    target = self.output / f"{article_id}.pdf"
                    self.assertEqual(result, {"status": "ok", "path": str(target)})
                    self.assertEqual(target.read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits[pdf_route], 1)

    def test_aps_batch_waits_for_verification_then_downloads_in_one_session(self):
        urls = [self.origin + article_path(f"aps-{doi}") for doi in ("revmodphys.83.33", "revmodphys.92.025002")]
        manifest = Path(self.profile).parent / "aps-urls.txt"
        manifest.write_text("\n".join(urls), encoding="utf-8")
        self.server.aps_challenge = True
        bring_to_front = Page.bring_to_front

        def verify(page):
            bring_to_front(page)
            link = page.get_by_role("link", name="Complete APS verification")
            if link.is_visible():
                link.click()

        with (
            sync_playwright() as playwright,
            playwright.chromium.launch() as browser,
            browser.new_context() as context,
            patch("nature_downloader.batch.resolve_input", side_effect=lambda value: value),
            patch("nature_downloader.batch.browser_session", return_value=nullcontext(context)) as session,
            patch.object(Page, "bring_to_front", verify),
            redirect_stdout(StringIO()) as stdout,
        ):
            self.assertEqual(run_batch(manifest, self.output, 10), 0, stdout.getvalue())
            result = json.loads(stdout.getvalue())
            self.assertEqual((result["total"], result["downloaded"], result["coverage"]), (2, 2, 1.0))
            self.assertIsNotNone(result["post_auth_seconds"])
            self.assertLessEqual(result["post_auth_seconds"], result["elapsed_seconds"])
            session.assert_called_once_with(publisher="APS")
            report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
            self.assertEqual(len(report["results"]), 2)
            for item in report["results"]:
                self.assertEqual(Path(item["path"]).read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits["/confirm-aps-browser"], 1)

    def test_aps_batch_recovers_a_real_interrupted_pdf_in_one_page_and_session(self):
        urls = [self.origin + article_path(f"aps-{doi}") for doi in ("revmodphys.83.33", "revmodphys.92.025002")]
        manifest = Path(self.profile).parent / "aps-urls.txt"
        manifest.write_text("\n".join(urls), encoding="utf-8")
        self.server.aps_disconnects_remaining = 1
        created_pages = []
        with (
            sync_playwright() as playwright,
            playwright.chromium.launch() as browser,
            browser.new_context() as context,
            patch("nature_downloader.batch.resolve_input", side_effect=lambda value: value),
            patch("nature_downloader.batch.browser_session", return_value=nullcontext(context)) as session,
            redirect_stdout(StringIO()) as stdout,
        ):
            context.on("page", lambda page: created_pages.append(page))
            self.assertEqual(run_batch(manifest, self.output, 10), 0, stdout.getvalue())
            result = json.loads(stdout.getvalue())
            self.assertEqual((result["downloaded"], result["pdf_retries"], result["network_recovered_articles"]), (2, 1, 1))
            self.assertEqual(len(created_pages), 1)
            session.assert_called_once_with(publisher="APS")
            report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
            first, second = report["results"]
            self.assertEqual(first["metrics"]["pdf_attempts"][0]["code"], "network_connection_error")
            self.assertEqual(len(first["metrics"]["pdf_attempts"]), 2)
            self.assertEqual(len(second["metrics"]["pdf_attempts"]), 1)
            for item in (first, second):
                self.assertGreater(item["metrics"]["navigation_seconds"], 0)
                self.assertGreater(item["metrics"]["validation_seconds"], 0)
                self.assertEqual(Path(item["path"]).read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits["/rmp/pdf/10.1103/revmodphys.83.33"], 2)
        self.assertEqual(self.server.hits["/institution/aps-revmodphys.83.33"], 1)

    def test_aps_batch_defers_exhausted_network_failure_until_other_articles_finish(self):
        urls = [self.origin + article_path(f"aps-{doi}") for doi in ("revmodphys.83.33", "revmodphys.92.025002")]
        manifest = Path(self.profile).parent / "aps-urls.txt"
        manifest.write_text("\n".join(urls), encoding="utf-8")
        self.server.aps_disconnects_remaining = 3
        created_pages = []
        with (
            sync_playwright() as playwright,
            playwright.chromium.launch() as browser,
            browser.new_context() as context,
            patch("nature_downloader.batch.resolve_input", side_effect=lambda value: value),
            patch("nature_downloader.batch.browser_session", return_value=nullcontext(context)) as session,
            redirect_stdout(StringIO()) as stdout,
        ):
            context.on("page", lambda page: created_pages.append(page))
            self.assertEqual(run_batch(manifest, self.output, 10), 0, stdout.getvalue())
            result = json.loads(stdout.getvalue())
            self.assertEqual((result["downloaded"], result["pdf_retries"], result["network_recovered_articles"]), (2, 3, 1))
            self.assertEqual(len(created_pages), 1)
            session.assert_called_once_with(publisher="APS")
            report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
            first, second = report["results"]
            self.assertEqual(first["deferred_retries"], 1)
            self.assertEqual(len(first["metrics"]["pdf_attempts"]), 4)
            self.assertEqual(first["metrics"]["pdf_attempts"][-1]["attempt"], 4)
            self.assertEqual(first["metrics"]["pdf_attempts"][-1]["timeout_ms"], 60000)
            self.assertEqual(first["attempts"][0]["code"], "network_connection_error")
            self.assertEqual([a["status"] for a in first["attempts"]], ["error", "ok"])
            self.assertEqual(second["status"], "ok")
        self.assertEqual(self.server.hits["/rmp/pdf/10.1103/revmodphys.83.33"], 4)
        self.assertEqual(self.server.hits["/institution/aps-revmodphys.83.33"], 1)

    def test_springer_login_gate_and_encoded_doi_pdf(self):
        dois = ("10.1023/a:1010933404324", "10.1140/epjd/e2011-20262-5", "10.1140/epjd/e2009-00237-y")
        article_ids = [f"springer-{quote(doi, safe='')}" for doi in dois]
        first_pdf = f"/content/pdf/{quote(dois[0], safe='')}.pdf"
        with sync_playwright() as playwright, patch("nature_downloader.resolver.iop_path", return_value=None):
            with playwright.chromium.launch_persistent_context(self.profile,headless=False) as context:
                def authenticate():
                    self.assertEqual(self.server.hits[first_pdf], 0)
                    context.pages[-1].get_by_role("link", name="Log in via an institution").click()
                    return False

                output = self.run_article(context, article_ids[0], authenticate)
                self.assertEqual(output.name, f"{article_ids[0]}.pdf")
                self.assertEqual(output.read_bytes(), self.server.pdf)
                for doi, article_id in zip(dois[1:], article_ids[1:]):
                    with self.subTest(doi=doi):
                        output = process_article(
                            context, f"{self.origin}/article/{doi}", self.output, self.unexpected_prompt, None,
                        )
                        self.assertEqual(output.name, f"{article_id}.pdf")
                        self.assertEqual(output.read_bytes(), self.server.pdf)
        for doi in dois:
            self.assertEqual(self.server.hits[f"/content/pdf/{quote(doi, safe='')}.pdf"], 1)

    def test_science_cloudflare_challenge_does_not_retry_without_user_action(self):
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                with self.assertRaisesRegex(TaskError, "浏览器验证超时"):
                    self.run_article(context, "science.challenge", timeout=0.3)
        self.assertEqual(self.server.hits[article_path("science.challenge")], 1)
        self.assertEqual(self.server.hits["/doi/pdf/10.1126/science.challenge"], 0)
        self.assertFalse(self.output.exists())

    def test_science_resumes_when_manual_verification_delivers_original_article(self):
        bring_to_front = Page.bring_to_front

        def complete_test_verification(page):
            bring_to_front(page)
            page.get_by_role("link", name="Complete test verification").click()

        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                with patch.object(Page, "bring_to_front", complete_test_verification):
                    result = self.run_article(context, "science.challenge")
                self.assertEqual(result.read_bytes(), self.server.pdf)
        self.assertEqual(self.server.hits["/confirm-browser"], 1)
        self.assertEqual(self.server.hits[article_path("science.challenge")], 2)

    def test_invalid_and_rate_limited_downloads_leave_no_partial_files(self):
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                self.output.mkdir()
                existing = self.output / "invalid.pdf"
                existing.write_bytes(self.server.pdf)
                with self.assertRaisesRegex(TaskError, "下载响应不是 PDF"):
                    self.run_article(context, "invalid")
                with self.assertRaisesRegex(TaskError, "HTTP 429"):
                    self.run_article(context, "denied")
        self.assertEqual(self.server.hits["/articles/denied.pdf"], 1)
        self.assertEqual(list(self.output.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), self.server.pdf)

    def test_javascript_button_download(self):
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                self.assertEqual(self.run_article(context, "button").read_bytes(), self.server.pdf)

    def test_popup_closure_refreshes_original_article(self):
        started = False
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                def open_institution_popup():
                    nonlocal started
                    if not started:
                        started = True
                        context.pages[-1].get_by_role("link", name="Access through your institution").click()
                    return False

                # Retain coverage for a caller that manually opens the entry;
                # automatic publisher entry is checked separately below.
                with patch('nature_downloader.nature.NatureAdapter.open_login',return_value=None):
                    self.assertEqual(
                        self.run_article(context, "popup", open_institution_popup).read_bytes(),
                        self.server.pdf,
                    )
        self.assertEqual(self.server.hits["/institution/popup"], 1)
        self.assertEqual(self.server.hits["/articles/popup"], 2)

    def test_automatic_institution_popup_refreshes_without_manual_reopening(self):
        with sync_playwright() as playwright:
            with playwright.chromium.launch_persistent_context(self.profile) as context:
                self.assertEqual(self.run_article(context,'popup',lambda:False).read_bytes(),self.server.pdf)
        self.assertEqual(self.server.hits['/institution/popup'],1)
        self.assertEqual(self.server.hits['/articles/popup'],2)


class ResolverTest(unittest.TestCase):
    def test_arxiv_entry_points_preserve_versions(self):
        canonical = f"https://arxiv.org/abs/{ARXIV_TEST_ID}"
        for value in (
            ARXIV_TEST_ID,
            f"arXiv:{ARXIV_TEST_ID}",
            canonical,
            f"https://arxiv.org/pdf/{ARXIV_TEST_ID}.pdf",
            f"https://doi.org/10.48550/arXiv.{ARXIV_TEST_ID}",
        ):
            with self.subTest(value=value):
                self.assertEqual(resolve_input(value), canonical)
                self.assertEqual(browser_publisher(canonical), "arXiv")
                self.assertEqual(identify_article(canonical).id, f"arxiv-{ARXIV_TEST_ID}")
        self.assertEqual(resolve_input("arXiv:quant-ph/0002001v2"), "https://arxiv.org/abs/quant-ph/0002001v2")
        with self.assertRaises(TaskError):
            resolve_input(f"https://example.com/abs/{ARXIV_TEST_ID}")

    def test_optica_reports_disconnected_verification_endpoint(self):
        page = Mock()
        article = "https://opg.optica.org/abstract.cfm?uri=ICQI-2008-JMB54"
        redirect = Mock(
            status=302,
            headers={"location": "https://validate.perfdrive.com/?session=private"},
            url=article,
            frame=page.main_frame,
        )
        redirect.request.is_navigation_request.return_value = True

        def disconnect(*args, **kwargs):
            page.on.call_args.args[1](redirect)
            raise Error("net::ERR_CONNECTION_CLOSED")

        page.goto.side_effect = disconnect
        from nature_downloader.browser import VerificationNetworkError
        with self.assertRaises(VerificationNetworkError) as failure:
            visit(page, article)
        self.assertIn("验证服务", str(failure.exception))
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(page.goto.call_count, 1)
        with patch("nature_downloader.browser.wait_for_browser_verification") as wait:
            with self.assertRaises(VerificationNetworkError):
                visit(page, article, verification_timeout=30)
        wait.assert_not_called()
        self.assertEqual(page.goto.call_count, 3)

    def test_sciencedirect_waits_for_entitled_pdf_href_after_visible_placeholder(self):
        from nature_downloader.sciencedirect import ScienceDirectAdapter
        url='https://www.sciencedirect.com/science/article/pii/'+SD_PII
        markup=f'''<a id="pdf" role="link" aria-label="View PDF. Opens in a new window.">View PDF</a>
            <script>setTimeout(()=>document.querySelector('#pdf').href='{SD_PDF_ROUTE}',250)</script>'''
        with sync_playwright() as playwright,playwright.chromium.launch() as browser:
            page=browser.new_page();page.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',body=markup))
            page.goto(url)
            evidence=ScienceDirectAdapter().inspect(page,identify_article(url))
            self.assertIsNotNone(evidence.pdf_button)

    def test_optica_http_200_ip_timeout_stops_without_following_loader(self):
        # Replay the real publisher's HTTP-200 denial at the browser boundary.
        url="https://opg.optica.org/optica/fulltext.cfm?uri=optica-5-9-1136"
        loader="https://opg.optica.org/optica/viewmedia.cfm?uri=optica-5-9-1136&html=true"
        markup="<body>This IP address is subject to a downloading timeout based on heavy usage.</body>"
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            page=browser.new_page()
            hits=[]
            def deliver(route):
                hits.append(route.request.url)
                route.fulfill(status=200,content_type="text/html",body=markup)
            page.route("**/*",deliver)
            for target in (url,loader):
                hits.clear()
                with patch("nature_downloader.browser.browser_publisher",return_value="Optica Publishing Group"):
                    with self.assertRaises(RateLimited) as caught:
                        visit(page,target)
                self.assertEqual(caught.exception.response_host,"opg.optica.org")
                self.assertEqual(caught.exception.http_status,200)
                self.assertEqual(caught.exception.reason,"ip_download_timeout")
                self.assertEqual(hits,[target])

    def test_optica_html_loader_finishes_without_reopening_the_abstract(self):
        for status in (200,429):
            page=Mock()
            canonical="https://opg.optica.org/oe/fulltext.cfm?uri=oe-29-6-9363"
            page.goto.return_value=Mock(status=200,headers={},url="https://opg.optica.org/oe/viewmedia.cfm?uri=oe-29-6-9363&html=true")
            final=Mock(status=status,headers={"retry-after":"600"} if status==429 else {},url=canonical,frame=page.main_frame)
            final.request.is_navigation_request.return_value=True
            def finish(*args,**kwargs):
                page.url=canonical
                for call in page.on.call_args_list:
                    if call.args[0]=="response":
                        call.args[1](final)
            page.wait_for_url.side_effect=finish
            if status==429:
                with self.assertRaises(RateLimited):
                    visit(page,"https://doi.org/10.1364/OE.420348")
            else:
                visit(page,"https://doi.org/10.1364/OE.420348")
            self.assertEqual(page.goto.call_count,1)

    def test_batch_setup_failure_returns_safe_json_and_saved_error_report(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary)
            manifest=root/"urls.txt"
            manifest.write_text("https://doi.org/10.1103/PhysRevA.59.1829",encoding="utf-8")
            with (
                patch("nature_downloader.batch.browser_session",return_value=nullcontext(Mock())),
                patch("nature_downloader.batch.native_pdf_batch",side_effect=Error("secret-auth-url")),
                redirect_stdout(StringIO()) as stdout,
            ):
                self.assertEqual(run_batch(manifest,root/"output",None),1)
                self.assertNotIn("secret-auth-url",stdout.getvalue())
                result=json.loads(stdout.getvalue())
                self.assertEqual(result["code"],"browser_error")
                report=json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(report["status"],"error")

    def test_optica_doi_delivery_redirect_opens_the_article_before_pdf_access(self):
        page=Mock()
        response=Mock(status=200,headers={},url="https://opg.optica.org/ol/viewmedia.cfm?uri=ol-46-7-1632&seq=0")
        canonical="https://opg.optica.org/ol/abstract.cfm?uri=ol-46-7-1632"
        page.goto.side_effect=[response,Mock(status=200,headers={},url=canonical)]
        visit(page,"https://doi.org/10.1364/OL.417851")
        self.assertEqual(page.goto.call_count,2)
        self.assertEqual(page.goto.call_args.args[0],canonical)

    def test_optica_rate_limit_is_not_followed_to_another_endpoint(self):
        page=Mock()
        page.goto.return_value=Mock(status=429,headers={"retry-after":"600"},
                                    url="https://opg.optica.org/ol/viewmedia.cfm?uri=ol-46-7-1632&seq=0")
        with self.assertRaises(RateLimited) as caught:
            visit(page,"https://doi.org/10.1364/OL.417851")
        self.assertEqual(page.goto.call_count,1)
        self.assertEqual(caught.exception.response_host,"opg.optica.org")
        self.assertEqual(caught.exception.retry_after_seconds,600)

    def test_optica_doi_query_landing_resolves_only_publisher_document_links(self):
        page=Mock()
        canonical="https://opg.optica.org/oe/abstract.cfm?uri=oe-32-20-33333"
        node=Mock()
        node.get_attribute.return_value="/oe/viewmedia.cfm?uri=oe-32-20-33333&seq=0"
        page.locator.return_value.all.return_value=[node]
        page.goto.side_effect=[
            Mock(status=200,headers={},url="https://opg.optica.org/oe/abstract.cfm?doi=10.1364/OE.545855"),
            Mock(status=200,headers={},url=canonical),
        ]
        visit(page,"https://doi.org/10.1364/OE.545855")
        self.assertEqual(page.goto.call_args.args[0],canonical)

    def test_aps_batch_stops_pending_recovery_after_rate_limiting(self):
        urls = [f"https://doi.org/10.1103/PhysRevA.59.{number}" for number in (1829, 1830, 1831)]
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest = root / "urls.txt"
            manifest.write_text("\n".join(urls), encoding="utf-8")
            context = Mock()
            context.new_page.return_value.is_closed.return_value = False

            def process(context, url, *args, **kwargs):
                if url == urls[0]:
                    raise PDFNetworkError("network_connection_error", True, "econnreset")
                raise RateLimited("publisher rate limit")

            with (
                patch("nature_downloader.batch.browser_session", return_value=nullcontext(context)),
                patch("nature_downloader.batch.process_article", side_effect=process) as download,
                redirect_stdout(StringIO()) as stdout,
            ):
                self.assertEqual(run_batch(manifest, root / "output", 10), 1)
                result = json.loads(stdout.getvalue())
                report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(download.call_count, 2)
                self.assertEqual(report["deferred_retries"], 0)
                self.assertEqual(report["results"][-1]["code"], "rate_limited")

    def test_aps_batch_never_repeats_deferred_recovery_indefinitely(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest = root / "urls.txt"
            manifest.write_text("https://doi.org/10.1103/PhysRevA.59.1829", encoding="utf-8")
            context = Mock()
            context.new_page.return_value.is_closed.return_value = False
            with (
                patch("nature_downloader.batch.browser_session", return_value=nullcontext(context)),
                patch("nature_downloader.batch.process_article",
                      side_effect=PDFNetworkError("network_connection_error", True, "econnreset")) as download,
                redirect_stdout(StringIO()) as stdout,
            ):
                self.assertEqual(run_batch(manifest, root / "output", 10), 1)
                result = json.loads(stdout.getvalue())
                report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(download.call_count, 2)
                self.assertEqual(report["deferred_retries"], 1)
                self.assertEqual(len(report["results"][0]["attempts"]), 2)
                self.assertEqual(report["status"], "partial")

    def test_aps_batch_keeps_results_and_stops_after_rate_limiting(self):
        urls = [f"https://doi.org/10.1103/PhysRevA.59.{number}" for number in (1829, 1830, 1831)]
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest = root / "urls.txt"
            manifest.write_text("\n".join(urls), encoding="utf-8")

            def process(context, url, directory, manual_resume, timeout, on_ready, **kwargs):
                if url == urls[1]:
                    raise RateLimited("publisher rate limit")
                on_ready()
                return directory / "verified.pdf"

            with (
                patch("nature_downloader.batch.browser_session", return_value=nullcontext(Mock())) as session,
                patch("nature_downloader.batch.process_article", side_effect=process) as download,
                redirect_stdout(StringIO()) as stdout,
            ):
                self.assertEqual(run_batch(manifest, root / "output", 10), 1)
                result = json.loads(stdout.getvalue())
                self.assertEqual(result["downloaded"], 1)
                self.assertEqual(result["coverage"], 1 / 3)
                self.assertEqual(download.call_count, 2)
                report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(report["results"][1]["code"], "rate_limited")
                session.assert_called_once_with(publisher="APS")

    def test_optica_browser_routes_only_the_verification_host_directly(self):
        host = "validate.perfdrive.com"
        proxy = "http://localhost:7897"
        with (
            patch("nature_downloader.browser.getproxies", return_value={"https": "localhost:7897"}),
            patch("nature_downloader.browser.HTTPSConnection") as connect,
            patch("cloakbrowser.license.resolve_license_key", return_value="test-license"),
            patch("cloakbrowser.launch_persistent_context") as launch,
        ):
            via_proxy, direct = Mock(), Mock()
            via_proxy.request.side_effect = ssl.SSLEOFError()
            direct.getresponse.return_value.status = 200
            connect.side_effect = [via_proxy, direct]

            with browser_session(publisher="Optica Publishing Group") as context:
                self.assertIs(context, launch.return_value)

            self.assertEqual(connect.call_args_list, [
                call("localhost", 7897, timeout=3), call(host, 443, timeout=3),
            ])
            via_proxy.set_tunnel.assert_called_once_with(host, 443)
            direct.set_tunnel.assert_not_called()
            for connection in (via_proxy, direct):
                connection.request.assert_called_once_with("HEAD", "/")
                connection.close.assert_called_once_with()
            self.assertEqual(launch.call_args.args[0].name, "optica_profile")
            self.assertEqual(launch.call_args.kwargs["proxy"], {"server": proxy, "bypass": host})
            self.assertIn("--license-route=proxy", launch.call_args.kwargs["args"])
            context.close.assert_called_once_with()

    def test_optica_browser_keeps_proxy_when_direct_route_is_unneeded_or_unusable(self):
        proxy = "http://localhost:7897"
        for error, status, direct_error, direct_status, attempts in (
            (None, 200, None, None, 1),
            (None, 429, None, None, 1),
            (OSError("Tunnel connection failed: 403 Forbidden"), None, None, None, 1),
            (ssl.SSLCertVerificationError(), None, None, None, 1),
            (TimeoutError(), None, TimeoutError(), None, 2),
            (ConnectionResetError(), None, None, 403, 2),
        ):
            with (
                self.subTest(error=error, status=status, direct_error=direct_error, direct_status=direct_status),
                patch("nature_downloader.browser.getproxies", return_value={"https": proxy}),
                patch("nature_downloader.browser.HTTPSConnection") as connect,
                patch("cloakbrowser.license.resolve_license_key", return_value="test-license"),
                patch("cloakbrowser.launch_persistent_context") as launch,
            ):
                via_proxy, direct = Mock(), Mock()
                via_proxy.request.side_effect = error
                via_proxy.getresponse.return_value.status = status
                direct.request.side_effect = direct_error
                direct.getresponse.return_value.status = direct_status
                connect.side_effect = [via_proxy, direct]

                with browser_session(publisher="Optica Publishing Group"):
                    pass

                self.assertEqual(connect.call_count, attempts)
                self.assertEqual(launch.call_args.kwargs["proxy"], proxy)

    def test_verification_probe_is_limited_to_optica_with_a_supported_proxy(self):
        for publisher, proxy in (
            ("Optica Publishing Group", None),
            ("Optica Publishing Group", "socks5://localhost:7897"),
            ("Optica Publishing Group", "http://user:password@localhost:7897"),
            ("APS", "http://localhost:7897"),
        ):
            with (
                self.subTest(publisher=publisher, proxy=proxy),
                patch("nature_downloader.browser.getproxies", return_value={"https": proxy}),
                patch("nature_downloader.browser.HTTPSConnection") as connect,
                patch("cloakbrowser.license.resolve_license_key", return_value="test-license"),
                patch("cloakbrowser.launch_persistent_context") as launch,
            ):
                with browser_session(publisher=publisher):
                    pass
                connect.assert_not_called()
                self.assertEqual(launch.call_args.kwargs["proxy"], proxy)

    def test_aps_uses_its_own_headed_cloakbrowser_profile(self):
        profile = Path("aps-test-profile")
        with (
            patch("nature_downloader.browser.APS_PROFILE_DIR", profile),
            patch("nature_downloader.browser.getproxies", return_value={}),
            patch("cloakbrowser.license.resolve_license_key", return_value="test-license"),
            patch("cloakbrowser.launch_persistent_context") as launch,
        ):
            with browser_session(publisher="APS") as context:
                self.assertIs(context, launch.return_value)
            launch.assert_called_once_with(
                profile, headless=False, accept_downloads=True, stealth_args=False,
                proxy=None, args=["--restore-last-session", "--fingerprint=off"],
            )
            context.close.assert_called_once_with()

    def test_aps_doi_gateway_challenge_waits_for_the_matching_article(self):
        page = Mock()
        response = page.goto.return_value
        response.status = 403
        response.url = "https://link.aps.org/doi/10.1103/PhysRevLett.67.661"
        response.headers = {"cf-mitigated": "challenge"}
        with patch("nature_downloader.browser.wait_for_browser_verification") as wait:
            visit(page, "https://doi.org/10.1103/PhysRevLett.67.661", verification_timeout=15)
            article = wait.call_args.args[1]
            self.assertEqual(article.publisher, "APS")
            self.assertTrue(article.matches("https://journals.aps.org/prl/abstract/10.1103/PhysRevLett.67.661"))
            self.assertFalse(article.matches("https://journals.aps.org/prl/abstract/10.1103/PhysRevLett.70.1895"))

    def test_aip_uses_its_own_headed_cloakbrowser_profile(self):
        profile = Path("aip-test-profile")
        with (
            patch("nature_downloader.browser.AIP_PROFILE_DIR", profile),
            patch("nature_downloader.browser.getproxies", return_value={}),
            patch("cloakbrowser.license.resolve_license_key", return_value="test-license"),
            patch("cloakbrowser.launch_persistent_context") as launch,
        ):
            with browser_session(publisher="AIP Publishing") as context:
                self.assertIs(context, launch.return_value)
            launch.assert_called_once_with(
                profile,
                headless=False,
                accept_downloads=True,
                stealth_args=False,
                proxy=None,
                args=["--restore-last-session", "--fingerprint=off"],
            )
            context.close.assert_called_once_with()

    def test_iopscience_institution_login_returns_to_the_original_article(self):
        article_url = "https://iopscience.iop.org/article/10.1088/1361-648X/adaa43"
        article = identify_article(article_url + "?context=discarded#abstract")
        login = urlsplit(iop_institution_login_url(article))
        self.assertEqual((login.scheme, login.netloc, login.path), ("https", "myiopscience.iop.org", "/signin"))
        self.assertEqual(parse_qs(login.query), {"origin": ["oa"], "target_link_uri": [article_url]})

    def test_agent_selects_the_persistent_browser_for_each_publisher(self):
        for url, publisher in (
            ("https://www.science.org/doi/abs/10.1126/science.aee6239", "Science"),
            ("http://dx.doi.org/10.1126/SCIENCE.aee6239#abstract", "Science"),
            (f"https://www.sciencedirect.com{SD_ARTICLE_ROUTE}?via%3Dihub", "ScienceDirect"),
            ("https://doi.org/10.1016/j.compind.2022.103733", "ScienceDirect"),
            ("https://iopscience.iop.org/article/10.1088/1361-648X/ad5246", "IOPscience"),
            ("https://doi.org/10.1088/0305-4470/25/21/023", "IOPscience"),
            ("https://doi.org/10.1209/0295-5075/125/40004", "IOPscience"),
            ("https://doi.org/10.3847/1538-4357/ad0f17", "IOPscience"),
            ("https://doi.org/10.35848/1882-0786/ad2784", "IOPscience"),
            ("https://doi.org/10.7567/APEX.11.034101", "IOPscience"),
            ("https://doi.org/10.1149/1945-7111/ad1d98", "IOPscience"),
            ("https://pubs.aip.org/aip/apq/article/2/1/016119/3336094/Bell-test", "AIP Publishing"),
            ("https://doi.org/10.1063/5.0239623", "AIP Publishing"),
            ("https://www.pnas.org/doi/10.1073/pnas.1714936115", "PNAS"),
            ("https://doi.org/10.1073/pnas.1714936115", "PNAS"),
            (f"https://opg.optica.org{OPTICA_SUB_ARTICLE}", "Optica Publishing Group"),
            ("https://doi.org/10.1364/OE.420348", "Optica Publishing Group"),
            (f"https://onlinelibrary.wiley.com{WILEY_SUB_ARTICLE}", "Wiley Online Library"),
            ("https://doi.org/10.1002/que2.45", "Wiley Online Library"),
            (f"https://academic.oup.com{OXFORD_OPEN_ARTICLE}", "Oxford Academic"),
            (f"https://doi.org/{OXFORD_OPEN_DOI}", "Oxford Academic"),
            ("https://doi.org/10.1093/pnasnexus/pgae017", "Oxford Academic"),
            ("https://ieeexplore.ieee.org/document/9829311/", "IEEE Xplore"),
            ("https://doi.org/10.1109/MNET.108.2100375", "IEEE Xplore"),
            (f"https://quantum-journal.org{QUANTUM_ARTICLE}", "Quantum"),
            (f"https://doi.org/10.22331/{QUANTUM_ID}", "Quantum"),
            ("https://doi.org/10.1038/s41586-021-03819-2", "Nature"),
            ("https://doi.org/10.1007/s00340-025-08407-0", "Springer Nature Link"),
            ("https://doi.org/10.1103/PhysRevLett.116.061102", "APS"),
            ("https://journals.aps.org/prl/abstract/10.1103/PhysRevLett.67.661", "APS"),
            ("https://link.aps.org/doi/10.1103/PhysRevLett.67.661", "APS"),
        ):
            with (
                self.subTest(url=url),
                patch("nature_downloader.__main__.browser_session", return_value=nullcontext(None)) as session,
                patch("nature_downloader.__main__.process_article", return_value=Path("sample.pdf")),
                redirect_stdout(StringIO()),
            ):
                self.assertEqual(run_agent(url, Path.cwd(), None), 0)
                session.assert_called_once_with(publisher=publisher)

    def test_science_agent_reports_missing_browser_license_as_json(self):
        stdout = StringIO()
        with patch("cloakbrowser.license.resolve_license_key", return_value=None), redirect_stdout(stdout):
            self.assertEqual(run_agent("https://doi.org/10.1126/science.aee6239", Path.cwd(), None), 1)
        result = json.loads(stdout.getvalue())
        self.assertEqual((result["status"], result["code"]), ("error", "browser_unavailable"))

    def test_springer_encoded_and_unencoded_doi_match(self):
        url = "https://link.springer.com/article/10.1023/A:1010933404324"
        article = identify_article(url)
        self.assertEqual(article.publisher, "Springer Nature Link")
        self.assertTrue(article.matches(url.replace("A:", "A%3A")))
        self.assertFalse(article.matches(url.replace("article/", "content/pdf/") + ".pdf"))

    def test_springer_multisegment_dois_accept_article_urls_and_reject_other_paths(self):
        base = "https://link.springer.com"
        for doi in ("10.1140/epjd/e2011-20262-5", "10.1140/epjd/e2009-00237-y"):
            with self.subTest(doi=doi):
                direct = f"{base}/article/{doi}"
                article = identify_article(resolve_input(direct))
                self.assertEqual((article.publisher, article.id), ("Springer Nature Link", f"springer-{quote(doi, safe='')}"))
                self.assertTrue(article.matches(f"{base}/article/{quote(doi.upper(), safe='')}/"))
                self.assertEqual(resolve_input(f"https://doi.org/{doi}"), f"https://doi.org/{doi}")
                for bad in (f"{base}/content/pdf/{doi}.pdf", direct + ".pdf", direct + "/..", direct.replace("/epjd/", "//epjd/")):
                    with self.subTest(url=bad), self.assertRaises(TaskError):
                        resolve_input(bad)

    def test_accepts_aps_modern_legacy_and_redirect_urls(self):
        modern = "https://journals.aps.org/prl/abstract/10.1103/1xzd-g9s5"
        legacy = "https://journals.aps.org/rmp/abstract/10.1103/RevModPhys.83.33"
        redirect = "https://link.aps.org/article/10.1103/RevModPhys.83.33"
        self.assertEqual(resolve_input(modern), modern)
        self.assertEqual(resolve_input(redirect), redirect)
        article = identify_article(legacy)
        self.assertEqual((article.publisher, article.id), ("APS", "aps-revmodphys.83.33"))
        self.assertTrue(article.matches(legacy.replace("/abstract/", "/full/").lower()))
        with self.assertRaises(TaskError):
            resolve_input(legacy.replace("/abstract/", "/pdf/"))

    def test_science_article_has_stable_identity_across_page_routes(self):
        url = "https://www.science.org/doi/abs/10.1126/science.aee6239"
        article = identify_article(resolve_input(url))
        self.assertEqual((article.publisher, article.id), ("Science", "science.aee6239"))
        self.assertTrue(article.matches("https://www.science.org/doi/full/10.1126/science.aee6239"))
        self.assertFalse(article.matches("https://www.science.org/doi/10.1126/science.other"))
        with self.assertRaises(TaskError):
            resolve_input("https://www.science.org/doi/pdf/10.1126/science.aee6239")

    def test_optica_article_identity_is_shared_by_root_abstract_and_journal_routes(self):
        canonical = f"https://opg.optica.org{OPTICA_SUB_ARTICLE}"
        article = identify_article(resolve_input(canonical))
        self.assertEqual((article.publisher, article.id), ("Optica Publishing Group", f"optica-{OPTICA_SUB_URI}"))
        self.assertTrue(article.matches(f"https://opg.optica.org/abstract.cfm?URI={OPTICA_SUB_URI.upper()}"))
        self.assertTrue(article.matches(canonical.replace("abstract.cfm", "fulltext.cfm")))
        for url in (
            canonical + f"&URI={OPTICA_OPEN_URI}",
            canonical.replace("/ol/", "/oe/"),
            canonical.replace("opg.optica.org", "opg.optica.org.example"),
            f"https://opg.optica.org{OPTICA_SUB_PDF}",
        ):
            with self.subTest(url=url), self.assertRaises(TaskError):
                resolve_input(url)

    def test_optica_verification_waits_for_the_publisher_article_after_a_doi_redirect(self):
        doi = "https://doi.org/10.1364/OL.417851"
        article_url = f"https://opg.optica.org{OPTICA_SUB_ARTICLE}"
        page = Mock()
        response = page.goto.return_value
        response.status = 200
        response.url = "https://validate.perfdrive.com/"
        response.request.redirected_from.url = article_url
        with patch("nature_downloader.browser.wait_for_browser_verification") as wait:
            visit(page, doi, verification_timeout=15)
            wait.assert_called_once_with(page, identify_article(article_url), 15)

    def test_quantum_article_identity_and_rejection_of_pdf_or_unrelated_urls(self):
        root = "https://quantum-journal.org"
        article = identify_article(resolve_input(root + QUANTUM_ARTICLE))
        self.assertEqual((article.publisher, article.id), ("Quantum", QUANTUM_ID))
        self.assertTrue(article.matches(root + QUANTUM_ARTICLE.rstrip("/")))
        for url in (root + QUANTUM_PDF, root + "/papers/", root + ".example" + QUANTUM_ARTICLE):
            with self.subTest(url=url), self.assertRaises(TaskError):
                resolve_input(url)

    def test_ieee_article_identity_and_official_institution_sign_in(self):
        root = "https://ieeexplore.ieee.org"
        url = f"{root}/document/{IEEE_SUB_ID}/"
        article = identify_article(resolve_input(url))
        self.assertEqual((article.publisher, article.id), ("IEEE Xplore", f"ieee-{IEEE_SUB_ID}"))
        self.assertTrue(article.matches(url.replace("/document/", "/abstract/document/")))
        self.assertFalse(article.matches(f"{root}/document/{IEEE_OPEN_ID}/"))
        login = urlsplit(ieee_institution_login_url(article))
        self.assertEqual((login.netloc, login.path), ("ieeexplore.ieee.org", "/servlet/wayf.jsp"))
        self.assertEqual(parse_qs(login.query), {
            "entityId": ["https://idp.ustc.edu.cn/idp/shibboleth"],
            "url": [root],
        })
        for bad in (f"{root}/stamp/stamp.jsp?arnumber={IEEE_SUB_ID}", url.replace("ieee.org", "ieee.org.example")):
            with self.subTest(url=bad), self.assertRaises(TaskError):
                resolve_input(bad)

    def test_oxford_article_routes_share_an_identity_and_reject_pdf_urls(self):
        base = "https://academic.oup.com"
        article = identify_article(resolve_input(base + OXFORD_OPEN_ARTICLE))
        self.assertEqual((article.publisher, article.id), ("Oxford Academic", "oxford-6769862"))
        self.assertTrue(article.matches(f"{base}/nsr/article/doi/{OXFORD_OPEN_DOI}/6769862"))
        sub_article = identify_article(resolve_input(base + OXFORD_SUB_ARTICLE))
        self.assertTrue(sub_article.matches((base + OXFORD_SUB_ARTICLE).replace("-abstract/", "/")))
        with patch("nature_downloader.resolver.build_opener") as opener:
            doi_url = f"https://doi.org/{OXFORD_OPEN_DOI}"
            self.assertEqual(resolve_input(doi_url), doi_url)
            opener.assert_not_called()
        for url in (base + OXFORD_OPEN_PDF, base + OXFORD_SUB_PDF, base + ".example" + OXFORD_OPEN_ARTICLE):
            with self.subTest(url=url), self.assertRaises(TaskError):
                resolve_input(url)

    def test_oxford_access_protection_stops_the_article_request(self):
        article = f"https://academic.oup.com{OXFORD_SUB_ARTICLE}"
        for path in ("/crawlprevention", "/crawlprevention/governor"):
            with self.subTest(path=path):
                page = Mock()
                page.goto.return_value = Mock(status=200, url=f"https://academic.oup.com{path}", headers={})
                with self.assertRaises(AccessStopped):
                    visit(page, article, verification_timeout=15)
                page.goto.assert_called_once()

        page = Mock()
        page.goto.return_value = Mock(status=200, url="https://academic.oup.com/crawlprevention-info", headers={})
        visit(page, article, verification_timeout=15)

    def test_oxford_agent_uses_only_the_matching_published_open_archive(self):
        pmcid = "PMC10165682"
        doi = OXFORD_OPEN_DOI
        url = f"https://doi.org/{doi}"
        version = f"{pmcid}.2"
        data = make_pdf()
        metadata = {
            "pmcid": pmcid, "doi": doi, "title": "Exact archived article",
            "is_manuscript": False, "is_retracted": False, "license_code": "CC BY",
            "pdf_url": f"s3://pmc-oa-opendata/{version}/{version}.pdf",
        }
        search = json.dumps({"resultList": {"result": [{"doi": doi, "pmcid": pmcid}]}}).encode()
        versions = (
            f"<ListBucketResult><CommonPrefixes><Prefix>{pmcid}.1/</Prefix></CommonPrefixes>"
            f"<CommonPrefixes><Prefix>{version}/</Prefix></CommonPrefixes></ListBucketResult>"
        ).encode()
        for changed, status in (({}, "ok"), ({"is_manuscript": True}, "error"), ({"doi": "10.1093/other"}, "error")):
            with (
                self.subTest(changed=changed),
                TemporaryDirectory() as directory,
                patch("nature_downloader.__main__.browser_session", return_value=nullcontext(None)),
                patch("nature_downloader.__main__.process_article", side_effect=AccessStopped("publisher protection")),
                patch("nature_downloader.pmc._read", side_effect=[search, versions, json.dumps(metadata | changed).encode(), data]) as read,
                patch("nature_downloader.pmc.PdfReader") as reader,
                redirect_stdout(StringIO()) as stdout,
            ):
                reader.return_value.pages[0].extract_text.return_value = f"Exact archived article {doi}"
                self.assertEqual(run_agent(url, Path(directory), None), 0 if status == "ok" else 1)
                result = json.loads(stdout.getvalue())
                self.assertEqual(result["status"], status)
                if status == "ok":
                    self.assertEqual(result["source"], "pubmed_central")
                    self.assertEqual(Path(result["path"]).read_bytes(), data)
                    self.assertTrue(read.call_args.args[0].endswith(f"/{version}/{version}.pdf"))
                else:
                    self.assertEqual(result["code"], "access_denied")
                    self.assertEqual(read.call_count, 3)
                    self.assertEqual(list(Path(directory).iterdir()), [])

    def test_wiley_reader_and_article_pages_share_an_identity(self):
        base = "https://onlinelibrary.wiley.com"
        article = identify_article(resolve_input(base + WILEY_SUB_ARTICLE))
        self.assertEqual(article.publisher, "Wiley Online Library")
        self.assertTrue(article.matches(f"{base}/doi/epdf/{WILEY_SUB_DOI}"))
        self.assertTrue(article.matches(f"{base}/doi/full/10.1002%2Fque2.58"))
        for kind in ("pdf", "pdfdirect", "ftr"):
            with self.subTest(kind=kind), self.assertRaises(TaskError):
                resolve_input(f"{base}/doi/{kind}/{WILEY_SUB_DOI}")

    def test_wiley_doi_redirecting_to_a_reader_uses_the_official_abstract_for_access_checks(self):
        base = "https://onlinelibrary.wiley.com"
        doi = f"https://doi.org/{WILEY_SUB_DOI}"
        page = Mock()
        reader = Mock(status=200, url=f"{base}/doi/epdf/{WILEY_SUB_DOI}", headers={})
        abstract = Mock(status=200, url=base + WILEY_SUB_ARTICLE, headers={})
        page.goto.side_effect = [reader, abstract]
        visit(page, doi)
        self.assertEqual([call.args[0] for call in page.goto.call_args_list], [doi, abstract.url])

    def test_normalizes_doi_and_rejects_unrelated_or_pdf_urls(self):
        self.assertEqual(
            resolve_input("http://dx.doi.org/10.1038/nphys1170#section"),
            "https://doi.org/10.1038/nphys1170",
        )
        for url in (
            "https://www.nature.com/articles/nphys1170.pdf",
            "https://nature.com.example/articles/nphys1170",
            "https://www.nature.com/nphys",
        ):
            with self.subTest(url=url), self.assertRaises(TaskError):
                resolve_input(url)

    def test_iopscience_recognizes_partner_article_urls_and_rejects_pdf_and_metadata_urls(self):
        for doi in ("10.1086/497959", "10.7567/APEX.11.034101", "10.1149/2.0441602jes"):
            url = f"https://iopscience.iop.org/article/{doi}"
            with self.subTest(doi=doi):
                article = identify_article(resolve_input(url))
                self.assertEqual(article.publisher, "IOPscience")
                self.assertEqual(article.id, f"iop-{quote(doi.lower(), safe='')}")
                for suffix in ("/pdf", "/meta", ".pdf"):
                    with self.assertRaises(TaskError):
                        resolve_input(url + suffix)

    def test_legacy_aas_doi_only_uses_iop_profile_for_matching_official_redirect(self):
        doi_url = "https://doi.org/10.1086/497959"
        canonical = "https://iopscience.iop.org/article/10.1086/497959"
        for location, expected in (
            (canonical, canonical),
            ("https://iopscience.iop.org/article/10.1086/497886", doi_url),
            ("https://www.journals.uchicago.edu/doi/10.1086/497959", doi_url),
        ):
            with (
                self.subTest(location=location),
                patch("nature_downloader.resolver.build_opener") as opener,
            ):
                opener.return_value.open.side_effect = HTTPError(
                    doi_url, 302, "Found", {"Location": location}, BytesIO()
                )
                self.assertEqual(resolve_input(doi_url), expected)
                request = opener.return_value.open.call_args.args[0]
                self.assertEqual((request.full_url, request.get_method()), (doi_url, "HEAD"))
