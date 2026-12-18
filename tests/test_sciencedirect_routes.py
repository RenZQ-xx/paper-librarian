import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from nature_downloader.sciencedirect_routes import ScienceDirectRoutes

class ScienceDirectRoutesTest(unittest.TestCase):
    doi='10.1016/j.compind.2022.103733'
    source='https://doi.org/'+doi
    article='https://www.sciencedirect.com/science/article/pii/S0166361522001300'

    def test_public_article_is_saved_without_authentication_parameters(self):
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/'routes.json';routes=ScienceDirectRoutes(path)
            routes.remember(self.source,self.article+'?token=secret#fragment',doi=self.doi)
            self.assertEqual(ScienceDirectRoutes(path).destination(self.source),self.article)
            self.assertNotIn('secret',path.read_text())

    def test_wrong_doi_host_and_pii_are_rejected(self):
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/'routes.json';routes=ScienceDirectRoutes(path)
            routes.remember(self.source,self.article,doi='10.1016/wrong')
            routes.remember(self.source,self.article.replace('www.sciencedirect.com','example.test'),doi=self.doi)
            self.assertEqual(routes.destination(self.source),self.source)
            other=self.article.replace('S0166361522001300','S2095927317305546')
            routes.remember(self.article,other,doi=self.doi)
            self.assertEqual(routes.destination(self.article),self.article)
            path.write_text(json.dumps({'doi:'+self.doi:{'url':self.article,'doi':'wrong'}}))
            self.assertEqual(ScienceDirectRoutes(path).destination(self.source),self.source)

    def test_broken_cache_falls_back_to_original_input(self):
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/'routes.json';path.write_text('broken')
            self.assertEqual(ScienceDirectRoutes(path).destination(self.source),self.source)
