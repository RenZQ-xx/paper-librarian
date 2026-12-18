import unittest
from contextlib import contextmanager,nullcontext
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from threading import Thread
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock,patch

from playwright.sync_api import sync_playwright

from nature_downloader.access import Evidence
from nature_downloader.browser import browser_session
from nature_downloader.resolver import Article,TaskError
from nature_downloader.workflow import process_article


class TabCleanupTest(unittest.TestCase):
    def test_restored_page_arriving_during_blank_creation_is_closed(self):
        from nature_downloader.tabs import prepare_session_tabs
        ctx = SimpleNamespace(pages=[])
        blank, late = Mock(), Mock()
        late.is_closed.return_value = False
        def create():
            ctx.pages.extend([late, blank])
            return blank
        ctx.new_page = create
        self.assertEqual(prepare_session_tabs(ctx), 1)
        late.close.assert_called_once()
        blank.close.assert_not_called()

    def test_both_browser_paths_clean_start_and_exit_without_losing_session_cookie(self):
        with sync_playwright() as pw,pw.chromium.launch() as browser:
            for publisher in ('ScienceDirect',None):
                for fail in (False,True,'cancel'):
                    with self.subTest(publisher=publisher,fail=fail):
                        context=browser.new_context()
                        context.add_cookies([dict(name='institution_session',value='fixture',url='https://example.test')])
                        old=context.new_page();old.set_content('<h1>Restored article</h1>')
                        at_close=[]
                        @contextmanager
                        def launched(*args,**kwargs):
                            try:yield context
                            finally:
                                at_close.extend(p.url for p in context.pages)
                                context.close()
                        # The plain Chromium path owns close() itself.
                        original_close=context.close
                        def close():
                            at_close.extend(p.url for p in context.pages)
                            original_close()
                        fake_pw=SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=lambda **kwargs:context))
                        @contextmanager
                        def playwright():yield fake_pw
                        patcher=(patch('nature_downloader.browser._cloak_browser_session',launched) if publisher else
                                 patch('nature_downloader.browser.sync_playwright',playwright))
                        context.route('**/*',lambda route:route.fulfill(content_type='text/html',body='Fixture'))
                        closer=patch.object(context,'close',close) if publisher is None else nullcontext()
                        with patcher,closer:
                            try:
                                with browser_session(publisher=publisher) as active:
                                    self.assertTrue(old.is_closed())
                                    self.assertEqual([p.url for p in active.pages],['about:blank'])
                                    self.assertEqual(active.cookies()[0]['value'],'fixture')
                                    active.pages[0].goto('https://example.test/used-anchor')
                                    active.new_page().set_content('<h1>Task popup</h1>')
                                    if fail=='cancel':raise KeyboardInterrupt('fixture task failure')
                                    if fail:raise RuntimeError('fixture task failure')
                            except (RuntimeError,KeyboardInterrupt) as exc:
                                if not fail:raise
                                self.assertEqual(str(exc),'fixture task failure')
                        self.assertTrue(at_close)
                        self.assertTrue(all(url=='about:blank' for url in at_close),at_close)

    def test_persistent_restart_restores_session_cookie_without_reopening_article(self):
        hits=[]
        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path);body=b'<h1>Article</h1>'
                self.send_response(200);self.send_header('Content-Length',str(len(body)))
                self.end_headers();self.wfile.write(body)
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Site)
        thread=Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        origin=f'http://127.0.0.1:{server.server_port}'
        with TemporaryDirectory() as temporary,sync_playwright() as pw:
            @contextmanager
            def launch(*args,**kwargs):
                context=pw.chromium.launch_persistent_context(Path(temporary)/'profile',headless=False,args=['--restore-last-session'])
                try:yield context
                finally:context.close()
            with patch('nature_downloader.browser._cloak_browser_session',launch):
                with browser_session(publisher='ScienceDirect') as context:
                    context.add_cookies([dict(name='institution_session',value='fixture',url=origin)])
                    context.new_page().goto(origin+'/article')
                count=hits.count('/article')
                with browser_session(publisher='ScienceDirect') as context:
                    self.assertTrue(any(c['name']=='institution_session' and c['value']=='fixture' and c['expires']==-1 for c in context.cookies()))
                    self.assertEqual([p.url for p in context.pages],['about:blank'])
                    context.pages[0].wait_for_timeout(200)
                    self.assertEqual(hits.count('/article'),count)

    def test_task_completion_and_failure_stop_article_and_popup_background_requests(self):
        origin='https://example.test'
        with sync_playwright() as pw,pw.chromium.launch() as browser,TemporaryDirectory() as temporary:
            for owns_page in (False,True):
                for fail in (None,TaskError,KeyboardInterrupt):
                    with self.subTest(owns_page=owns_page,fail=fail),browser.new_context() as context:
                        hits=[]
                        def route(request):
                            hits.append(request.request.url)
                            request.fulfill(content_type='text/html',body='<script>setInterval(()=>fetch("/heartbeat"),25)</script>Article')
                        context.route('**/*',route)
                        anchor=context.new_page()
                        source=None if owns_page else context.new_page()
                        popup=None;article_page=None
                        def download(page,*args,**kwargs):
                            nonlocal popup,article_page
                            article_page=page;popup=context.new_page();popup.goto(origin+'/popup')
                            if fail:raise fail('fixture download failure')
                            return Path(temporary)/'paper.pdf'
                        adapter=Mock();adapter.inspect.return_value=Evidence('yes',False,False,False,origin+'/pdf',None)
                        def visit(page,url,**kwargs):page.goto(url)
                        with patch('nature_downloader.workflow.visit',visit),\
                             patch('nature_downloader.workflow.identify_article',return_value=Article('fixture',origin+'/article','Nature')),\
                             patch.dict('nature_downloader.workflow.ADAPTERS',{'Nature':adapter}),\
                             patch('nature_downloader.workflow.download_pdf',download):
                            try:process_article(context,origin+'/article',Path(temporary),lambda:False,None,page=source)
                            except (TaskError,KeyboardInterrupt):
                                if not fail:raise
                        self.assertTrue(popup.is_closed())
                        if owns_page:self.assertTrue(article_page.is_closed())
                        else:self.assertEqual(source.url,'about:blank')
                        before=len(hits);anchor.wait_for_timeout(200)
                        self.assertEqual(len(hits),before)


if __name__=='__main__':unittest.main()
