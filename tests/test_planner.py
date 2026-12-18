import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nature_downloader.planner import plan
from nature_downloader.permissions import Permissions
from nature_downloader.jobs import prepare, history
from nature_downloader.resolver import TaskError


class Planning(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.center = Permissions(self.root/"store")

    def rows(self, text, suffix=".txt", **kwargs):
        source = self.root/("refs"+suffix)
        source.write_text(text, "utf8")
        return plan(source, **kwargs)["results"]

    def test_mixed_references_no_network_and_one_bad_row_does_not_block(self):
        raw = """1. [Abc26] (2026) Study — [https://doi.org/10.1103/PhysRevA.77.052319](https://doi.org/10.1103/PhysRevA.77.052319)
2. doi:10.1103/physreva.77.052319
3. Article without a link
4. arXiv:2503.14712v3
5. https://doi.org/10.1073/pnas.1714936115?session=private
6. https://example.org/hello?next=https://doi.org/10.1109/42.42
7. https://www.semanticscholar.org/paper/ab12345678123456781234567812345678123456
8. 10.1103/PhysRevA.77.052319 and 10.1038/nature01939"""
        with patch("urllib.request.urlopen", side_effect=AssertionError):
            r = self.rows(raw)
        self.assertEqual(len(r), 8)
        self.assertEqual(r[0]["title"], "Study")
        self.assertEqual(r[0]["route"], "shared")
        self.assertEqual(r[1]["duplicate_of"],1)
        self.assertEqual(r[2]["code"], "missing")
        self.assertEqual(r[3]["route"], "public")
        self.assertEqual(r[4]["route"], "individual")
        self.assertNotIn("private", json.dumps(r))
        self.assertEqual([x["code"] for x in r[5:]], ["unsupported","index","ambiguous"])

    def test_conflicting_identifier_holds_both_and_keeps_other_work(self):
        from nature_downloader.jobs import explanation, groups_for, status_label
        source = self.root/"conflicts.csv"
        source.write_text("序号,题名,刊物或来源,DOI\n"
                          "95,First paper,Test Journal,10.1103/PhysRevA.77.052319\n"
                          "96,Other entry,Nature,10.1038/nature01939\n"
                          "497,Another paper,Test Journal,10.1103/physreva.77.052319\n", "utf8")
        root = self.root/"job"
        data = prepare(source, root, self.center)
        self.assertEqual((data["executable"], data["platforms"], data["parts"]), (1, 1, 1))
        self.assertEqual(list(groups_for(data)), ["Nature"])
        a, _, b = data["results"]
        self.assertEqual(a["journal"], "Test Journal")
        for row, peer in ((a, 3), (b, 1)):
            self.assertEqual((row["status"], row["code"]), ("held", "identifier_conflict"))
            self.assertNotIn("duplicate_of", row)
            self.assertNotIn("part", row)
            self.assertEqual(row["conflict_with"], peer)
            self.assertIn("题名", explanation(row))
            self.assertIn("冲突", status_label(row, row["status"]))
        self.assertIn("冲突", (root/"任务清单.csv").read_text("utf-8-sig"))
        self.assertEqual(prepare(root/"task-plan.json", root, self.center, resume=True), data)

    def test_conflict_does_not_depend_on_order_or_untitled_rows(self):
        doi = "10.1038/nature01939"
        for titles in (["", "Study I", "Study II"], ["Study II", "Study I", "Study II", ""]):
            rows = self.rows("title,doi\n" + "".join(f"{s},{doi}\n" for s in titles), ".csv")
            self.assertTrue(all(r.get("code") == "identifier_conflict" for r in rows))
        rows = self.rows("1. First study " + doi + "\n2. Another study " + doi)
        self.assertEqual([r["status"] for r in rows], ["held", "held"])

    def test_cosmetic_title_variations_and_arxiv_versions(self):
        rows = self.rows("title,arxiv id\n"
                         "A Two-Party Protocol,quant-ph/0109028v1\n"
                         "A  TWO–PARTY protocol.,quant-ph/0109028v1\n"
                         "A different title,quant-ph/0109028v3\n", ".csv")
        self.assertEqual([r["status"] for r in rows], ["pending", "duplicate", "pending"])
        self.assertEqual(rows[1]["duplicate_of"], 1)
        rows = self.rows("title,doi\nSame,10.1038/nature01939\nSame,10.1103/PhysRevA.77.052319", ".csv")
        self.assertTrue(all(r["status"] == "pending" for r in rows))

    def test_formats_and_whole_platform(self):
        rows = self.rows("编号,标题,期刊,DOI\n"+"\n".join(
            f"C{i},Title,Journal,10.1088/0305-4470/39/16/{i:03d}" for i in range(1,23)), ".csv")
        self.assertEqual(rows[0]["ref"], "C1")
        self.assertEqual(rows[0]["journal"], "Journal")
        self.assertEqual([r["part"] for r in rows], [1]*22)
        self.assertEqual(self.rows('TY  - JOUR\nTI  - Study\nDO  - 10.1038/nature01939\nER  -', ".ris")[0]["title"],"Study")
        self.assertEqual(self.rows('@article{n, title={Study},doi={10.1038/nature01939}}',".bib")[0]["publisher"],"Nature")
        self.assertEqual(self.rows('[{"DOI":"10.1038/nature01939"}]',".json")[0]["publisher"],"Nature")
        self.assertEqual(self.rows('title\turl\nStudy\thttps://doi.org/10.1038/nature01939',".tsv")[0]["title"],"Study")
        from openpyxl import Workbook
        book = Workbook()
        book.active.append(["题名", "DOI"])
        book.active.append(["Study","10.1038/nature01939"])
        book.save(self.root/"refs.xlsx")
        book.close()
        self.assertEqual(plan(self.root/"refs.xlsx")["results"][0]["publisher"], "Nature")

    def test_markdown_citations_and_explicit_doi_correction(self):
        r = self.rows(r"""5. (2000) One — A. Author · Physics Letters A · [https://doi.org/10.1016/s0375-9601(00)00350-9](https://doi.org/10.1016/s0375-9601(00\)00350-9)
25. (2023) Two — B. Author · Physical Review A · [old](https://doi.org/10.1016/j.physreva.107.042401) -> [new](https://doi.org/10.1103/physreva.107.042401)
26. 10.1016/j.physreva.107.042401→10.1103/physreva.107.042401
27. Title — 10.1038/nature01939 → 10.9999/unhandled
28. https://doi.org/10.1038/nature01939 and 10.1103/physreva.107.042401
29. 10.1038/nature01939 -> 10.1103/physreva.107.042401 -> 10.1038/nature01371""")
        self.assertEqual(r[0]["url"], "https://doi.org/10.1016/s0375-9601(00)00350-9")
        self.assertEqual((r[1]["ref"],r[1]["title"],r[1]["journal"]), ("25","Two","Physical Review A"))
        self.assertEqual(r[1]["publisher"],"APS")
        self.assertEqual(r[2]["duplicate_of"],2)
        self.assertEqual(r[3]["status"],"held")
        self.assertEqual([a["code"] for a in r[4:]],["ambiguous","ambiguous"])
        rows = self.rows("编号,DOI\n1,10.1038/nature01939 => 10.1103/physreva.107.042401", ".csv")
        self.assertEqual(rows[0]["publisher"],"APS")
        for invalid in ("10.1038/nature01939 -> 待补", "10.1038/nature01939→10.1103/physreva.107.042401→10.1038/nature01371"):
            self.assertEqual(self.rows(invalid)[0]["code"],"ambiguous")

    def test_export_and_pasted_json(self):
        import csv
        source = self.root/"paste.txt"
        source.write_text(' [ "10.1038/nature01939", "=1+2", "arXiv:2503.14712v3" ]', "utf8")
        root = self.root/"result"
        prepare(source,root,self.center)
        with (root/"任务清单.csv").open(encoding="utf-8-sig",newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["平台"],"Nature")
        self.assertEqual(rows[1]["题名"],"'=1+2")
        self.assertEqual(rows[1]["状态"],"已搁置")
        self.assertEqual(rows[2]["版本"],"预印本")
        with self.assertRaises(TaskError):
            self.rows("bad data",".xlsx")

    def test_resume_guard_and_history(self):
        source = self.root/"refs.txt"
        source.write_text("arXiv:2503.14712v3\n10.1038/nature01939", "utf8")
        root = self.root/"job"
        plan1 = prepare(source,root,self.center)
        self.assertEqual(list(history(self.center.home)),[root])
        self.assertEqual(prepare(root/"task-plan.json",root,self.center,resume=True),plan1)
        source.write_text("10.1038/nature01939","utf8")
        with self.assertRaises(TaskError):
            prepare(source,root,self.center,resume=True)
        plan1["results"][0]["publisher"] = "../../outside"
        (root/"task-plan.json").write_text(json.dumps(plan1), "utf8")
        with self.assertRaises(TaskError):
            prepare(root/"task-plan.json",root,self.center,resume=True)

    def test_index_lookup_uses_exact_public_id_only(self):
        key = "a"*40
        url = "https://www.semanticscholar.org/paper/"+key
        from io import BytesIO
        result = [{"paperId":key,"title":"Example","externalIds":{"DOI":"10.1038/nature01939"}}]
        with patch("urllib.request.urlopen", return_value=BytesIO(json.dumps(result).encode())) as get:
            rows = self.rows(url+"?token=private",lookup=True)
            self.assertEqual(json.loads(get.call_args.args[0].data), {"ids":[key]})
            self.assertEqual(rows[0]["publisher"], "Nature")
            self.assertNotIn("private", str(rows))
