"""Independent opt-ins for USTC CARSI terms and library attribute release."""
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error

from .permissions import HOME
from .ustc import ARTICLE_SSO, SHARED_PUBLISHERS

SETTING = HOME / "ustc-library-consent.enabled"
TERMS_SETTING = HOME / "ustc-carsi-terms.enabled"
TERMS_PIN = HOME / "ustc-carsi-terms.sha256"


def set_enabled(enabled, *, terms=False):
    path = TERMS_SETTING if terms else SETTING
    if enabled:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    else:
        path.unlink(missing_ok=True)


_TERMS = r"""async expected => {
    const origin = 'https://idp.ustc.edu.cn';
    const official = u => u.origin === origin && u.pathname.startsWith('/idp/profile/');
    const norm = s => s.replace(/[\u200b\ufeff]/g,'').replace(/\s+/g, ' ').trim().toLowerCase();
    const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
    if (window !== window.top || !official(location) || !document.body) return 'other';
    const text = () => {
        let t = document.body.innerText;
        for (const element of document.querySelectorAll('iframe,textarea')) {
            if (!visible(element)) continue;
            if (element.tagName === 'IFRAME') {
                const doc = element.contentDocument;
                if (!doc || !doc.body || doc.readyState !== 'complete') return '';
                t += ' ' + doc.body.innerText;
            } else if (element.readOnly) t += ' ' + element.value;
        }
        // Some publishers add a heading above the same CARSI document.
        return norm(t).replace(/^terms of use\s+/, '');
    };
    const inspect = () => {
        const boxes = document.querySelectorAll('input[type=checkbox]');
        if (!boxes.length || !norm(document.body.innerText).includes('i accept the terms of use'))
            return 'other';
        const box = boxes[0], form = box.form;
        if (boxes.length !== 1 || !form || !visible(box) || box.disabled ||
            !official(new URL(form.action)) || form.method !== 'post' ||
            (form.target && form.target !== '_self') || document.querySelector('input[type=password],input[type=radio]'))
            return 'manual';
        let sibling = box.nextSibling;
        while (sibling && (sibling.nodeType === 8 || !norm(sibling.textContent))) sibling = sibling.nextSibling;
        const caption = box.labels.length === 1 ? box.labels[0].innerText : sibling?.textContent || '';
        if (box.labels.length > 1 || norm(caption) !== 'i accept the terms of use') return 'caption';
        const buttons = [...form.elements].filter(e => e.type === 'submit' || e.type === 'button');
        const name = e => norm(e.tagName === 'INPUT' ? e.value : e.innerText);
        const submit = buttons.find(e => name(e) === 'submit');
        const refusals = [...document.querySelectorAll('button,input[type=submit],input[type=button]')]
            .filter(e => visible(e) && name(e) === 'refuse');
        if (refusals.length !== 1 || buttons.some(e => e !== submit && e !== refusals[0]) ||
            !submit || !visible(submit) || submit.type !== 'submit' ||
            submit.hasAttribute('formaction') || submit.hasAttribute('formmethod') ||
            submit.hasAttribute('formtarget') ||
            [...form.elements].some(e => e !== box && !buttons.includes(e) &&
                e.type !== 'hidden' && e.tagName !== 'FIELDSET' &&
                !(e.tagName === 'TEXTAREA' && e.readOnly))) return 'controls';
        return {box, submit};
    };
    const control = inspect();
    if (typeof control === 'string') return control;
    const body = text();
    if (document.readyState === 'loading' || (!body && document.readyState !== 'complete')) return 'other';
    if (!body.includes('welcome to china cernet federation') ||
        !body.includes('university of science and technology of china') ||
        !body.includes('by using our services, you are agreeing to these terms') ||
        !body.includes('www.carsi.edu.cn') || !body.includes('passport.ustc.edu.cn/login') ||
        !body.includes('identity provider') || !body.includes('ustc cas')) return 'document';
    const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(body));
    const hash = [...new Uint8Array(bytes)].map(n => n.toString(16).padStart(2,'0')).join('');
    if (!expected) return hash;
    const now = inspect();
    if (expected !== hash || !official(location) || now.box !== control.box ||
        now.submit !== control.submit || text() !== body) return 'manual';
    if (!now.box.checked) {
        now.box.click();
        return 'selected';
    }
    if (now.submit.disabled) return 'manual';
    now.submit.click();
    return 'accepted';
}"""


