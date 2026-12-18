import json
import subprocess
import sys
import unittest
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from nature_downloader.batch import run_batch
from nature_downloader.resolver import browser_publisher
from nature_downloader.sciencedirect_batch import load_articles, run_sciencedirect_bulk
from tests import test_extended_batch


NON_APS_URLS = test_extended_batch.ExtendedBatchTest.urls + [
    'https://opg.optica.org/ol/abstract.cfm?uri=ol-46-7-1632',
    'https://www.sciencedirect.com/science/article/pii/S0166361522001300',
]
APS_URL = 'https://journals.aps.org/prl/abstract/10.1103/PhysRevLett.67.661'


class BatchLimitsTest(unittest.TestCase):
    def test_all_non_aps_publishers_reject_eleven_before_resolution_or_browser(self):
        for url in NON_APS_URLS:
            with self.subTest(publisher=browser_publisher(url)), TemporaryDirectory() as tmp:
                root = Path(tmp); source = root/'urls.txt'
                source.write_text('\n'.join([url]*11), encoding='utf-8')
                with patch('nature_downloader.batch.resolve_input') as resolve, \
                     patch('nature_downloader.batch.browser_session') as browser, \
                     redirect_stdout(StringIO()) as stdout:
                    self.assertEqual(run_batch(source, root/'pdf', None), 1)
                result = json.loads(stdout.getvalue())
                self.assertEqual(result['code'], 'batch_size_exceeded')
                self.assertEqual((result['max_batch_size'], result['submitted_count']), (10, 11))
                resolve.assert_not_called(); browser.assert_not_called()
                self.assertFalse((root/'pdf').exists())

    def test_non_aps_one_and_ten_and_aps_large_batches_reach_normal_processing(self):
        cases = [(url, count) for url in NON_APS_URLS for count in (1, 10)]
        cases += [(APS_URL, count) for count in (11, 30, 59)]
        cases += [('http://link.aps.org/doi/10.1103/PhysRevLett.67.661', 11)]
        for url, count in cases:
            with self.subTest(url=url, count=count), TemporaryDirectory() as tmp:
                root = Path(tmp); source = root/'urls.txt'
                source.write_text('\n\n'.join(['  '+url+'  ']*count)+'\n\n', encoding='utf-8-sig')
                page = Mock(); page.is_closed.return_value = False
                context = Mock(); context.pages = [page]; context.new_page.return_value = page
                with patch('nature_downloader.batch.browser_session', return_value=nullcontext(context)) as browser, \
                     patch('nature_downloader.batch.native_pdf_batch', return_value=nullcontext()), \
                     patch('nature_downloader.batch.process_article', return_value=root/'paper.pdf') as process, \
                     redirect_stdout(StringIO()) as stdout:
                    self.assertEqual(run_batch(source, root/'pdf', None), 0, stdout.getvalue())
                result = json.loads(stdout.getvalue())
                self.assertEqual((result['total'], process.call_count), (count, count))
                browser.assert_called_once()

    def test_rejected_resume_keeps_previous_report_and_pdf_unchanged(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp); output=root/'pdf';output.mkdir()
            prior=output/'batch-results.json';prior.write_bytes(b'{"previous":"keep"}')
            pdf=output/'previous.pdf';pdf.write_bytes(b'previous-file')
            source=root/'urls.txt';source.write_text('\n'.join([NON_APS_URLS[0]]*11),encoding='utf-8')
            with patch('nature_downloader.batch.browser_session') as browser,redirect_stdout(StringIO()):
                self.assertEqual(run_batch(source,output,None,resume=True),1)
            browser.assert_not_called()
            self.assertEqual(prior.read_bytes(),b'{"previous":"keep"}')
            self.assertEqual(pdf.read_bytes(),b'previous-file')

    def test_legacy_doi_over_limit_does_not_make_a_network_lookup(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'urls.txt'
            source.write_text('\n'.join(['https://doi.org/10.1086/123456']*11),encoding='utf-8')
            with patch('nature_downloader.resolver._legacy_aas_destination') as lookup, \
                 patch('nature_downloader.batch.browser_session') as browser,redirect_stdout(StringIO()) as stdout:
                self.assertEqual(run_batch(source,root/'pdf',None),1)
            self.assertEqual(json.loads(stdout.getvalue())['code'],'batch_size_exceeded')
            lookup.assert_not_called();browser.assert_not_called()

    def test_zip_eleven_rejected_before_metadata_resolution_or_browser_even_on_resume(self):
        for resume in (False,True):
            with self.subTest(resume=resume),TemporaryDirectory() as tmp:
                root=Path(tmp);source=root/'urls.txt'
                source.write_text('\n'.join([NON_APS_URLS[-1]]*11),encoding='utf-8')
                output=root/'pdf';output.mkdir()
                prior=output/'batch-results.json';prior.write_bytes(b'{"previous":"keep"}')
                pdf=output/'previous.pdf';pdf.write_bytes(b'previous-file')
                with patch('nature_downloader.sciencedirect_batch.resolve_input') as resolve, \
                     patch('nature_downloader.sciencedirect_batch.browser_session') as browser, \
                     redirect_stdout(StringIO()) as stdout:
                    self.assertEqual(run_sciencedirect_bulk(source,root/'missing-metadata.json',output,None,resume=resume),1)
                result=json.loads(stdout.getvalue())
                self.assertEqual(result['code'],'batch_size_exceeded')
                self.assertEqual((result['max_batch_size'],result['submitted_count']),(10,11))
                self.assertNotIn('report_path',result)
                resolve.assert_not_called();browser.assert_not_called()
                self.assertEqual(prior.read_bytes(),b'{"previous":"keep"}')
                self.assertEqual(pdf.read_bytes(),b'previous-file')

    def test_agent_cli_returns_one_error_json_from_outside_project_for_both_modes(self):
        entry=Path(__file__).resolve().parents[1]/'download_paper.py'
        for bulk in (False,True):
            with self.subTest(bulk=bulk),TemporaryDirectory() as tmp:
                root=Path(tmp);source=root/'urls.txt';output=root/'pdf'
                source.write_text('\n'.join([NON_APS_URLS[-1]]*11),encoding='utf-8')
                command=[sys.executable,'-X','utf8',str(entry),'--input-file',str(source),'--output-dir',str(output),'--resume']
                if bulk:command.append('--sciencedirect-bulk')
                result=subprocess.run(command,cwd=root,capture_output=True,text=True,encoding='utf-8',timeout=20)
                self.assertEqual(result.returncode,1,result.stderr)
                self.assertEqual(len(result.stdout.splitlines()),1)
                error=json.loads(result.stdout)
                self.assertEqual(error['code'],'batch_size_exceeded')
                self.assertEqual((error['max_batch_size'],error['submitted_count']),(10,11))
                self.assertFalse(output.exists())

    def test_zip_ten_inputs_ignore_blank_lines_and_bom(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'urls.txt';metadata=root/'manifest.json'
            rows=[dict(doi=f'10.1016/example{i}',pii=f'S{i:016d}',title=f'Example {i}') for i in range(10)]
            source.write_text('\n\n'.join('  https://doi.org/'+r['doi']+'  ' for r in rows)+'\n\n',encoding='utf-8-sig')
            metadata.write_text(json.dumps(rows),encoding='utf-8')
            self.assertEqual(len(load_articles(source,metadata)),10)


if __name__ == '__main__':
    unittest.main()
