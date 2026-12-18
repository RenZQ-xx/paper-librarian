"""Local replicas of the pictured USTC form. No external requests."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from nature_downloader import ustc_consent as consent

URL = "https://idp.ustc.edu.cn/idp/profile/SAML2/Redirect/SSO"
TERMS = """
<div>Welcome to China CERNET Federation - University of Science and Technology of China
<p>By using our Services, you are agreeing to these terms. Please read them carefully.</p>
<p>https://www.carsi.edu.cn/</p><p>Identity Provider using USTC CAS [https://passport.ustc.edu.cn/login]</p>
</div>
<form method=post onsubmit="event.preventDefault();document.title=event.submitter.value">
<input type=submit value="Refuse">
<input type=checkbox id="agree"><label for="agree">I accept the terms of use</label>
<input type=submit value="Submit"></form>"""
FORM = """
<form method=post onsubmit="event.preventDefault();document.title=this.duration.value">
<table><tr><th>Information to be Provided to Service</th></tr>
<tr><td>Entitlement</td><td>urn:mace:dir:entitlement:common-lib-terms</td>
<td><input type=checkbox checked></td></tr>
<tr><td>Scoped affiliation</td><td>student@ustc.edu.cn</td><td><input type=checkbox checked></td></tr>
</table>
<p>Select an information release consent duration:</p>
<label><input type=radio name=duration value=once checked>Ask me again at next login</label>
<input type=radio name=duration value=changes id=second>
<label for=second>Ask me again if information to be provided to this service changes</label>
<label><input type=radio name=duration value=all>Do not ask me again</label>
<input type=submit value=Reject><input type=submit value=Accept>
</form>"""


class ConsentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pref = patch.object(consent, "SETTING", Path(tmp.name) / "switch")
        pref.start()
        self.addCleanup(pref.stop)
        prefs = patch.multiple(consent, TERMS_SETTING=Path(tmp.name)/"terms",
                               TERMS_PIN=Path(tmp.name)/"pin")
        prefs.start()
        self.addCleanup(prefs.stop)
        self.html = FORM
        self.page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=self.html))
        consent.set_enabled(True)

    def test_terms_have_independent_opt_in_and_version(self):
        self.html = TERMS
        self.page.goto(URL)
        handler = consent.Terms("Science")
        self.assertIsNone(handler.advance(self.page))
        consent.set_enabled(False)
        consent.set_enabled(True, terms=True)
        self.assertEqual(handler.advance(self.page), "terms_sent")
        self.assertTrue(self.page.locator("#agree").is_checked())
        self.assertEqual(self.page.title(), "Submit")
        self.assertEqual(len(consent.TERMS_PIN.read_text()), 64)
        self.page.reload()
        self.assertIsNone(handler.advance(self.page))
        self.assertEqual(consent.Terms("APS").advance(self.page), "terms_sent")
        self.html += "<p>Updated obligations</p>"
        self.page.reload()
        self.assertEqual(consent.Terms("Science").advance(self.page), "terms_review")
        self.assertFalse(self.page.locator("#agree").is_checked())

    def test_aps_terms_heading_fieldset_and_separate_refusal(self):
        consent.set_enabled(True, terms=True)
        decline = '<input type=submit value="Refuse">'
        self.html = '<h2>Terms of Use</h2>' + TERMS.replace(decline, '<fieldset>').replace(
            '<label for="agree">', ' <!-- label --> <span>').replace('</label>', '</span>').replace(
            '</form>', '</fieldset></form>') + '<form method=post>' + decline + '</form>'
        self.page.goto(URL)
        self.assertEqual(consent.Terms("APS").advance(self.page), "terms_sent")
        self.assertEqual(self.page.title(), "Submit")
        self.html = TERMS
        self.page.reload()
        self.assertEqual(consent.Terms("Nature").advance(self.page), "terms_sent")

    def test_terms_reject_unrelated_or_ambiguous_forms(self):
        consent.set_enabled(True, terms=True)
        self.html = TERMS
        self.page.goto(URL.replace("ustc.edu.cn", "ustc.edu.cn.invalid"))
        self.assertIsNone(consent.Terms("Science").advance(self.page))
        self.page.goto(URL)
        self.assertIsNone(consent.Terms("PNAS").advance(self.page))
        for fragment in ("<input type=password>", "<input type=checkbox>", "<input type=radio>"):
            self.html = TERMS.replace("</form>", fragment + "</form>")
            self.page.goto(URL)
            self.assertEqual(consent.Terms("Science").advance(self.page), "terms_review")
        for old,new in (("www.carsi.edu.cn","other"), ("method=post","method=get"),
                        ("method=post","method=post action='https://example.org'"),
                        ('value="Submit"', 'value="Submit" formaction="https://example.org"')):
            self.html = TERMS.replace(old,new)
            self.page.goto(URL)
            self.assertEqual(consent.Terms("Science").advance(self.page), "terms_review")
            self.assertEqual(self.page.title(), "")
        self.assertFalse(consent.TERMS_PIN.exists())

    def test_accept_second_once(self):
        self.page.goto(URL)
        handler = consent.Consent("World Scientific")
        self.assertEqual(handler.advance(self.page), "consent_sent")
        self.assertEqual(self.page.title(), "changes")
        self.page.reload()
        self.assertIsNone(handler.advance(self.page))
        self.assertEqual(self.page.title(), "")

    def test_other_origins_disabled_or_unknown_publishers(self):
        self.page.goto(URL.replace("ustc.edu.cn", "ustc.edu.cn.invalid"))
        self.assertIsNone(consent.Consent("Science").advance(self.page))
        self.page.goto(URL)
        self.assertIsNone(consent.Consent("PNAS").advance(self.page))
        consent.set_enabled(False)
        self.assertIsNone(consent.Consent("Science").advance(self.page))
        self.assertEqual(self.page.title(), "")

    def test_manual_for_other_terms_or_unexpected_information(self):
        for before, after in (("student@", "staff@"), ("changes</label>", "is updated</label>"),
                              ("</table>", "<tr><td>Mail</td></tr></table>"),
                              ("checkbox checked", "checkbox"), ("method=post", "method=post action='https://example.org/'")):
            self.html = FORM.replace(before, after)
            self.page.goto(URL)
            self.assertEqual(consent.Consent("Science").advance(self.page), "consent_review")
            self.assertEqual(self.page.title(), "")
