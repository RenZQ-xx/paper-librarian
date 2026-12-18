"""Local navigation fixtures only; no external identity provider requests."""
import unittest
from urllib.parse import parse_qs, urlsplit
from contextlib import ExitStack
from playwright.sync_api import sync_playwright

from nature_downloader.aps import APSAdapter, APSInstitution, SCHOOL
from nature_downloader.auth import wait_for_access, _tandf_return
from nature_downloader.multi import Sessions
from nature_downloader.access import Access, detect_access
from nature_downloader.pnas import PNASAdapter
from nature_downloader.permissions import SHAREABLE
from nature_downloader.resolver import identify_article
from nature_downloader.ustc import LOGIN_URLS, DEDICATED_LOGIN_URLS, IDP

TF = "Taylor & Francis"
URL = "https://www.tandfonline.com/doi/abs/10.1080/09500340008244043"


class InstitutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.ctx = self.browser.new_context()
        self.addCleanup(self.ctx.close)
        self.page = self.ctx.new_page()

    def test_aps_span_opens_institution_without_using_password_button(self):
        self.page.set_content("""
        <h2>Log in via your institution</h2>
        <span hidden>Sign in</span><span onclick="document.querySelector('section').hidden=false">Sign in</span>
        <section hidden><input type=password><button onclick="document.title='wrong'">Sign in</button>
        <a href="#institution" onclick="document.title='institution'">Sign in via your Institution</a></section>""")
        APSAdapter().open_login(self.page)
        self.assertEqual(self.page.title(),"institution")

    def test_wayfinder_only_one_match(self):
        self.ctx.route("**/*",lambda r:r.fulfill(content_type="text/html",body=f"""
        <input type=search><button onclick="document.title='selected'">{SCHOOL}</button>
        <button onclick="document.title='wrong'">{SCHOOL} Press</button>"""))
        self.page.goto("https://wayfinder.openathens.net/")
        picker = APSInstitution()
        picker.advance(self.page)
        self.assertEqual(self.page.locator("input").input_value(),SCHOOL)
        picker.advance(self.page)
        self.assertEqual(self.page.title(),"selected")

    def test_aps_rechecks_choice_after_waiting_for_login_slot(self):
        self.ctx.route("**/*", lambda r: r.fulfill(content_type="text/html",
            body=f'<button onclick="document.title=1">{SCHOOL}</button>'))
        self.page.goto("https://wayfinder.openathens.net/")
        picker = APSInstitution()
        picker.advance(self.page, lambda: self.page.set_content(
            f'<input type="search" value="My school"><button onclick="document.title=1">{SCHOOL}</button>'))
        self.assertFalse(picker.selected)
        self.assertEqual(self.page.title(), "")

    def test_picker_preserves_user_input_and_ambiguous_results(self):
        self.ctx.route("**/*",lambda r:r.fulfill(content_type="text/html",body=f"""
        <input type=text value="My school"><button onclick="document.title='wrong'">{SCHOOL}</button>"""))
        self.page.goto("https://wayfinder.openathens.net/")
        APSInstitution().advance(self.page)
        self.assertEqual(self.page.locator("input").input_value(),"My school")
        self.page.set_content(f'<button onclick="document.title=1">{SCHOOL}</button>'*2)
        APSInstitution().advance(self.page)
        self.assertEqual(self.page.title(),"")

    def test_aps_saved_bilingual_school_with_action_prefix(self):
        self.ctx.route("**/*", lambda r:r.fulfill(content_type="text/html", body="Picker"))
        self.page.goto("https://wayfinder.openathens.net/")
        def button(school):
            return f"""<button class="wayfinder-item" onclick="document.title='selected'">
                <span>通过</span><span hidden>Need help?</span><span class="wayfinder-item-displayname">
                <span class="wayfinder-item-displayname-text">{school}</span></span></button>"""
        for school in (f"中国科学技术大学({SCHOOL})", f"中国科学技术大学（{SCHOOL}）"):
            self.page.set_content('<input type="search">' + button(school))
            picker = APSInstitution()
            picker.advance(self.page)
            self.assertTrue(picker.selected)
            self.assertFalse(picker.searched)
            self.assertEqual(self.page.title(), "selected")
        for html in (button("中国科学技术大学出版社"), button(SCHOOL + " Press"),
                     button("中国科学技术大学") + button(SCHOOL)):
            self.page.set_content(html)
            picker = APSInstitution()
            picker.advance(self.page)
            self.assertFalse(picker.selected)

    def test_tandf_detects_client_side_landing_and_verifies_once(self):
        login = LOGIN_URLS[TF]
        self.ctx._paper_ustc_shared = True
        def route(r):
            if r.request.url == login:
                return r.fulfill(content_type="text/html",body="""<script>
                  setTimeout(()=>history.replaceState(null,"","/home?instName=USTC"),150)
                </script>""")
            r.fulfill(content_type="text/html",body="<main>Full access</main>")
        self.ctx.route("**/*",route)
        visits=[]
        def refresh(page):
            visits.append(page)
            page.goto(URL)
        result=wait_for_access(self.page, identify_article(URL),
             lambda p:p.locator("main").inner_text()=="Full access",
             refresh,lambda:False,7,"",login_url=login)
        self.assertEqual(visits,[self.page])
        self.assertEqual(result.url,URL)

    def test_tandf_no_interruption_at_login_or_third_party(self):
        article=identify_article(URL)
        self.ctx.route("**/*",lambda r:r.fulfill(content_type="text/html",body="<input type=password>"))
        for url in (LOGIN_URLS[TF],"https://www.tandfonline.com/","https://idp.example.org/"):
            self.page.goto(url)
            self.assertFalse(_tandf_return(self.page,article,True))
        self.page.set_content("<main>Welcome</main>")
        self.assertFalse(_tandf_return(self.page,article,True))
        self.ctx.route("**/*",lambda r:r.fulfill(content_type="text/html",body="<main>Welcome</main>"))
        self.page.goto("https://tandfonline.com/?instName=USTC")
        self.assertTrue(_tandf_return(self.page,article,True))

    def test_verified_portal_profiles_are_shared_by_default(self):
        with ExitStack() as stack:
            default=Sessions(stack,False)
            extended=Sessions(stack,False,True)
            self.assertEqual(extended.shared,SHAREABLE)
            from nature_downloader.ustc import SHARED_PUBLISHERS
            self.assertEqual(len(SHARED_PUBLISHERS),14)
            self.assertEqual(extended.shared - SHARED_PUBLISHERS, {"arXiv", "Quantum", "Rinton Press", "Royal Society",
                              "Trusted PDF", "MDPI", "LMU edoc", "De Gruyter Brill"})
            self.assertEqual(default.shared,extended.shared)
            self.assertFalse(Sessions(stack,True).shared)
            for pub in ("Science","Optica Publishing Group","ACM Digital Library","Oxford Academic","World Scientific"):
                url = (LOGIN_URLS | DEDICATED_LOGIN_URLS)[pub]
                self.assertIn(pub,default.shared)
                self.assertIn(pub,extended.shared)
                params=parse_qs(urlsplit(url).query)
                self.assertEqual(params.get("idp",params.get("entityID",params.get("entity"))),[IDP])

    def test_pnas_subscription_prompt_overrides_pdf_metadata_and_opens_picker(self):
        url = "https://www.pnas.org/doi/10.1073/pnas.2606531123"
        body = """<meta name="citation_pdf_url" content="/doi/pdf/10.1073/pnas.2606531123">
            <a href="/doi/pdf/10.1073/pnas.2606531123">PDF</a>
            <h2>Get full access to this article</h2>
            <div inert><a href="/action/ssostart">
              <span>Institutional Login</span>
            </a></div>"""
        self.ctx.route("**/*",lambda r:r.fulfill(content_type="text/html",body=body))
        self.page.goto(url)
        adapter = PNASAdapter()
        self.assertEqual(detect_access(adapter.inspect(self.page,identify_article(url))),Access.NEEDS_AUTH)
        adapter.open_login(self.page)
        self.assertEqual(self.page.url,"https://www.pnas.org/action/ssostart")
