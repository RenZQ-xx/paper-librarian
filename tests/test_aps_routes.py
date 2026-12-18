import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from nature_downloader.aps_routes import APSRoutes


class APSRoutesTest(unittest.TestCase):
    source = "https://doi.org/10.1103/PhysRevLett.67.661"
    destination = "https://journals.aps.org/prl/abstract/10.1103/PhysRevLett.67.661"

    def test_validated_public_route_is_reused_without_query_or_fragment(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "routes.json"
            routes = APSRoutes(path)
            self.assertEqual(routes.destination(self.source), self.source)
            routes.remember(self.source, self.destination + "?session=private#abstract")
            self.assertNotIn("private", path.read_text())
            self.assertEqual(APSRoutes(path).destination(self.source), self.destination)
            self.assertEqual(routes.destination("https://link.aps.org/doi/10.1103/PhysRevLett.67.661"), self.destination)

    def test_cache_cannot_redirect_to_another_paper_or_host(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "routes.json"
            for target in (
                self.destination.replace("67.661", "70.1895"),
                self.destination.replace("journals.aps.org", "example.test"),
                "https://journals.aps.org/auth/openathens", 123,
            ):
                path.write_text(json.dumps({"aps-physrevlett.67.661": target}))
                routes = APSRoutes(path)
                self.assertEqual(routes.destination(self.source), self.source)

    def test_corrupted_cache_does_not_block_downloads(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "routes.json"
            path.write_text("broken JSON")
            self.assertEqual(APSRoutes(path).destination(self.source), self.source)
