"""API-only classification, synthetic settings; retired data is never authority."""
import copy
import unittest
from unittest.mock import patch

from recordprep.ui import main_window as ui
from recordprep.config import save_classifier_settings
from recordprep import classifier_reasoning as reasoning
from recordprep.classification_profiles import classifier_model_settings, model_identity


class ClassificationApiSettingsTests(unittest.TestCase):
    def test_effort_round_trip_request_and_checkpoint_identity(self):
        config = {'classifier_model_id': 'vision', 'classifier_disable_reasoning': True}
        identities = []
        for effort in reasoning.EFFORTS:
            reasoning.save_effort(config, effort)
            settings = classifier_model_settings(config)
            identity = model_identity(settings)
            self.assertNotIn(identity, identities)
            identities.append(identity)
            if effort in ('none', 'provider-default'):
                legacy = classifier_model_settings({'classifier_model_id': 'vision',
                                                    'classifier_thinking_enabled': effort != 'none'})
                self.assertEqual(model_identity(legacy), identity)
                self.assertNotIn('reasoning_effort', identity)
            expected = {} if effort == 'provider-default' else {'reasoning_effort': effort}
            with patch.object(ui, '_read_config', return_value=config):
                for loader in (ui.load_classifier_settings, ui.load_advanced_classify_settings,
                               ui.load_classify_dates_settings, ui.load_classify_names_settings):
                    loaded = loader()
                    self.assertEqual(model_identity(loaded), identity)
                    self.assertEqual(reasoning.request_controls(ui._classifier_connection(loaded)), expected)

    def test_legacy_precedence_and_kimi(self):
        config = {'classifier_thinking_enabled': True, 'classifier_disable_reasoning': 'true',
                  'classifier_model_id': 'moonshot/kimi'}
        before = config.copy()
        reasoning.save_effort(config, 'none')
        self.assertEqual(config, before)
        self.assertEqual(reasoning.request_controls(classifier_model_settings(config)),
                         {'thinking': {'type': 'disabled'}})
        reasoning.save_effort(config, 'low')
        self.assertEqual(reasoning.request_controls(classifier_model_settings(config)),
                         {'reasoning_effort': 'low'})

    def test_loaders_and_saves_ignore_and_preserve_unknown_legacy_values(self):
        for legacy in (None, False, True, "true"):
            with self.subTest(legacy=legacy):
                config = {"unknown": ["preserve"], "classifier_api_url": "https://synthetic.invalid",
                          "classifier_model_id": "synthetic", "classifier_api_key": "synthetic-key"}
                if legacy is not None:
                    config.update(classifier_local_vision_enabled=legacy,
                                  classifier_local_vision_start_command="NEVER EXECUTE {legacy}")
                before = copy.deepcopy(config)
                with patch.object(ui, "_read_config", side_effect=lambda: copy.deepcopy(config)), \
                     patch.object(ui, "_write_config") as write:
                    for loader in (ui.load_classifier_settings, ui.load_advanced_classify_settings,
                                   ui.load_classify_dates_settings, ui.load_classify_names_settings):
                        settings = loader()
                        self.assertNotIn("local_vision_enabled", settings)
                        self.assertNotIn("local_vision_start_command", settings)
                        self.assertEqual(settings["api_key"], "synthetic-key")
                    write.assert_not_called()
                    save_classifier_settings("https://new.invalid", "new", "new-key", "inert", "inert", True, "3")
                    saved = write.call_args.args[0]
                    self.assertEqual(saved["classifier_workers"], 3)
                    self.assertEqual(saved["unknown"], before["unknown"])
                    self.assertNotIn("classifier_rt_prompt", saved)
                    for key in ("classifier_local_vision_enabled", "classifier_local_vision_start_command"):
                        if key in before:
                            self.assertEqual(saved[key], before[key])
                            self.assertIs(type(saved[key]), type(before[key]))
                        else:
                            self.assertNotIn(key, saved)

    def test_api_url_model_and_key_required_regardless_of_legacy_flags(self):
        for legacy in (None, False, True, "true"):
            settings = dict(api_url="https://synthetic.invalid", model_id="synthetic", api_key="synthetic-key")
            if legacy is not None:
                settings.update(local_vision_enabled=legacy, local_vision_start_command="NEVER EXECUTE",
                                classifier_local_vision_enabled=legacy)
            ui.RecordPrepWindow._validate_vision_settings(None, settings)
            for key in ("api_url", "model_id", "api_key"):
                for missing in (None, "", "   "):
                    with self.subTest(legacy=legacy, key=key, missing=missing):
                        with self.assertRaises(ValueError) as caught:
                            ui.RecordPrepWindow._validate_vision_settings(None, dict(settings, **{key: missing}))
                        message = str(caught.exception)
                        self.assertIn("vision API", message)
                        self.assertIn("Model settings", message)
                        self.assertNotIn("local", message.lower())
                        self.assertNotIn("server", message.lower())
