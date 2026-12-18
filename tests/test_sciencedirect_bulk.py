import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject,NameObject,DecodedStreamObject
from nature_downloader.sciencedirect_bulk import save_bulk_archive,save_bulk_delivery,select_bulk_articles
from nature_downloader.resolver import TaskError
from playwright.sync_api import sync_playwright

def paper(doi):
    writer=PdfWriter();page=writer.add_blank_page(width=300,height=300)
    font=DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),NameObject('/BaseFont'):NameObject('/Helvetica')})
    page[NameObject('/Resources')]=DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):font})})
    stream=DecodedStreamObject();stream.set_data(('BT /F1 12 Tf 20 180 Td ('+doi+') Tj ET').encode())
    page[NameObject('/Contents')]=writer._add_object(stream)
    out=BytesIO();writer.write(out);return out.getvalue()

class ScienceDirectBulkTest(unittest.TestCase):
    rows=[dict(doi='10.1016/example.one',pii='S0166361522001300',title='First paper',input='https://doi.org/10.1016/example.one'),
          dict(doi='10.1016/example.two',pii='S2095927317305546',title='Second paper',input='https://doi.org/10.1016/example.two')]
    def test_single_article_pdf_delivery_preserves_the_publisher_bytes(self):
        data=paper(self.rows[0]['doi'])
        with TemporaryDirectory() as temporary:
            root=Path(temporary)
            result=save_bulk_delivery(data,self.rows[:1],root)
            self.assertEqual(result['downloaded'],1)
            self.assertEqual(Path(result['results'][0]['path']).read_bytes(),data)
            self.assertEqual(result['results'][0]['metrics']['delivery'],'sciencedirect_official_bulk_pdf')
    def test_visible_label_selects_only_target_when_it_covers_the_input(self):
        one,two=[r['pii'] for r in self.rows]
        markup=f'''<style>input {{ position:absolute;left:10px;top:10px;width:30px;height:30px; }}
            label {{ position:absolute;left:10px;top:10px;width:40px;height:40px;background:white;z-index:2; }}</style>
            <input id="{one}" type="checkbox"><label for="{one}">Select target</label>
            <div style="position:relative;top:100px"><input id="{two}" type="checkbox" checked><label for="{two}">Other paper</label></div>'''
        with sync_playwright() as playwright,playwright.chromium.launch() as browser:
            page=browser.new_page();page.set_content(markup)
            select_bulk_articles(page,[one])
            self.assertTrue(page.locator(f'input[id="{one}"]').is_checked())
            self.assertFalse(page.locator(f'input[id="{two}"]').is_checked())
            with self.assertRaises(TaskError):select_bulk_articles(page,['S0003491617302014'])
            self.assertTrue(page.locator(f'input[id="{one}"]').is_checked())

    def test_only_requested_content_is_saved_to_canonical_names(self):
        archive=BytesIO()
        with ZipFile(archive,'w') as z:
            z.writestr('../../untrusted-name.pdf',paper(self.rows[0]['doi']))
            z.writestr('another.pdf',paper(self.rows[1]['doi']))
            z.writestr('unrequested.pdf',paper('10.1016/other'))
        with TemporaryDirectory() as temporary:
            root=Path(temporary)/'pdf'
            result=save_bulk_archive(archive.getvalue(),self.rows,root)
            self.assertEqual(result['downloaded'],2)
            self.assertEqual(result['ignored_pdf_members'],1)
            self.assertEqual({p.name for p in root.iterdir()},{'sciencedirect-'+r['pii']+'.pdf' for r in self.rows})

    def test_filename_cannot_replace_doi_or_title_verification(self):
        archive=BytesIO()
        with ZipFile(archive,'w') as z:z.writestr(self.rows[0]['pii']+'.pdf',paper('10.1016/unrelated'))
        with TemporaryDirectory() as temporary:
            root=Path(temporary)/'pdf'
            result=save_bulk_archive(archive.getvalue(),self.rows[:1],root)
            self.assertEqual(result['downloaded'],0)
            self.assertFalse(root.exists())
