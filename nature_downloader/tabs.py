"""Own tab lifetimes inside a downloader's dedicated browser context."""
import logging
from contextlib import contextmanager

from playwright.sync_api import BrowserContext,Error,Page

log=logging.getLogger(__name__)


class WorkTabs:
    """Track only descendants of one parallel work page, including nested popups."""
    def __init__(self, source):
        self.source = source
        self.children = []
        self.watchers = []
        source._paper_work_tabs = self
        source.on("popup", self.track)

    def track(self, popup):
        if popup in self.children:
            return
        self.children.append(popup)
        for listener in list(self.watchers):
            listener(popup)
        popup.on("popup", self.track)

    def close(self, *, keep=False):
        count = 0
        try:
            if not keep and not self.source.is_closed():
                self.source.goto("about:blank", wait_until="domcontentloaded", timeout=10000)
        except Error:
            try:
                self.source.close()
            except Error:
                pass
        finally:
            self.source.remove_listener("popup", self.track)
            self.source._paper_work_tabs = None
        for child in self.children:
            try:
                child.remove_listener("popup", self.track)
                if not child.is_closed():
                    child.close()
                    count += 1
            except Error:
                log.warning("并行检查弹窗已关闭或无法清理，将在会话结束时统一收尾。")
        return count


def auxiliary_page(source):
    """Bind explicit reader tabs before navigating them, just like a popup."""
    child = source.context.new_page()
    owner = getattr(source, "_paper_work_tabs", None)
    if isinstance(owner, WorkTabs):
        owner.track(child)
    return child


def _reset_session_tabs(context: BrowserContext) -> int:
    # Closing the last headful window can end session-only authentication.
    # Create the blank replacement before closing any restored/task windows.
    blank=context.new_page()
    context._paper_blank_page=blank
    # Chromium may finish restoring tabs while new_page() pumps browser events.
    previous=[page for page in context.pages if page is not blank]
    for page in previous:
        if not page.is_closed():page.close()
    return len(previous)


def prepare_session_tabs(context: BrowserContext) -> int:
    if getattr(context,'_paper_tabs_prepared',False) is True:
        return context._paper_restored_tabs_closed
    count=_reset_session_tabs(context)
    context._paper_tabs_prepared=True
    context._paper_restored_tabs_closed=count
    log.info('标签页｜清理专用实例恢复的 %d 个旧标签页，保留空白窗口。',count)
    return count


@contextmanager
def managed_session_tabs(context: BrowserContext):
    prepare_session_tabs(context)
    try:yield context
    finally:
        try:_reset_session_tabs(context)
        except Error:
            # The owner still closes the context (including on browser errors).
            log.warning('标签页｜退出前清理未完成，将关闭专用浏览器实例。')


def close_task_tabs(context: BrowserContext,before: set[Page],source: Page,*,owns_source: bool, keep: bool = False) -> int:
    try:
        created=[page for page in context.pages if page not in before]
        if owns_source and source not in created and not source.is_closed():created.append(source)
        blank=getattr(context,'_paper_blank_page',None)
        if blank is None or blank.is_closed() or blank.url!='about:blank' or blank in created or blank is source:
            blank=next((page for page in context.pages if page not in created and page is not source
                        and not page.is_closed() and page.url=='about:blank'),None)
            if blank is None:
                # A borrowed work page stays alive and is neutralized below;
                # reserve it rather than creating an extra window every task.
                blank=source if not owns_source and not source.is_closed() else context.new_page()
            context._paper_blank_page=blank
        closed=0
        for page in created:
            if page is not blank and not page.is_closed():page.close();closed+=1
        if not keep and not owns_source and not source.is_closed():
            source.goto('about:blank',wait_until='domcontentloaded',timeout=10000)
        # Chromium can deliver an immediate PDF denial before announcing the
        # popup. Closing or blanking the source pumps those pending page events.
        for page in context.pages:
            if page not in before and page is not blank and page is not source and not page.is_closed():
                page.close()
                closed += 1
        return closed
    except Error:
        log.warning('标签页｜任务页面已关闭或无法清理；结束时由专用浏览器统一收尾。')
        return 0
