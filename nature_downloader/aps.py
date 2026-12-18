import re
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Page, TimeoutError

from .access import Evidence
from .pdf_viewer import read_native_pdf_retrying
from .resolver import APS_PATH, Article, TaskError, aps_path


AUTH_GATE = re.compile(r"^(Authorization Required|We need you to provide your credentials before accessing this content\.?)$", re.IGNORECASE)
PDF_NAME = re.compile(r"^(?:(?:Download|View) )?PDF$", re.IGNORECASE)
INSTITUTION = re.compile(r"^(?:Sign in|Log in|Access) (?:via|through|with) (?:your |an )?institution$", re.I)
SIGN_IN = re.compile(r"^(?:Sign in|Log in)$", re.I)
SCHOOL = "University of Science and Technology of China"
SCHOOL_CN = "中国科学技术大学"
_EN = re.escape(SCHOOL).replace(r"\ ", r"\s+")
# The saved OpenAthens choice includes a separate localized action prefix.
# Match complete institution names only, including the bilingual listing.
SCHOOL_CHOICE = re.compile(
    rf"^\s*(?:(?:通过|via|through)\s*)?"
    rf"(?:{SCHOOL_CN}(?:\s*[(（]\s*{_EN}\s*[)）])?|"
    rf"{_EN}(?:\s*[(（]\s*{SCHOOL_CN}\s*[)）])?)\s*$", re.I)


class APSInstitution:
    """One search and at most one unambiguous choice in the official picker."""
    def __init__(self):
        self.searched = False
        self.done = False
        self.selected = False

    def advance(self, page, before_select=None):
        parts = urlsplit(page.url)
        if self.done or parts.scheme != "https" or parts.netloc != "wayfinder.openathens.net":
            return
        fields = page.locator('input[type="search"], input[type="text"], input:not([type])').filter(visible=True)
        name = page.locator(".wayfinder-item-displayname-text").filter(visible=True, has_text=SCHOOL_CHOICE)
        saved = page.locator("button.wayfinder-item").filter(visible=True, has=name)
        choices = page.locator('a, button, [role="option"], [role="link"]').filter(
            visible=True, has_text=SCHOOL_CHOICE).or_(saved)
        count = choices.count()
        field_count = fields.count()
        if count > 1 or field_count > 1:
            self.done = True
            return
        if field_count == 1:
            field = fields.first
            text = field.input_value(timeout=800)
            if text and text not in (SCHOOL, SCHOOL_CN):
                self.done = True
                return
            if not self.searched and not text and not saved.count():
                self.searched = True
                field.fill(SCHOOL, timeout=1200)
                return
        if count == 1:
            if before_select:
                before_select()
                # Waiting for another login may change the page or the selection.
                return self.advance(page)
            self.done = True
            choices.click(timeout=2000)
            self.selected = True


def _login_control(page, name):
    # The journals header renders "Sign in" inside a span. The dialog
    # also contains a different Sign In button for password submission.
    controls = page.get_by_role("link", name=name).or_(page.get_by_role("button", name=name))
    if name is SIGN_IN:
        controls = controls.or_(page.locator("span").filter(has_text=SIGN_IN))
    # "Log in via your institution" is also an inert h2 on restricted pages.
    return controls.filter(visible=True)


def read_aps_pdf(page, article, evidence, verification_timeout, *, metrics, timeouts):
    """Use the same visible link checked by APSAdapter, including its article ID."""
    expected = aps_path(evidence.pdf_url).casefold()

    def matches(url):
        return (aps_path(url) or "").casefold() == expected

    return read_native_pdf_retrying(
        page, evidence.pdf_button, article.publisher, matches_pdf=matches,
        matches_delivery=matches, verification_timeout=verification_timeout,
        metrics=metrics, timeouts=timeouts,
    )


class AcceptedWithoutPDF(TaskError):
    code = "accepted_no_pdf"


class APSAdapter:
    login_instructions = ("请在 APS 机构选择页搜索 University of Science and Technology of China。"
                          "若菜单未展开，请选 Sign in → Sign in via your Institution。")

    def open_login(self, page: Page) -> None:
        choices = _login_control(page, INSTITUTION)
        try:
            if not choices.count():
                # Never submit a personal account form if the dialog is already open.
                if not page.locator('input[type=password]:visible').count():
                    _login_control(page, SIGN_IN).first.click(timeout=4000)
            # APS may populate the menu asynchronously after it opens.
            choices.first.click(timeout=5000)
        except TimeoutError:
            # Keep the login window available to the user, including overlays.
            return

    def inspect(self, page: Page, article: Article) -> Evidence:
        route = APS_PATH.fullmatch(aps_path(article.url) or "")
        assert route is not None
        expected_pdf = f"/{route[1]}/pdf/10.1103/{route[2]}".lower()
        pdf_button = None
        pdf_url = None
        for link in page.get_by_role("link", name=PDF_NAME).all():
            if not link.is_visible() or not link.is_enabled(timeout=1000):
                continue
            href = link.get_attribute("href", timeout=1000)
            if href:
                candidate = urljoin(page.url, href)
                if (aps_path(candidate) or "").lower() == expected_pdf:
                    pdf_button, pdf_url = link, candidate
                    break

        restricted = any(label.is_visible() for label in page.get_by_text(AUTH_GATE).all())
        if (not restricted and pdf_button is None
                and "/accepted/" in route[0].casefold()):
            raise AcceptedWithoutPDF("APS 已接收论文，当前页面尚无正式 PDF，稍后再查。")
        institutional = page.get_by_role("link", name=INSTITUTION, include_hidden=True).or_(
            page.get_by_role("button", name=INSTITUTION, include_hidden=True))
        open_access = page.locator("main, article").get_by_text("Open Access", exact=True)
        return Evidence(
            access_meta="",
            open_access_badge=any(label.is_visible() for label in open_access.all()),
            preview=restricted,
            institution_entry=restricted and bool(institutional.count() or _login_control(page, SIGN_IN).count()),
            pdf_url=pdf_url,
            pdf_button=pdf_button,
        )
