import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import APIRequestContext, sync_playwright

from nature_downloader.auth import AuthenticationRequired
from nature_downloader.browser import RateLimited
from nature_downloader.workflow import process_article
from tests.test_workflow import make_pdf


ARTICLE = '/aip/apq/article/2/1/016119/3336094/Bell-test'
PDF = '/aip/apq/article-pdf/doi/10.1063/5.0239623/20398813/paper.pdf'
ASSET = '/paper.pdf?token=fixture-secret'
OTHER = '/other.pdf?token=fixture-unrelated'


class AIPNativeTest(unittest.TestCase):
    def run_case(self, *, restricted=False, limited=False):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        expected = make_pdf()
        hits = []
        class Site(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                hits.append(self.path)
                headers = {};status = 200;mime = 'text/html';data = b''
                if self.path == ARTICLE:
                    if restricted:
                        body = '<main>You do not have access to this article<a href="/login">Sign in via your institution</a></main>'
                    else:
                        body = ('<meta name="citation_doi" content="10.1063/5.0239623">'
                                '<main><p>Open Access</p>'
                                f'<a href="{PDF}" target="_blank">Open the PDF for Bell-test</a>'
                                '<a href="/aip/apq/article-pdf/doi/10.1063/other/other.pdf">PDF</a>'
                                '</main><script>setTimeout(() => window.open('
                                f'"http://localhost:{self.server.server_port}{OTHER}"),100)</script>')
                    data = body.encode()
                elif self.path == PDF:
                    if not limited:
                        time.sleep(0.5)  # An unrelated same-CDN download arrives first.
                    status = 429 if limited else 302
                    if not limited:
                        headers['Location'] = f'http://localhost:{self.server.server_port}{ASSET}'
                elif self.path == ASSET:
                    mime = 'application/pdf';data = expected
                    headers['Content-Disposition'] = 'attachment; filename=paper.pdf'
                elif self.path == OTHER:
                    mime = 'application/pdf';data = b'%PDF-unrelated-invalid'
                    headers['Content-Disposition'] = 'attachment; filename=other.pdf'
                else:
                    status = 404
                self.send_response(status)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(data)))
                for name,value in headers.items():
                    self.send_header(name,value)
                self.end_headers();self.wfile.write(data)
        server = ThreadingHTTPServer(('127.0.0.1',0),Site)
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        origin = f'http://127.0.0.1:{server.server_port}'
        def local_path(url):
            return urlsplit(url).path if url.startswith(origin+'/') else None
        with patch('nature_downloader.aip.aip_path',local_path), \
             patch('nature_downloader.resolver.aip_path',local_path), \
             sync_playwright() as pw,pw.chromium.launch() as browser:
            context = browser.new_context(accept_downloads=True)
            context._native_pdf_batch = True  # Fixture explicitly sends attachment disposition.
            blank = context.new_page();metrics = {}
            self.hits = hits
            with patch.object(APIRequestContext,'get',side_effect=AssertionError('AIP must use Chromium delivery')):
                try:
                    path=process_article(context,origin+ARTICLE,Path(temporary.name),lambda:False,None,metrics=metrics)
                    data=path.read_bytes()
                finally:
                    self.assertEqual(context.pages,[blank])
            return data,expected,hits,metrics

    def test_official_pdf_redirect_is_downloaded_without_accepting_unrelated_asset(self):
        data,expected,hits,metrics=self.run_case()
        self.assertEqual(data,expected)
        self.assertEqual(hits.count(PDF),1)
        self.assertEqual(hits.count(ASSET),1)
        self.assertEqual(hits.count(OTHER),1)
        self.assertEqual(metrics['pdf_attempts'][0]['transport'],'cloakbrowser_native')
        self.assertNotIn('fixture-secret',str(metrics))

    def test_subscription_gate_makes_no_pdf_request(self):
        with self.assertRaises(AuthenticationRequired):
            self.run_case(restricted=True)
        self.assertNotIn(PDF,self.hits)
        self.assertNotIn(ASSET,self.hits)

    def test_rate_limit_stops_native_delivery_without_retry(self):
        with self.assertRaises(RateLimited):
            self.run_case(limited=True)
        self.assertEqual(self.hits.count(PDF),1)
        self.assertNotIn(ASSET,self.hits)


if __name__ == '__main__':
    unittest.main()
