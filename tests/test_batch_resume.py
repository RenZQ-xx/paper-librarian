import hashlib
import json
import unittest
import time
from contextlib import nullcontext,redirect_stdout
from io import StringIO
from unittest.mock import Mock,patch
from datetime import datetime,timedelta,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from nature_downloader.batch_resume import reusable_items,retry_deadline
from tests.test_workflow import make_pdf

class BatchResumeTest(unittest.TestCase):
    def test_only_classified_transient_browser_failures_get_one_deferred_retry(self):
        from nature_downloader.batch import run_batch
        from nature_downloader.downloader import save_pdf
        from nature_downloader.resolver import identify_article
        from playwright.sync_api import Error
        for transient in (True,False):
            with self.subTest(transient=transient), TemporaryDirectory() as temporary:
                root=Path(temporary);manifest=root/'urls.txt'
                url='https://www.sciencedirect.com/science/article/pii/S0166361522001300'
                manifest.write_text(url,encoding='utf-8')
                page=Mock();page.is_closed.return_value=False
                context=Mock();context.new_page.return_value=page;context.pages=[page]
                calls=[]
                def complete(context,url,output,manual,timeout,on_ready,**kwargs):
                    calls.append(url)
                    if len(calls)==1:
                        raise Error(('net::ERR_CONNECTION_RESET' if transient else 'Target was closed')+' https://secret/?token=secret')
                    on_ready()
                    return save_pdf(make_pdf(),output,identify_article(url).id,metrics=kwargs['metrics'])
                with patch('nature_downloader.batch.browser_session',return_value=nullcontext(context)),\
                     patch('nature_downloader.batch.native_pdf_batch',return_value=nullcontext()),\
                     patch('nature_downloader.batch.process_article',side_effect=complete),\
                     redirect_stdout(StringIO()) as stdout:
                    self.assertEqual(run_batch(manifest,root/'pdf',None),0 if transient else 1)
                report=json.loads((root/'pdf/batch-results.json').read_text(encoding='utf-8'))
                self.assertEqual(len(calls),2 if transient else 1)
                self.assertEqual(report['deferred_retries'],1 if transient else 0)
                self.assertNotIn('secret',json.dumps(report))
                self.assertEqual(report['network_recovered_articles'],1 if transient else 0)

    def test_configured_interval_separates_article_starts(self):
        from nature_downloader.batch import run_batch
        from nature_downloader.downloader import save_pdf
        from nature_downloader.resolver import identify_article
        with TemporaryDirectory() as temporary:
            root=Path(temporary);manifest=root/'urls.txt'
            urls=['https://www.sciencedirect.com/science/article/pii/S0166361522001300',
                  'https://www.sciencedirect.com/science/article/pii/S2095927317305546']
            manifest.write_text('\n'.join(urls),encoding='utf-8')
            page=Mock();page.is_closed.return_value=False
            page.wait_for_timeout.side_effect=lambda ms:time.sleep(ms/1000)
            context=Mock();context.new_page.return_value=page
            starts=[]
            def complete(context,url,output,manual,timeout,on_ready,**kwargs):
                starts.append(time.monotonic());on_ready()
                return save_pdf(make_pdf(),output,identify_article(url).id,metrics=kwargs['metrics'])
            with patch('nature_downloader.batch.browser_session',return_value=nullcontext(context)),\
                 patch('nature_downloader.batch.native_pdf_batch',return_value=nullcontext()),\
                 patch('nature_downloader.batch.process_article',side_effect=complete),\
                 redirect_stdout(StringIO()) as stdout:
                self.assertEqual(run_batch(manifest,root/'pdf',None,min_article_interval=0.2),0,stdout.getvalue())
            self.assertGreaterEqual(starts[1]-starts[0],0.185)

    def test_resume_requires_same_input_valid_pdf_and_unchanged_hash(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary);pdf=root/'paper.pdf';data=make_pdf();pdf.write_bytes(data)
            url='https://doi.org/10.1016/example'
            prior=dict(results=[dict(url=url,status='ok',path=str(pdf),metrics=dict(pdf_sha256=hashlib.sha256(data).hexdigest()))])
            found=reusable_items(prior,[url],root)
            self.assertEqual(list(found),[1]);self.assertTrue(found[1]['reused_existing_pdf'])
            self.assertNotIn('pdf_attempts',found[1]['metrics'])
            self.assertEqual(reusable_items(prior,[url+'-other'],root),{})
            pdf.write_bytes(data+b'changed')
            self.assertEqual(reusable_items(prior,[url],root),{})

    def test_resume_does_not_trust_missing_hash_or_files_outside_output(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary);pdf=root/'paper.pdf';data=make_pdf();pdf.write_bytes(data)
            item=dict(url='url',status='ok',path=str(pdf),metrics={})
            prior=dict(results=[item])
            self.assertEqual(reusable_items(prior,['url'],root),{})
            item['metrics']['pdf_sha256']=hashlib.sha256(data).hexdigest()
            self.assertEqual(reusable_items(prior,['url'],root/'subdir'),{})

    def test_retry_deadline_honors_server_seconds_without_inventing_a_default(self):
        finished=datetime(2026,11,27,16,0,tzinfo=timezone.utc)
        prior=dict(finished_at_utc=finished.isoformat(),results=[dict(code='rate_limited',retry_after_seconds=600)])
        self.assertEqual(retry_deadline(prior),finished+timedelta(seconds=600))
        self.assertIsNone(retry_deadline(dict(results=[dict(code='rate_limited')])))
        prior['retry_not_before_utc']=(finished+timedelta(seconds=700)).isoformat()
        self.assertEqual(retry_deadline(prior),finished+timedelta(seconds=700))
