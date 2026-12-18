import re
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Page

from .tabs import auxiliary_page
from .access import Evidence
from .pdf_viewer import read_native_pdf_retrying
from .resolver import AIP_ARTICLE_PATH, AIP_DOI, Article, TaskError, aip_path


LOGIN_LABEL = re.compile(
    r"^(?:(?:Sign in|Log in|Access) (?:via|through|with) (?:your |an )?institution|"
    r"Institutional (?:login|log in|sign in)|Sign in with OpenAthens)$",
    re.IGNORECASE,
)
RESTRICTED = re.compile(r"You do not (?:currently )?have access to this (?:article|content)", re.IGNORECASE)


def _official_pdf(article: Article, dois: list[str], href: str) -> str | None:
    route = AIP_ARTICLE_PATH.fullmatch(aip_path(article.url) or "")
    assert route is not None
    journal, location, identifier = route.groups()
    # The AVS migration added a society namespace to the journal URL.
    # Back issues can still link to the short, unprefixed PDF path.
    slug = journal.casefold().rsplit('/', 1)[1]
    society = 'avs' if journal.casefold().startswith('/avs/') or (
        journal.count('/') == 1 and any(doi.startswith('10.1116/') for doi in dois)
    ) else 'aip'
    allowed = []
    for prefix in (f'/{society}/{slug}/article-pdf/', f'/{slug}/article-pdf/'):
        allowed.append(f'{prefix}{identifier}/')
        if location:
            allowed.append(f'{prefix}{location.lower()}')
        for doi in dois:
            if AIP_DOI.fullmatch(doi):
                allowed.append(f'{prefix}doi/{doi.lower()}/')
    url = urljoin(article.url, href)
    path = (aip_path(url) or '').lower()
    return url if path.endswith('.pdf') and path.startswith(tuple(allowed)) else None


def read_aip_pdf(page, article, evidence, verification_timeout, *, metrics=None, timeouts=None):
    """Download only the official source and assets issued in its redirect chain."""
    href = evidence.pdf_url
    if href is None and evidence.pdf_button is not None:
        href = evidence.pdf_button.get_attribute('href', timeout=1000)
    dois = page.locator('meta[name="citation_doi"]').evaluate_all('nodes => nodes.map(n => n.content)')
    source = _official_pdf(article, dois, href or '')
    if source is None:
        raise TaskError('AIP 未提供与原论文一致的正式 PDF 地址。')
    allowed = {source}
    context = page.context

    def follow(request):
        previous = request.redirected_from
        if previous is not None and previous.url in allowed and urlsplit(request.url).scheme == urlsplit(source).scheme:
            allowed.add(request.url)

    def activate():
        tab = auxiliary_page(page)
        tab.goto(source, referer=page.url, wait_until='domcontentloaded', timeout=30000)

    context.on('request', follow)
    try:
        return read_native_pdf_retrying(
            page, evidence.pdf_button, article.publisher, metrics=metrics, timeouts=timeouts,
            matches_pdf=lambda url: url in allowed, matches_delivery=lambda url: url in allowed,
            verification_timeout=verification_timeout, activate=activate, use_keyboard=False,
        )
    finally:
        context.remove_listener('request', follow)


class AIPAdapter:
    login_instructions = (
        "请使用 AIP Publishing 的机构登录入口完成认证。"
        "若登录后未返回原论文，请在当前标签页重新打开原论文，或在终端按回车。"
    )

    def inspect(self, page: Page, article: Article) -> Evidence:
        # One DOM snapshot replaces repeated accessibility-tree round trips.
        snapshot = page.evaluate('''() => {
            const visible = n => {
                const style = getComputedStyle(n);
                return style.visibility !== 'hidden' && style.visibility !== 'collapse'
                    && n.getClientRects().length > 0 && !n.disabled && n.getAttribute('aria-disabled') !== 'true';
            };
            const pdfs = [...document.querySelectorAll('a[href*="article-pdf"]')];
            return {
                dois: [...document.querySelectorAll('meta[name="citation_doi"]')].map(n => n.content),
                pdfs: pdfs.map((n,index) => ({index,href:n.href,visible:visible(n)})),
                metadata: [...document.querySelectorAll('meta[name="citation_pdf_url"]')].map(n => n.content),
                labels: (document.body?.innerText || '').split('\\n').map(s => s.trim()),
                controls: [...document.querySelectorAll('a,button,[role="button"]')].filter(visible)
                    .map(n => (n.getAttribute('aria-label') || n.innerText || '').replace(/\\s+/g,' ').trim())
            };
        }''')
        pdf_button = None; pdf_url = None
        for link in snapshot['pdfs']:
            candidate = _official_pdf(article, snapshot['dois'], link['href'])
            if link['visible'] and candidate:
                pdf_button = page.locator('a[href*="article-pdf"]').nth(link['index'])
                pdf_url = candidate
                break
        if pdf_button is None:
            for candidate in snapshot['metadata']:
                pdf_url = _official_pdf(article, snapshot['dois'], candidate)
                if pdf_url is not None:
                    break
        open_badge = 'Open Access' in snapshot['labels']
        restricted = any(RESTRICTED.search(label) for label in snapshot['labels'])
        login_entry = any(LOGIN_LABEL.fullmatch(label) for label in snapshot['controls'])
        if getattr(page.context, "_paper_ustc_shared", False) is True and not open_badge:
            # In the shared session a known institutional entry exists even if
            # the publisher hides it inside a collapsed Sign In menu.
            login_entry |= restricted or (not pdf_button and any(
                label.casefold() in {"sign in", "log in"} for label in snapshot["controls"]))
        return Evidence(
            access_meta="",
            open_access_badge=open_badge,
            preview=restricted,
            institution_entry=login_entry,
            pdf_url=pdf_url,
            pdf_button=pdf_button,
            save_pdf_link=True,
        )
