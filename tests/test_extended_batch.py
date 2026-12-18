import json
import unittest
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from nature_downloader.batch import run_batch
from nature_downloader.downloader import save_pdf
from nature_downloader.downloader import download_pdf
from nature_downloader.access import Evidence
from nature_downloader.resolver import identify_article
from nature_downloader.browser import RateLimited
from nature_downloader.browser import visit
from playwright.sync_api import Error
from nature_downloader.network import PDFNetworkError
from nature_downloader.pdf_viewer import read_native_pdf_retrying
from nature_downloader.article_routes import ArticleRoutes
from nature_downloader.auth import wait_for_access
from nature_downloader.wiley import read_wiley_pdf
from nature_downloader.science import ScienceAdapter
from playwright.sync_api import sync_playwright
from tests.test_workflow import make_pdf


class ExtendedBatchTest(unittest.TestCase):
    def test_wiley_delivery_is_counted_as_one_attempt_with_multiple_underlying_requests(self):
        page=Mock();article=identify_article('https://onlinelibrary.wiley.com/doi/abs/10.1002/que2.58')
        evidence=Evidence('yes',False,False,False,None,Mock())
        metrics={}
        with TemporaryDirectory() as temporary,patch('nature_downloader.downloader.READER_DOWNLOADERS',{'Wiley Online Library':Mock(return_value=make_pdf())}):
            download_pdf(page,article,evidence,Path(temporary),metrics=metrics)
        self.assertEqual(len(metrics['pdf_attempts']),1)
        self.assertEqual(metrics['pdf_attempts'][0]['status'],'ok')
        self.assertEqual(metrics['pdf_attempts'][0]['transport'],'chromium_reader_fetch')
    def test_science_accepts_visible_article_specific_icon_link_before_label_hydrates(self):
        url='https://www.science.org/doi/10.1126/science.aan0070'
        with sync_playwright() as pw,pw.chromium.launch() as browser:
            page=browser.new_page();page.route('**/*',lambda route:route.fulfill(content_type='text/html',body='<main><a href="/doi/pdf/10.1126/science.aan0070"><svg width="30" height="30"></svg></a></main>'))
            page.goto(url);self.assertIsNotNone(ScienceAdapter().inspect(page,identify_article(url)).pdf_button)
    def test_science_waits_for_delayed_official_pdf_control(self):
        url='https://www.science.org/doi/10.1126/science.aan0070'
        with sync_playwright() as pw,pw.chromium.launch() as browser:
            page=browser.new_page()
            page.route('**/*',lambda route:route.fulfill(content_type='text/html',body='''<main></main><script>
                setTimeout(()=>document.querySelector('main').innerHTML='<a href="/doi/pdf/10.1126/science.aan0070">PDF</a>',250)
                </script>'''))
            page.goto(url)
            self.assertIsNotNone(ScienceAdapter().inspect(page,identify_article(url)).pdf_button)
    urls = [
        'https://link.springer.com/article/10.1140/epjd/e2011-20262-5',
        'https://www.nature.com/articles/ncomms5251',
        'https://ieeexplore.ieee.org/document/9829311/',
        'https://iopscience.iop.org/article/10.1088/1361-648X/adaa43',
        'https://academic.oup.com/nsr/article/10/4/nwac228/6769862',
        'https://quantum-journal.org/papers/q-2019-02-18-123/',
        'https://www.science.org/doi/10.1126/science.aan0070',
        'https://onlinelibrary.wiley.com/doi/abs/10.1002/que2.58',
        'https://pubs.aip.org/aip/apq/article/2/1/016119/3336094/Bell-test',
        'https://www.pnas.org/doi/10.1073/pnas.1714936115',
        'https://reference-global.com/article/10.2478/qic-2026-0008',
        'https://www.opticsjournal.net/Articles/OJ79741b11c1516193/Abstract',
        'https://dl.acm.org/doi/10.1145/3695053.3731069',
    ]

    def test_navigation_preserves_transient_failure_classification_without_url_leak(self):
        page=Mock();page.goto.side_effect=Error('net::ERR_CONNECTION_RESET https://example.test/?token=private')
        with self.assertRaises(PDFNetworkError) as caught:visit(page,self.urls[1])
        self.assertTrue(caught.exception.retryable);self.assertNotIn('private',str(caught.exception))

    def test_aip_old_and_new_article_routes_preserve_same_article_identity(self):
        old='https://pubs.aip.org/aip/apq/article/2/1/016119/3336094/Bell-test'
        new='https://pubs.aip.org/apq/article/2/1/016119/3336094/Bell-test'
        self.assertEqual(identify_article(old).id,identify_article(new).id)
        self.assertEqual(identify_article(new).publisher,'AIP Publishing')

    def test_wiley_batch_does_not_reopen_pdf_settings_for_each_article(self):
        page=Mock();page.context._native_pdf_batch=True
        article=identify_article('https://onlinelibrary.wiley.com/doi/abs/10.1002/que2.58')
        source=Mock(url='https://onlinelibrary.wiley.com/doi/pdfdirect/10.1002/que2.58')
        with patch('nature_downloader.wiley.set_pdf_download_preference') as settings,\
             patch('nature_downloader.wiley.wait_for_pdf_response',return_value=source),\
             patch('nature_downloader.wiley._read_pdf_in_page',return_value=make_pdf()):
            for _ in range(2):self.assertTrue(read_wiley_pdf(page,Mock(),article,None).startswith(b'%PDF-'))
        settings.assert_not_called()

    def test_speed_accounting_excludes_first_auth_once_but_tracks_later_auth(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary);source=root/'urls.txt';source.write_text(self.urls[2]+'\n'+self.urls[2],encoding='utf-8')
            page=Mock();page.is_closed.return_value=False
            context=Mock();context.new_page.return_value=page;context.pages=[page]
            clock=[0.0];calls=[]
            def complete(context,url,output,manual,timeout,ready,**kwargs):
                auth=5 if not calls else 2;calls.append(url)
                kwargs['metrics']['auth_seconds']=auth;clock[0]+=auth;ready();clock[0]+=1
                return save_pdf(make_pdf(),output,identify_article(url).id,metrics=kwargs['metrics'])
            with patch('nature_downloader.batch.monotonic',side_effect=lambda:clock[0]),\
                 patch('nature_downloader.batch.browser_session',return_value=nullcontext(context)),\
                 patch('nature_downloader.batch.native_pdf_batch',return_value=nullcontext()),\
                 patch('nature_downloader.batch.process_article',side_effect=complete),redirect_stdout(StringIO()):
                self.assertEqual(run_batch(source,root/'pdf',10),0)
            report=json.loads((root/'pdf/batch-results.json').read_text(encoding='utf-8'))
            self.assertEqual(report['post_auth_seconds'],4)
            self.assertEqual(report['auth_before_first_ready_seconds'],5)
            self.assertEqual(report['auth_after_first_ready_seconds'],2)
            self.assertEqual(report['automation_seconds'],2)

    def test_agent_cancellation_between_articles_keeps_completed_pdf(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary);source=root/'urls.txt';source.write_text(self.urls[2]+'\n'+self.urls[2],encoding='utf-8')
            page=Mock();page.is_closed.return_value=False
            context=Mock();context.new_page.return_value=page;context.pages=[page]
            def complete(context,url,output,manual,timeout,ready,**kwargs):
                ready();path=save_pdf(make_pdf(),output,identify_article(url).id,metrics=kwargs['metrics'])
                (output/'cancel.request').touch();return path
            with patch('nature_downloader.batch.browser_session',return_value=nullcontext(context)),\
                 patch('nature_downloader.batch.native_pdf_batch',return_value=nullcontext()),\
                 patch('nature_downloader.batch.process_article',side_effect=complete) as process,redirect_stdout(StringIO()):
                self.assertEqual(run_batch(source,root/'pdf',10),130)
            process.assert_called_once()
            report=json.loads((root/'pdf/batch-results.json').read_text(encoding='utf-8'))
            self.assertEqual(report['downloaded'],1);self.assertTrue(Path(report['results'][0]['path']).is_file())

    def test_return_from_identity_provider_to_home_refreshes_article_once(self):
        url=self.urls[1];article=identify_article(url)
        page=Mock();page.url=url;page.is_closed.return_value=False
        page.context.pages=[page]
        frame=Mock();frame.page=page;page.main_frame=frame
        accessible=False;refreshes=[]
        def login(tab):
            listener=next(c.args[1] for c in page.context.on.call_args_list if c.args[0]=='response')
            for target in ['https://idp.example.test/login','https://www.nature.com/']:
                page.url=target
                response=Mock(url=target,status=200,frame=frame,headers={})
                response.request.is_navigation_request.return_value=True
                listener(response)
        def refresh(tab):
            nonlocal accessible
            refreshes.append(tab);tab.url=url;accessible=True
        result=wait_for_access(page,article,lambda tab:accessible,refresh,lambda:False,1,'fixture',open_login=login)
        self.assertIs(result,page);self.assertEqual(refreshes,[page])

    def test_springer_download_uses_chromium_instead_of_separate_http_client(self):
        with TemporaryDirectory() as temporary:
            page=Mock();page.url=self.urls[0]
            article=identify_article(page.url)
            evidence=Evidence('yes',False,False,False,'https://link.springer.com/content/pdf/10.1140/epjd/e2011-20262-5.pdf',Mock())
            with patch('nature_downloader.pdf_viewer.read_native_pdf_download',return_value=make_pdf()) as native:
                path=download_pdf(page,article,evidence,Path(temporary),metrics={})
            self.assertTrue(path.is_file());native.assert_called_once();page.context.request.get.assert_not_called()

    def test_nature_cloak_download_uses_native_browser_transport(self):
        with TemporaryDirectory() as temporary:
            page=Mock();page.url=self.urls[1];page.context._paper_cloak_browser=True
            article=identify_article(page.url)
            evidence=Evidence('yes',False,False,False,'https://www.nature.com/articles/ncomms5251.pdf',Mock())
            with patch('nature_downloader.pdf_viewer.read_native_pdf_download',return_value=make_pdf()) as native:
                path=download_pdf(page,article,evidence,Path(temporary),metrics={})
            self.assertTrue(path.is_file());native.assert_called_once();page.context.request.get.assert_not_called()

    def test_native_delivery_retry_recovers_transient_error_but_stops_on_rate_limit(self):
        page=Mock();metrics={}
        with patch('nature_downloader.pdf_viewer.read_native_pdf_download',side_effect=[
                PDFNetworkError('network_connection_error',True,'err_connection_reset'),b'%PDF-fixture']) as native:
            self.assertEqual(read_native_pdf_retrying(page,Mock(),'IEEE Xplore',metrics=metrics),b'%PDF-fixture')
        self.assertEqual(native.call_count,2);page.wait_for_timeout.assert_called_once_with(1000)
        self.assertEqual([r['timeout_ms'] for r in metrics['pdf_attempts']],[15000,30000])
        with patch('nature_downloader.pdf_viewer.read_native_pdf_download',side_effect=RateLimited('limited')) as native:
            with self.assertRaises(RateLimited):read_native_pdf_retrying(page,Mock(),'Oxford Academic',metrics={})
        native.assert_called_once()

    def test_public_route_cache_checks_identity_and_removes_private_parameters(self):
        with TemporaryDirectory() as temporary:
            routes=ArticleRoutes(Path(temporary)/'routes.json')
            source='https://doi.org/10.1140/epjd/e2011-20262-5'
            target=self.urls[0]
            routes.remember(source,target+'?token=private',doi='10.1140/epjd/e2011-20262-5')
            self.assertEqual(routes.destination(source),target)
            self.assertNotIn('private',routes.path.read_text())
            routes.remember(source+'?session=private#private',target,doi='10.1140/epjd/e2011-20262-5')
            self.assertNotIn('private',routes.path.read_text())
            self.assertEqual(routes.destination(source+'?session=another'),target)
            routes.remember(source,target.replace('20262','99999'),doi='10.1140/epjd/e2011-99999-5')
            self.assertEqual(routes.destination(source),target)
            routes.remember(source,'https://example.test/article/10.1140/epjd/e2011-20262-5',doi='10.1140/epjd/e2011-20262-5')
            self.assertEqual(routes.destination(source),target)

    def test_extended_platforms_use_one_session_and_work_page_with_real_pdf_validation(self):
        for url in self.urls:
            with self.subTest(url=url), TemporaryDirectory() as temporary:
                root=Path(temporary); source=root/'urls.txt'
                source.write_text(url+'\n'+url,encoding='utf-8')
                page=Mock();page.is_closed.return_value=False
                context=Mock();context.new_page.return_value=page;context.pages=[page]
                work_pages=[]
                def download(context,url,output,manual,timeout,ready,**kwargs):
                    output.mkdir(parents=True,exist_ok=True)
                    (output/'resume-auth.request').touch()
                    self.assertTrue(manual());self.assertFalse(manual())
                    (output/'cancel.request').touch()
                    with self.assertRaises(KeyboardInterrupt):manual()
                    work_pages.append(kwargs['page']);ready()
                    return save_pdf(make_pdf(),output,identify_article(url).id,metrics=kwargs['metrics'])
                with patch('nature_downloader.batch.browser_session',return_value=nullcontext(context)) as session,\
                     patch('nature_downloader.batch.native_pdf_batch',return_value=nullcontext()),\
                     patch('nature_downloader.batch.process_article',side_effect=download),redirect_stdout(StringIO()) as stdout:
                    self.assertEqual(run_batch(source,root/'pdf',None),0,stdout.getvalue())
                self.assertEqual(work_pages,[page,page]);session.assert_called_once_with(publisher=identify_article(url).publisher)
                report=json.loads((root/'pdf'/'batch-results.json').read_text(encoding='utf-8'))
                self.assertEqual(report['new_downloads'],2)
                self.assertTrue(all(r['metrics']['pdf_pages']>0 for r in report['results']))


if __name__=='__main__':unittest.main()
