import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from nature_downloader.browser import NAVIGATION_MS, _quantum_browser_proxy, visit
from nature_downloader.quantum_recovery import public_copy, journal_doi, restore
from nature_downloader.network import PDFNetworkError
from nature_downloader.resolver import TaskError, official_landing
from nature_downloader.workflow import process_article
from nature_downloader.batch import execute_batch
from nature_downloader.downloader import save_pdf
from tests.test_workflow import make_pdf

DOI = '10.22331/q-2025-12-15-1945'
ENTRY = "https://doi.org/"+DOI
ARC = 'https://arxiv.org/abs/2408.02383'


class QuantumTests(unittest.TestCase):
    def test_longer_navigation_timeout_only_for_quantum(self):
        for url, timeout in [(ENTRY, 45_000), (official_landing(ENTRY), 45_000),
                             ("https://www.nature.com/articles/nature01939", NAVIGATION_MS)]:
            with self.subTest(url=url):
                page = Mock()
                page.goto.return_value = None
                visit(page, url)
                page.goto.assert_called_once_with(official_landing(url), wait_until="domcontentloaded", timeout=timeout)

    def test_exact_registry_doi_and_unique_arxiv(self):
        url = official_landing(ENTRY)
        self.assertEqual(url,"https://quantum-journal.org/papers/q-2025-12-15-1945/")
        self.assertEqual(journal_doi(url),DOI)
        self.assertFalse(journal_doi("https://unknown.org/"+DOI))
        pdf = ARC.replace('/abs/', '/pdf/')
        for doi,links,correct in [(ENTRY,[pdf], ARC),(ENTRY+"0",[pdf],None),
                                 (ENTRY,[pdf,pdf[:-1]+'0'],None),(ENTRY,['https://unrelated.test/pdf/2408.02383'],None)]:
            body = dict(doi=doi, locations=[dict(pdf_url=link) for link in links])
            with patch("nature_downloader.quantum_recovery.urlopen",return_value=BytesIO(json.dumps(body).encode())):
                self.assertEqual(public_copy(DOI),correct)

    def test_proxy_route_only_on_local_timeout_and_verified_connectivity(self):
        local = "http://127.0.0.1:8080"
        with patch("nature_downloader.browser._quantum_tls",side_effect=[TimeoutError(),None]):
            self.assertEqual(_quantum_browser_proxy(local),dict(server=local,bypass="quantum-journal.org"))
        for err in [[TimeoutError(),TimeoutError()],[OSError("Tunnel connection failed: 403")]]:
            with patch("nature_downloader.browser._quantum_tls",side_effect=err):
                self.assertEqual(_quantum_browser_proxy(local),local)
        with patch("nature_downloader.browser._quantum_tls") as probe:
            for p in ("http://proxy.test","http://u:p@127.0.0.1:8888","socks5://localhost"):
                self.assertEqual(_quantum_browser_proxy(p),p)
            probe.assert_not_called()

    def test_author_copy_resume_needs_hash_and_matching_doi(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)/"platforms"/"Quantum"/"arXiv"
            folder.mkdir(parents=True)
            metrics={"article_doi":DOI}
            path=save_pdf(make_pdf(),folder,"test",metrics=metrics)
            data=dict(publisher="arXiv",results=[dict(status="ok",path=str(path),url=ARC,metrics=metrics)])
            (folder/"batch-results.json").write_text(json.dumps(data),"utf8")
            rows=[dict(status="pending",url=u) for u in (ENTRY,ENTRY+"1")]
            restore(rows,Path(tmp))
            self.assertEqual([r["status"] for r in rows],["ok","pending"])
            self.assertEqual(rows[0]["version"],"arxiv_author")
            path.write_bytes(b"broken")
            rows=[dict(status="pending",url=ENTRY)]
            restore(rows,Path(tmp))
            self.assertEqual(rows[0]["status"],"pending")

    def test_mismatch_and_consecutive_timeout(self):
        with TemporaryDirectory() as tmp, sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx=browser.new_context()
            body='<meta name="citation_doi" content="10.22331/q-2025-12-15-9999"><a class="download-pdf" href="/pdf/2408.02383">PDF</a>'
            ctx.route("**/*",lambda r:r.fulfill(body=body,content_type='text/html'))
            with patch("nature_downloader.workflow.download_pdf") as save:
                with self.assertRaisesRegex(TaskError,"期刊 DOI"):
                    process_article(ctx,ARC,Path(tmp),lambda:False,None,expected_doi=DOI)
                save.assert_not_called()
            with patch("nature_downloader.batch.process_article",
                       side_effect=PDFNetworkError("network_timeout", True, "timeout")) as request:
                _,_,d=execute_batch([ENTRY+str(i) for i in range(5)],Path(tmp),None,context=ctx,planned_platform="Quantum")
            self.assertEqual(request.call_count,2)
            self.assertEqual([r["code"] for r in d["results"]],["network_timeout"]*2+["quantum_unreachable"]*3)
            browser.close()
