import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from playwright.sync_api import sync_playwright, Error

from nature_downloader.browser import AccessStopped, RateLimited
from nature_downloader.pdf_viewer import read_native_pdf_download
from nature_downloader.pdf_viewer import wait_for_pdf_response
from nature_downloader.network import ExpiredPDFLink


class NativeDownloadTest(unittest.TestCase):
    def test_reader_timeout_only_when_still_on_expected_article_pdf(self):
        from nature_downloader.network import ReaderTimeout
        from nature_downloader.resolver import TaskError
        url = "https://www.sciencedirect.com/science/article/pii/S0166361522001300/pdfft"
        page = Mock()
        page.context.pages = [page]
        for dest, code in [(url, "pdf_response_timeout"), ("https://example.org/login", "download_failed")]:
            target = Mock(url=dest)
            target.is_closed.return_value = False
            with self.assertRaises(TaskError) as raised:
                wait_for_pdf_response(page, None, "ScienceDirect", lambda u: False, lambda u: u == url,
                                      None, timeout_ms=1, network_errors=True, activate=lambda: target)
            self.assertEqual(raised.exception.code, code)
            self.assertEqual(isinstance(raised.exception, ReaderTimeout), dest == url)

    def test_navigation_download_survives_aborted_navigation_without_click(self):
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/'article.pdf';path.write_bytes(b'%PDF-native-navigation')
            page=Mock();page.context._native_pdf_batch=True;page.context.pages=[page]
            download=Mock(url='https://pdf.sciencedirectassets.com/article.pdf')
            download.path.return_value=path
            link=Mock()
            def navigate():
                for call in page.on.call_args_list:
                    if call.args[0]=='download':call.args[1](download)
                raise Error('net::ERR_ABORTED')
            data=read_native_pdf_download(page,link,'ScienceDirect',
                matches_pdf=lambda url:url==download.url,matches_delivery=lambda url:False,
                verification_timeout=None,network_errors=True,activate=navigate)
            self.assertEqual(data,b'%PDF-native-navigation')
            link.click.assert_not_called();link.press.assert_not_called()
            page.context.request.get.assert_not_called()
            download.delete.assert_called_once_with()

    def test_navigation_denials_stop_without_an_extra_http_request(self):
        for status,error in ((403,AccessStopped),(429,RateLimited)):
            with self.subTest(status=status):
                page=Mock();page.context.pages=[page];link=Mock()
                url='https://www.sciencedirect.com/science/article/pii/S0166361522001300/pdfft'
                response=Mock(status=status,url=url,headers={'retry-after':'600'})
                def navigate():
                    for call in page.context.on.call_args_list:
                        if call.args[0]=='response':call.args[1](response)
                activate=Mock(side_effect=navigate)
                with self.assertRaises(error):
                    wait_for_pdf_response(page,link,'ScienceDirect',lambda value:value==url,
                        lambda value:value==url,None,network_errors=True,activate=activate)
                activate.assert_called_once_with();link.click.assert_not_called()
                page.context.request.get.assert_not_called()

    def test_http_200_ip_timeout_after_pdf_control_is_not_retried(self):
        article="https://opg.optica.org/ol/abstract.cfm?uri=ol-46-7-1632"
        delivery="https://opg.optica.org/ol/viewmedia.cfm?uri=ol-46-7-1632&seq=0"
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            page=browser.new_page()
            hits=[]
            def deliver(route):
                hits.append(route.request.url)
                body=(f'<a href="{delivery}">Get PDF</a>' if route.request.url==article else
                      '<body>This IP address is subject to a downloading timeout based on heavy usage.</body>')
                route.fulfill(status=200,content_type="text/html",body=body)
            page.route("**/*",deliver)
            page.goto(article)
            with self.assertRaises(RateLimited):
                wait_for_pdf_response(page,page.get_by_role("link",name="Get PDF"),"Optica Publishing Group",
                    lambda url:False,lambda url:url==delivery,None,timeout_ms=1500,network_errors=True)
            self.assertEqual(hits,[article,delivery])

    def test_publisher_expired_pdf_redirect_is_not_a_network_timeout(self):
        page=Mock()
        page.context.pages=[page]
        link=Mock()
        response=Mock(status=307,url="https://opg.optica.org/directpdfaccess/token/oe-29-6-9363.pdf",
                      headers={"location":"/status/static307.htm"})
        def activate(*args,**kwargs):
            for call in page.context.on.call_args_list:
                if call.args[0]=="response":
                    call.args[1](response)
        link.click.side_effect=activate
        with self.assertRaises(ExpiredPDFLink):
            wait_for_pdf_response(page,link,"Optica Publishing Group",lambda url:url==response.url,
                                  lambda url:False,None,network_errors=True)
        page.wait_for_timeout.assert_not_called()

    def test_completed_matching_download_does_not_require_a_response_event(self):
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/"article.pdf"
            path.write_bytes(b"%PDF-delivered")
            page=Mock()
            page.context._native_pdf_batch=True
            page.context.pages=[page]
            download=Mock(url="https://opg.optica.org/oe/viewmedia.cfm?uri=oe-29-6-9363&seq=0")
            download.path.return_value=path
            link=Mock()
            def activate(*args,**kwargs):
                # Chromium can hand a navigation to its download manager without
                # emitting an ordinary Playwright Response for the PDF stream.
                for call in page.on.call_args_list:
                    if call.args[0]=="download":
                        call.args[1](download)
            link.press.side_effect=activate
            data=read_native_pdf_download(page,link,"Optica Publishing Group",
                matches_pdf=lambda url: url==download.url,matches_delivery=lambda url:False,
                verification_timeout=None,timeout_ms=50,network_errors=True)
            self.assertEqual(data,b"%PDF-delivered")
            page.wait_for_timeout.assert_not_called()
            download.delete.assert_called_once_with()
