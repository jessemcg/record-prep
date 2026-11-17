"""Synthetic regressions for layout whitespace in record-page links."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from recordprep import summary_editions as editions


class SummaryLinkMappingTests(unittest.TestCase):
    def test_wrapped_motion_heading_keeps_exact_page_label_and_destination(self):
        heading = " ".join(["Synthetic"] * 11) + "/Continuation heading"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "summaries" / "motions_sum_Synthetic.txt"
            source.parent.mkdir()
            source.write_text(heading, encoding="utf-8")
            original = source.read_bytes()
            with mock.patch.object(editions, "_motion_heading_targets", return_value={1: 123}):
                edition = editions.build_summary_edition("motions", source, root)
            page = edition.pages[0]
            self.assertIn("/ Continuation", page.text)
            self.assertEqual(len(page.links), 1)
            link = page.links[0]
            self.assertEqual(link.target_page, 123)
            self.assertEqual(link.label, page.text[link.start:link.end])
            self.assertEqual("".join(link.label.split()), "".join(heading.split()))
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(editions.validate_edition_payload(
                edition.page_map, kind="motions", root_dir=root,
                source_text=heading, pdf_bytes=edition.pdf_bytes,
            ), [])

    def map_span(self, label, page_text, *, href="page:123", selected_length=None):
        length = len(page_text) if selected_length is None else selected_length
        return editions._map_links(
            [{"page": 1, "id": "lnk-1", "href": href, "rect": (0, 0, length, 1)}],
            {"lnk-1": {"label": label, "target": 123}},
            {1: [(char, (i, 0, i + 1, 1), i) for i, char in enumerate(page_text)]},
            {1: page_text},
        )

    def test_whitespace_variants_preserve_exact_page_substring(self):
        for label, text in [("Alpha/Beta", "Alpha/ Beta"),
                            ("Alpha-Beta", "Alpha- Beta"),
                            ("Alpha  Beta", "Alpha Beta"),
                            ("Alpha Beta", "Alpha\nBeta")]:
            with self.subTest(label=label, text=text):
                link = self.map_span(label, text)[1][0]
                self.assertEqual(link.label, text)
                self.assertEqual((link.start, link.end, link.target_page), (0, len(text), 123))

    def test_content_changes_still_fail(self):
        for text in ("Alpha/ Gamma", "Alpha Beta", "alpha/ Beta", "Alpha/ Bet", "Alpha/ Beta extra"):
            with self.subTest(text=text), self.assertRaises(editions.SummaryEditionError):
                self.map_span("Alpha/Beta", text)

    def test_wrong_target_still_fails(self):
        with self.assertRaisesRegex(editions.SummaryEditionError, "href target mismatch"):
            self.map_span("Alpha/Beta", "Alpha/ Beta", href="page:124")

    def test_matching_text_elsewhere_cannot_rescue_wrong_geometry(self):
        with self.assertRaises(editions.SummaryEditionError):
            self.map_span("Alpha/Beta", "Wrong text     Alpha/Beta", selected_length=10)


if __name__ == "__main__":
    unittest.main()
