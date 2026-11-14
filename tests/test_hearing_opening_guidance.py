"""Prompt/delivery contracts, not a claim of model recognition accuracy."""
import json
from dataclasses import replace
from pathlib import Path
import unittest

from recordprep.classifier_prompts import classifier_document
from recordprep.classification_profiles import component
from recordprep.recognition_contract import load_recognition
from test_structured_classification import bundle

ROOT = Path(__file__).resolve().parents[1]


class HearingOpeningGuidanceTests(unittest.TestCase):
    def test_advanced_prompt_covers_adjacent_and_continued_openings(self):
        prompt = classifier_document('first_hearing').render()
        for text in ('each page labeled RT_body independently',
                     'without a cover, index, certificate, blank page or numbering reset',
                     'continued or further hearing on another date',
                     'fresh session-identification block', 'requesting spoken appearances',
                     'no field, exact phrase or layout is compulsory',
                     'Do not infer unseen neighboring content',
                     'require comparison with another page\'s date'):
            self.assertIn(text, prompt)
        self.assertIn('Return {"first_page": "yes"} or {"first_page": "no"}.', prompt)

    def test_negative_clues_do_not_conflate_recess_with_later_hearing(self):
        prompt = classifier_document('first_hearing').render()
        for text in ('ordinary return after a recess within the same hearing',
                     'new witness', 'changed topic', 'repeated running caption/date',
                     'date mentioned in testimony', 'Continuous speech'):
            self.assertIn(text, prompt)
        self.assertNotIn('routine resumption alone', prompt)

    def test_frozen_hearing_clues_change_only_advanced_component(self):
        contract = load_recognition()
        alternate = replace(contract, first_pages=tuple(
            (key, 'Synthetic prior hearing clues.' if key == 'first_hearing' else value)
            for key, value in contract.first_pages))
        profile = bundle()
        for stage in ('basic', 'advanced', 'dates', 'names'):
            self.assertEqual(component(profile, stage, contract=contract) !=
                             component(profile, stage, contract=alternate), stage == 'advanced')
        self.assertIn('Synthetic prior hearing clues.',
                      classifier_document('first_hearing', alternate).render())
        self.assertNotIn('fresh session-identification block',
                         classifier_document('first_hearing', alternate).render())

    def test_existing_correction_pass_has_index_and_inside_body_safeguards(self):
        skill = (ROOT / '.pi/skills/recordprep-correct-classification/SKILL.md').read_text()
        for text in ('uninterrupted stretches of RT_body', 'During this existing pass',
                     'compare the listed sessions with', 'navigation aid, not automatic authority',
                     'need not equal bundle filenames', 'Verify the actual opening image',
                     'never create a\n   hearing solely from an index entry',
                     'specific unresolved finding', 'A missing index does not imply',
                     'also extract its date from the opening'):
            self.assertIn(text, skill)
        self.assertIn('Never concatenate a whole transcript or sweep all images.', skill)
        self.assertIn('No changes is a valid outcome', skill)

    def test_correction_distinguishes_spilled_appearances_from_a_second_opening(self):
        skill = (ROOT / '.pi/skills/recordprep-correct-classification/SKILL.md').read_text()
        self.assertNotIn('false continuation marker', skill)
        for text in ('second page merely continues',
                     'Continuing appearances or introductory dialogue on page two',
                     "keep the first page's RT_body_first_page marker",
                     'change the second to RT_body and remove its incorrectly assigned hearing date',
                     'Preserve both starts when the images establish two genuine',
                     'Adjacency or matching dates alone never justifies merging'):
            self.assertIn(text, skill)

    def test_fictional_evaluation_inventory_covers_positive_and_negative_controls(self):
        cases = json.loads((ROOT / 'tests/fixtures/hearing-openings-fictional.json').read_text())
        self.assertEqual(len(cases), 8)
        self.assertEqual(len({case['id'] for case in cases}), 8)
        self.assertEqual(sum(case['expected_first_page'] == 'yes' for case in cases), 3)
        self.assertTrue(all(case['visible'] and case['expected_first_page'] in ('yes', 'no')
                            for case in cases))
        # These authored expectations are inputs for a future bounded vision-model
        # evaluation. String checks or mocked answers do not establish accuracy.


if __name__ == '__main__':
    unittest.main()
