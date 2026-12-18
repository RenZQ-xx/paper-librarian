import re
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

from playwright.sync_api import Page

from .access import Evidence
from .resolver import Article, iop_doi, iop_path


PDF_LABEL = re.compile(r"^(?:(?:Download|View) )?PDF(?: Opens in a new tab\.)?$", re.IGNORECASE)
LOGIN_LABEL = re.compile(
    r"^(?:Institution(?:al)? (?:log ?in|sign in)(?: via Athens\/Shibboleth)?|"
    r"(?:Log ?in|Sign in) via (?:your institution|OpenAthens\/Shibboleth)|"
    r"IOPscience (?:log ?in|sign in)|Access through your institution)$",
    re.IGNORECASE,
)
RESTRICTED = re.compile(
    r"^(?:Purchase this article(?: from our trusted document delivery partners\.?)?|"
    r"Buy this article|You do not have access to this article\.?|"
    r"(?:Log in|Sign in) to access (?:this|the) (?:article|full text)\.?)$|"
    r"The computer you are using is not registered by an institution with a subscription to this article\.",
    re.IGNORECASE,
)
OPEN_ACCESS = re.compile(r"^Open Access$", re.IGNORECASE)
INSTITUTION_LOGIN = "https://myiopscience.iop.org/signin"


def iop_institution_login_url(article: Article) -> str:
    parts = urlsplit(article.url)
    target = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return f"{INSTITUTION_LOGIN}?{urlencode({'origin': 'oa', 'target_link_uri': target})}"


class IOPscienceAdapter:
    login_instructions = (
        "请在 IOPscience 的机构选择页搜索你的学校并完成认证。"
        "若登录后未返回原论文，请在当前标签页重新打开原论文，或在终端按回车。"
    )

    def inspect(self, page: Page, article: Article) -> Evidence:
        doi = iop_doi(article.url)
        expected_pdf = f"/article/{doi}/pdf"
        pdf_button = None
        for link in page.get_by_role("link", name=PDF_LABEL).all():
            if not link.is_visible() or not link.is_enabled():
                continue
            href = link.get_attribute("href", timeout=1000)
            if href and (iop_path(urljoin(page.url, href)) or "").lower().rstrip("/") == expected_pdf:
                pdf_button = link
                break

        is_open = any(label.is_visible() for label in page.get_by_text(OPEN_ACCESS).all())
        restricted = any(label.is_visible() for label in page.get_by_text(RESTRICTED).all())
        login_controls = page.get_by_role("link", name=LOGIN_LABEL).or_(page.get_by_role("button", name=LOGIN_LABEL))
        login_entry = any(control.is_visible() and control.is_enabled() for control in login_controls.all())
        generic_error = pdf_button is None and page.title().strip() == "IOPscience::.. Error!"
        return Evidence(
            access_meta="",
            open_access_badge=is_open,
            preview=generic_error or (not is_open and (restricted or (pdf_button is None and login_entry))),
            institution_entry=login_entry or generic_error or restricted,
            pdf_url=None,
            pdf_button=pdf_button,
            save_pdf_link=True,
        )
