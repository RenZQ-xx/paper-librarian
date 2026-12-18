"""Legacy article pages where a visible PDF control also appears for guests."""
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from playwright.sync_api import TimeoutError

from .access import Evidence
from .collections_pdf import declared_doi
from .pdf_viewer import read_native_pdf_retrying
from .resolver import NAIST, PT_FEATURES, TaskError, additional_page


def _target(article, link):
    publisher, identifier = additional_page(article.url)
    container = link.locator("..")
    if publisher == NAIST:
        raw = container.locator("input.l_intro_btn_url").get_attribute("value", timeout=2000)
    else:
        raw = container.get_attribute("data-pdf", timeout=2000)
    url = urljoin(article.url, raw or "")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != urlsplit(article.url).netloc or parts.fragment:
        raise TaskError("文献下载入口离开原站，已停止。")
    query = parse_qs(parts.query, keep_blank_values=True)
    if publisher == NAIST:
        if (parts.path != "/opac/dl/page" or query.get("format") != ["pdf"]
                or query.get("id") != ["mc" + identifier]
                or len(query.get("id_parent", [])) != 1 or not re.fullmatch(r"m\d+", query["id_parent"][0])):
            raise TaskError("NAIST PDF 控件与原论文记录不符。")
    elif (parts.path != "/pdf-download" or any(
            len(query.get(key, [])) != 1 or not query[key][0] for key in ("file", "content"))):
        raise TaskError("Physics Today 正文未提供可核验的 PDF 控件。")
    return url


class PhysicsTodayAdapter:
    login_instructions = "请在 Physics Today 选择 Sign In，使用具有 PDF 权限的账号登录，返回原论文。"

    def inspect(self, page, article):
        if not article.matches(page.url):
            raise TaskError("Physics Today 论文地址已改变。")
        slug = additional_page(article.url)[1]
        dois = declared_doi(page)
        doi = next(iter(dois), "")
        if (len(dois) != 1 or not re.fullmatch(r"10\.1063/[\w.-]+", doi)
                or PT_FEATURES.get(doi, slug) != slug
                or any(slug == value and doi != key for key, value in PT_FEATURES.items())):
            raise TaskError("Physics Today 页面 DOI 缺失或与论文不符。")
        control = page.locator('div.RichTextArticleBody[data-pdf] > p.pdfOnly[role="link"][data-pdf-link-bound="true"]')
        try:
            control.first.wait_for(state="visible", timeout=4000)
        except TimeoutError:
            if page.get_by_text("Sign In", exact=True).filter(visible=True).count():
                return Evidence("no", False, True, True, None, None)
            raise TaskError("未找到 Physics Today 正文中的可见 PDF 入口。") from None
        if control.count() != 1:
            raise TaskError("Physics Today 正文的 PDF 入口不唯一。")
        _target(article, control)
        # An anonymous reader can see the link while the PDF endpoint returns 403.
        if page.get_by_text("Sign In", exact=True).filter(visible=True).count():
            return Evidence("no", False, True, True, None, None)
        if not page.get_by_text("Sign Out", exact=True).filter(visible=True).count():
            raise TaskError("无法确认 Physics Today 登录状态。")
        return Evidence("", False, False, False, None, control)

    def open_login(self, page):
        page.get_by_text("Sign In", exact=True).filter(visible=True).first.click(timeout=5000)


class NaistAdapter:
    login_instructions = "请在 NAIST 图书馆选择登录（ログイン），完成该校认证后返回原文记录。"

    def inspect(self, page, article):
        if not article.matches(page.url):
            raise TaskError("NAIST 论文记录已改变。")
        control = page.locator("#lid_intro_btn_im button#lid_intro_button_tag_im")
        if control.count() != 1 or not control.is_visible() or control.inner_text().strip() != "PDF":
            raise TaskError("NAIST 未显示单篇论文的 PDF 按钮。")
        _target(article, control)
        if page.get_by_text(re.compile(r"^(ゲストさん|Guest)$", re.I)).filter(visible=True).count():
            return Evidence("no", False, True, True, None, None)
        return Evidence("", False, False, False, None, control)

    def open_login(self, page):
        page.get_by_text(re.compile(r"^(ログイン|Log ?in)$", re.I)).filter(visible=True).first.click(timeout=5000)


def read_gated_pdf(page, link, article, verification_timeout, *, metrics=None, timeouts=None):
    """Accept only the button's own URL and observed same-origin HTTP redirects."""
    target = _target(article, link)
    allowed = {target}

    def follow(response):
        if response.url in allowed and response.status in {301, 302, 303, 307, 308}:
            dest = urljoin(response.url, response.headers.get("location", ""))
            parts = urlsplit(dest)
            if parts.scheme == "https" and parts.netloc == urlsplit(target).netloc:
                allowed.add(dest)

    page.context.on("response", follow)
    try:
        return read_native_pdf_retrying(
            page, link, article.publisher, matches_pdf=allowed.__contains__,
            matches_delivery=allowed.__contains__, verification_timeout=verification_timeout,
            metrics=metrics, timeouts=timeouts, use_keyboard=False,
        )
    finally:
        page.context.remove_listener("response", follow)
