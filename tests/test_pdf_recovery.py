import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from playwright.sync_api import Error, TimeoutError

from nature_downloader.browser import AccessStopped, BrowserVerificationRequired, RateLimited
from nature_downloader.access import Evidence
from nature_downloader.downloader import download_pdf, request_pdf
from nature_downloader.resolver import TaskError, identify_article


class PDFRecoveryTest(unittest.TestCase):
    def page(self, outcomes):
        page = Mock()
        page.url = "https://journals.aps.org/prl/abstract/10.1103/PhysRevLett.67.661"
        page.context.request.get.side_effect = outcomes
        return page

    def response(self, status=200, headers=None):
        response = Mock(status=status, headers=headers or {})
        response.body.return_value = b"%PDF-test"
        return response

    @patch("nature_downloader.downloader.sleep")
    def test_timeout_and_reset_recover_in_same_page_and_record_attempts(self, sleep):
        response = self.response()
        page = self.page([TimeoutError("sensitive URL must not escape"), Error("read ECONNRESET"), response])
        metrics = {}
        data = request_pdf(page, "https://journals.aps.org/prl/pdf/10.1103/PhysRevLett.67.661",
                           timeouts=(15000, 30000, 60000), metrics=metrics)
        self.assertEqual(data, b"%PDF-test")
        self.assertEqual([call.kwargs["timeout"] for call in page.context.request.get.call_args_list],
                         [15000, 30000, 60000])
        self.assertEqual([a.get("code") for a in metrics["pdf_attempts"]],
                         ["network_timeout", "network_connection_error", None])
        self.assertEqual(sleep.call_count, 2)
        response.dispose.assert_called_once_with()

    @patch("nature_downloader.downloader.sleep")
    def test_retries_are_bounded_and_error_does_not_expose_auth_url(self, sleep):
        page = self.page([TimeoutError("https://secret/?token=secret")] * 3)
        metrics = {}
        with self.assertRaises(TaskError) as caught:
            request_pdf(page, "https://example.test/pdf", timeouts=(15, 30, 60), metrics=metrics)
        self.assertEqual(caught.exception.code, "network_timeout")
        self.assertNotIn("secret", str(caught.exception))
        self.assertNotIn("secret", str(metrics))
        self.assertEqual(page.context.request.get.call_count, 3)

    @patch("nature_downloader.downloader.sleep")
    def test_denial_rate_limit_and_verification_never_retry(self, sleep):
        for status, headers, error in (
            (401, {}, AccessStopped), (403, {}, AccessStopped), (451, {}, AccessStopped), (429, {}, RateLimited),
            (403, {"cf-mitigated": "challenge"}, BrowserVerificationRequired),
        ):
            with self.subTest(status=status, headers=headers):
                response = self.response(status, headers)
                page = self.page([response])
                with self.assertRaises(error):
                    request_pdf(page, "https://example.test/pdf", timeouts=(15, 30, 60))
                self.assertEqual(page.context.request.get.call_count, 1)
                response.dispose.assert_called_once_with()
        sleep.assert_not_called()

    @patch("nature_downloader.downloader.sleep")
    def test_closed_context_and_certificate_errors_do_not_retry(self, sleep):
        for message in ("Target page, context or browser has been closed", "net::ERR_CERT_AUTHORITY_INVALID"):
            page = self.page([Error(message)])
            with self.assertRaises(TaskError):
                request_pdf(page, "https://example.test/pdf", timeouts=(15, 30, 60))
            self.assertEqual(page.context.request.get.call_count, 1)
        sleep.assert_not_called()

    @patch("nature_downloader.downloader.sleep")
    def test_other_publishers_keep_single_attempt_and_existing_timeout(self, sleep):
        page = self.page([TimeoutError("timeout")])
        with self.assertRaises(TaskError):
            request_pdf(page, "https://example.test/pdf")
        self.assertEqual(page.context.request.get.call_count, 1)
        self.assertEqual(page.context.request.get.call_args.kwargs["timeout"], 40000)
        sleep.assert_not_called()

    @patch("nature_downloader.downloader.sleep")
    def test_invalid_pdf_does_not_retry_or_write_a_file(self, sleep):
        response = self.response()
        response.body.return_value = b"<html>Sign in</html>"
        page = self.page([response])
        article = identify_article(page.url)
        evidence = Evidence("yes", False, False, False, "https://journals.aps.org/prl/pdf/10.1103/PhysRevLett.67.661", None)
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            with self.assertRaises(TaskError):
                download_pdf(page, article, evidence, output)
            self.assertEqual(list(output.iterdir()), [])
        self.assertEqual(page.context.request.get.call_count, 1)
        sleep.assert_not_called()