class Terms:
    """Handle the pictured CARSI page once, separately from attribute release."""
    def __init__(self, publisher):
        self.done = publisher not in (SHARED_PUBLISHERS | ARTICLE_SSO)
        self.review_reason = None

    def advance(self, tab):
        parts = urlsplit(tab.url)
        if (self.done or parts.scheme != "https" or parts.netloc != "idp.ustc.edu.cn"
                or not parts.path.startswith("/idp/profile/") or not TERMS_SETTING.is_file()):
            return None
        try:
            result = tab.evaluate(_TERMS, None)
        except Error:
            # A departing IdP document may disappear before detection. The
            # read-only pass cannot submit and needs no user intervention.
            return None
        try:
            if result == "other":
                return None
            self.review_reason = result if result in {"caption", "controls", "document"} else "form"
            if re.fullmatch("[0-9a-f]{64}", result):
                # All lanes share one thread. Pin the first matching version
                # before any browser call can yield to another lane.
                try:
                    with TERMS_PIN.open("x", encoding="ascii") as f:
                        f.write(result)
                except FileExistsError:
                    pass
                self.review_reason = "version"
                if TERMS_PIN.read_text("ascii") == result and TERMS_SETTING.is_file():
                    self.review_reason = "recheck"
                    state = tab.evaluate(_TERMS, result)
                    if state == "selected" and TERMS_SETTING.is_file():
                        state = tab.evaluate(_TERMS, result)
                    self.done = True
                    return "terms_sent" if state == "accepted" else "terms_review"
        except (OSError, UnicodeError, Error):
            # Never replay an uncertain submission.
            pass
        self.done = True
        return "terms_review"


# Only return a disposition from the browser. No form data, identifiers or
# callback URLs are returned, logged, stored or sent to a different origin.
_HANDLE = r"""() => {
    const origin = 'https://idp.ustc.edu.cn';
    if (location.origin !== origin || !location.pathname.startsWith('/idp/profile/'))
        return 'other';
    const norm = s => s.replace(/\s+/g,' ').trim().toLowerCase();
    const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
    const radios = Array.from(document.querySelectorAll('input[type=radio]'));
    if (!radios.length || !norm(document.body.innerText).includes('information release consent duration'))
        return 'other';
    if (radios.length !== 3 || !radios.every(r => visible(r) && !r.disabled))
        return 'manual';
    const [once, changed, all] = radios;
    const form = changed.form;
    if (!form || !changed.name || !radios.every(r => r.form === form && r.name === changed.name)
        || form.method !== 'post' || new URL(form.action).origin !== origin
        || !new URL(form.action).pathname.startsWith('/idp/profile/')
        || form.querySelector('input[type=password]')) return 'manual';
    const caption = r => {
        if (r.labels.length === 1) return norm(r.labels[0].innerText);
        let n = r.nextSibling;
        while (n && !norm(n.textContent)) n = n.nextSibling;
        return n ? norm(n.textContent) : '';
    };
    if (caption(once) !== 'ask me again at next login' ||
        caption(changed) !== 'ask me again if information to be provided to this service changes' ||
        caption(all) !== 'do not ask me again' || all.checked) return 'manual';
    const rows = Array.from(document.querySelectorAll('table tr'));
    const info = rows.map(r => norm(r.innerText)).filter(t => t && t !== 'information to be provided to service');
    if (info.length !== 2 ||
        !info.includes('entitlement urn:mace:dir:entitlement:common-lib-terms') ||
        !info.includes('scoped affiliation student@ustc.edu.cn')) return 'manual';
    const boxes = Array.from(document.querySelectorAll('input[type=checkbox]'));
    if (boxes.length !== 2 || boxes.some(b => b.form !== form || !b.checked ||
        !visible(b) || !info.includes(norm(b.closest('tr')?.innerText || '')))) return 'manual';
    const accepts = Array.from(form.querySelectorAll('input[type=submit],button'))
        .filter(e => norm(e.tagName === 'INPUT' ? e.value : e.innerText) === 'accept');
    const accept = accepts[0];
    if (accepts.length !== 1 || accept.disabled || !visible(accept) || accept.form !== form ||
        accept.type !== 'submit' || accept.hasAttribute('formaction') || accept.hasAttribute('formmethod'))
        return 'manual';
    if (!changed.checked) {
        changed.click();
        return 'selected';
    }
    if (!changed.checked || once.checked || all.checked) return 'manual';
    accept.click();
    return 'accepted';
}"""


class Consent:
    """At most one submission for a shared publisher's interactive login."""
    def __init__(self, publisher):
        self.done = publisher not in (SHARED_PUBLISHERS | ARTICLE_SSO)

    def advance(self, tab):
        if self.done:
            return None
        parts = urlsplit(tab.url)
        if (parts.scheme != "https" or parts.netloc != "idp.ustc.edu.cn"
                or not parts.path.startswith("/idp/profile/") or not SETTING.is_file()):
            return None
        try:
            result = tab.evaluate(_HANDLE)
            if result == "selected":
                # Revalidate the entire document after any change handlers.
                result = tab.evaluate(_HANDLE)
            if result == "other":
                return None
        except Error:
            # A navigation may already have begun. Never replay a submission.
            result = "manual"
        self.done = True
        return "consent_sent" if result == "accepted" else "consent_review"
