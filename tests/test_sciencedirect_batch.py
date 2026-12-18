import base64
import json
import unittest
from contextlib import nullcontext,redirect_stdout
from io import BytesIO,StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile
from playwright.sync_api import sync_playwright
from nature_downloader.sciencedirect_batch import plan_groups,phrase,run_sciencedirect_bulk,BulkBrowser
from urllib.parse import urlsplit
from tests import test_sciencedirect_bulk as bulk_fixtures

class ScienceDirectBatchTest(unittest.TestCase):
    def test_search_returning_home_is_reopened_once_in_the_same_context(self):
        row=bulk_fixtures.ScienceDirectBulkTest.rows[0];calls=[]
        card=f'<input type="checkbox" id="select-all-results"><li>Open access<input type="checkbox" id="{row["pii"]}"><a href="/science/article/pii/{row["pii"]}">Paper</a></li>'
        with sync_playwright() as playwright,playwright.chromium.launch() as browser:
            context=browser.new_context()
            def handle(route):
                if urlsplit(route.request.url).path=='/search':
                    calls.append(route.request.url)
                    body='<script>setTimeout(()=>location.href="/",20)</script>' if len(calls)==1 else card
                else:body='<body>ScienceDirect home</body>'
                route.fulfill(status=200,content_type='text/html',body=body)
            context.route('**/*',handle)
            client=BulkBrowser(context,None);client.open_search([row])
            self.assertEqual(len(calls),2)
            self.assertEqual(calls[0],calls[1])

    def test_groups_fit_real_search_field_and_keep_every_target_once(self):
        rows=[dict(title='A long scientific title about quantum communication and entanglement number '+str(i),journal='A' if i<10 else 'B',pii=str(i)) for i in range(20)]
        groups=plan_groups(rows)
        self.assertEqual([r['pii'] for group in groups for r in group],[r['pii'] for r in rows])
        for group in groups:
            self.assertLessEqual(len(' OR '.join(phrase(r) for r in group)),150)
            self.assertEqual(len({r['journal'] for r in group}),1)

    def test_agent_bulk_selects_downloads_verifies_and_resumes_without_browser(self):
        rows=[dict(r,journal='Sample') for r in bulk_fixtures.ScienceDirectBulkTest.rows]
        # One legacy and one modern journal identifier in the same ZIP.
        rows[0]['pii']='0375960189909122'
        archive=BytesIO()
        with ZipFile(archive,'w') as z:
            for row in rows:z.writestr(row['pii']+'.pdf',bulk_fixtures.paper(row['doi']))
        encoded=base64.b64encode(archive.getvalue()).decode()
        cards=''.join(f'<li><span>Open access</span><input type="checkbox" id="{r["pii"]}"><label for="{r["pii"]}">Select</label><a href="/science/article/pii/{r["pii"]}">{r["title"]}</a></li>' for r in rows)
        markup=f'''<input type="checkbox" id="select-all-results"><ul>{cards}</ul><button id="download" onclick="go()">Download 2 articles</button>
            <script>function go(){{const selected = [...document.querySelectorAll('input:checked')].map(n=>n.id);
            if(JSON.stringify(selected)!==JSON.stringify({json.dumps([r['pii'] for r in rows])}))throw Error('wrong selection');
            let bytes=Uint8Array.from(atob('{encoded}'),c=>c.charCodeAt(0));let a=document.createElement('a');a.href=URL.createObjectURL(new Blob([bytes],{{type:'application/zip'}}));a.download='articles.zip';a.click();}}</script>'''
        with TemporaryDirectory() as temporary,sync_playwright() as playwright,playwright.chromium.launch() as browser:
            root=Path(temporary);manifest=root/'manifest.json';urls=root/'urls.txt';output=root/'pdf'
            manifest.write_text(json.dumps(rows),encoding='utf-8');urls.write_text('\n'.join(r['input'] for r in rows),encoding='utf-8')
            context=browser.new_context(accept_downloads=True);context.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',body=markup))
            with patch('nature_downloader.sciencedirect_batch.browser_session',return_value=nullcontext(context)) as session:
                with redirect_stdout(StringIO()) as stdout:
                    self.assertEqual(run_sciencedirect_bulk(urls,manifest,output,None),0,stdout.getvalue())
                result=json.loads(stdout.getvalue());self.assertEqual(result['new_downloads'],2)
                for row in rows:self.assertTrue((output/('sciencedirect-'+row['pii']+'.pdf')).exists())
                with redirect_stdout(StringIO()) as resumed:
                    self.assertEqual(run_sciencedirect_bulk(urls,manifest,output,None,resume=True),0,resumed.getvalue())
                self.assertEqual(json.loads(resumed.getvalue())['reused_files'],2)
                session.assert_called_once_with(publisher='ScienceDirect')
