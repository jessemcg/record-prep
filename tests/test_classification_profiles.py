import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from recordprep.case_profiles import apply_case_profile
from recordprep.classification_profiles import ClassificationRun, STAGES, output_names, stage_issues, normalize_classifier
from recordprep.profile_store import ProfileStore
from recordprep.transcript_layout import apply_manual_override
from test_profile_generation import bundled, changed


class ClassificationProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ("artifacts", "text_pages", "image_pages", "classification"):
            (self.root / name).mkdir()
        (self.root / "text_pages/0001.txt").write_text("Independent Report\nJanuary 2, 2026")
        (self.root / "image_pages/0001.png").write_bytes(b"synthetic image request payload")
        apply_manual_override(self.root, mode="ct_only")
        base = bundled("general")
        naming = base.resource("naming")
        naming["report_guidance"] += "\n- **Independent Report**\n"
        self.profile = changed(base, "naming", naming)
        self.store = ProfileStore("recordprep", config_root=self.root / "config", data_root=self.root / "data")
        self.store.accept_profile(self.profile, expected_previous_digest=None)
        apply_case_profile(self.root, self.profile.ref, expected_previous=None, store=self.store)
        self.settings = {"api_url": "https://synthetic.invalid/v1/chat/completions", "model_id": "synthetic",
                         "api_key": "NEVER-PERSIST", "disable_reasoning": True, "prompt": "SETTINGS_CANARY", "rt_prompt": "SETTINGS_CANARY", "ct_prompt": "SETTINGS_CANARY",
                         "hearing_prompt": "SETTINGS_CANARY", "minute_prompt": "SETTINGS_CANARY", "form_prompt": "SETTINGS_CANARY", "report_prompt": "SETTINGS_CANARY"}
        self.patch = patch("recordprep.case_profiles.profile_store", return_value=self.store)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_component_checkpoints_preserve_published_outputs(self):
        for stage in STAGES:
            run = ClassificationRun.begin(self.root, stage, self.settings)
            (run.directory / output_names(stage)[1]).write_text('{"file_name":"0001.txt","page_type":"CT_report"}\n')
            run.publish(self.settings)
            self.assertEqual(stage_issues(self.root, stage, self.profile, self.settings), [])
        topics = self.profile.resource("reports")
        topics[0]["guidance"] += " Different summary topic guidance."
        unrelated = changed(self.profile, "reports", topics)
        self.assertEqual(stage_issues(self.root, "names", unrelated, self.settings), [])
        naming = changed(self.profile, "naming", self.profile.resource("naming") | {"report_guidance": "Different title guidance."})
        self.assertEqual(stage_issues(self.root, "basic", naming, self.settings), [])
        self.assertTrue(stage_issues(self.root, "names", naming, self.settings))
        run = ClassificationRun.begin(self.root, "basic", self.settings)
        canonical = self.root / "classification/CT_basic.jsonl"
        previous = canonical.read_bytes()
        (self.root / "image_pages/0001.png").write_bytes(b"changed source")
        with self.assertRaises(ValueError):
            run.publish(self.settings)
        self.assertEqual(canonical.read_bytes(), previous)
        for metadata in (self.root / "classification").glob("profile-*.json"):
            self.assertNotIn("NEVER-PERSIST", metadata.read_text())
            self.assertNotIn("synthetic.invalid", metadata.read_text())

    def test_saved_upstream_reuse_ignores_old_settings_and_timestamps(self):
        import os
        self._run_gui_pipeline()
        # A mixed record still needs both saved classification sides.
        rt_basic = self.root / "classification/RT_basic.jsonl"
        rt_basic.write_text("synthetic RT input")
        with self.assertRaisesRegex(ValueError, "input RT_.* is missing"):
            ClassificationRun.begin(self.root, "names", self.settings)
        rt_basic.unlink()
        for directory in ("text_pages", "image_pages"):
            for path in (self.root / directory).iterdir():
                os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1000000000))
        for stage in STAGES:
            self.assertEqual(stage_issues(self.root, stage, self.profile, self.settings), [])
        for path in (self.root / "classification").glob("profile-*.json"):
            path.unlink()
        settings = self.settings | {"model_id": "different-current-model"}
        run = ClassificationRun.begin(self.root, "names", settings)
        name = output_names("names")[1]
        (run.directory / name).write_bytes((self.root / "classification" / name).read_bytes())
        run.publish(settings)
        self.assertEqual(stage_issues(self.root, "names", self.profile, settings), [])
        # Once this run has started, actual input changes still prevent publication.
        run = ClassificationRun.begin(self.root, "names", settings)
        previous = (self.root / "classification" / name).read_bytes()
        upstream = self.root / "classification" / output_names("dates")[1]
        upstream.write_text(upstream.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "upstream changed"):
            run.publish(settings)
        self.assertEqual((self.root / "classification" / name).read_bytes(), previous)
        upstream.unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            ClassificationRun.begin(self.root, "names", settings)

    def _run_gui_pipeline(self, kind="report", date_value=""):
        from recordprep.ui import main_window as ui
        worker = SimpleNamespace(
            _resolve_case_root=lambda: self.root, _raise_if_stop_requested=lambda: None,
            _validate_vision_settings=lambda settings: None, _classifier_worker_count=lambda settings: 1,
            _safe_update_manifest=Mock(), show_toast=Mock(), _finish_step=Mock(), _stop_status_if_idle=Mock(),
            _stop_button_if_idle=Mock(), _update_toc_button=Mock(), _extract_response_text=lambda payload: payload,
            _extract_json_payload=lambda text: text,
        )
        for name in ("step_two_row", "step_advanced_row", "step_correct_advanced_row", "step_dates_row", "step_names_row",
                     "step_six_row", "step_correct_toc_row", "step_seven_row", "step_correct_boundaries_row"):
            setattr(worker, name, Mock())
        worker._append_boundary_entry = lambda *args: ui.RecordPrepWindow._append_boundary_entry(worker, *args)
        worker._classify_image = lambda *args: ui.RecordPrepWindow._classify_image(worker, *args)
        worker._classify_image_with_page_type = lambda *args: ui.RecordPrepWindow._classify_image_with_page_type(worker, *args)
        worker._classify_image_with_first_page = lambda *args: ui.RecordPrepWindow._classify_image_with_first_page(worker, *args)
        worker._run_classifier_jobs = lambda jobs, workers: [function(*args) for function, args in jobs]
        prompts = []
        def response(request, **kwargs):
            body = json.loads(request.data)
            self.assertEqual(body.get('reasoning_effort'), self.settings.get('reasoning_effort', 'none'))
            prompt = body["messages"][0]["content"]
            prompts.append(prompt)
            if "Allowed page_type values:" in prompt:
                return json.dumps({"page_type": {"report": "CT_report", "minutes": "CT_minute_order"}.get(kind, kind)})
            if 'Return {"first_page": "yes"}' in prompt:
                return json.dumps({"first_page": "yes"})
            from recordprep.classifier_prompts import DATE_TASKS
            if any(task in prompt for task in DATE_TASKS.values()):
                return json.dumps({"date": date_value})
            return json.dumps({"name": "Independent Report", "date": "January 2, 2026"})
        with patch.object(ui.GLib, "idle_add"), patch.object(ui, "_post_json_with_retries", side_effect=response), \
                patch.object(ui, "load_classifier_settings", return_value=self.settings), \
                patch.object(ui, "load_advanced_classify_settings", return_value=self.settings), \
                patch.object(ui, "load_classify_dates_settings", return_value=self.settings), \
                patch.object(ui, "load_classify_names_settings", return_value=self.settings):
            for method in ("_run_step_two", "_run_step_advanced", "_run_step_dates", "_run_step_names",
                           "_run_step_six", "_run_step_correct_toc", "_run_step_seven", "_run_step_correct_boundaries"):
                if method in {"_run_step_six", "_run_step_seven"}:
                    from classification_review_fixture import complete_review
                    complete_review(self.root)
                self.assertTrue(getattr(ui.RecordPrepWindow, method)(worker), method)
                if method == "_run_step_six" and kind == "minutes" and date_value:
                    self.assertFalse(ui.RecordPrepWindow._step_artifact_complete(worker, "correct_toc", self.root))
        self.assertEqual(len(prompts), {"report": 3, "minutes": 6, "CT_form": 3}.get(kind, 1))
        self.assertTrue(all("SETTINGS_CANARY" not in prompt for prompt in prompts))
        entries = [json.loads(line) for line in (self.root / "classification/CT_basic_advanced_dates_names.jsonl").read_text().splitlines()]
        if kind == "report":
            self.assertEqual(entries[0]["name"], "Independent Report")
        self.assertEqual(stage_issues(self.root, "names", self.profile, self.settings), [])
        from recordprep.boundary_profiles import boundary_issues, toc_issues
        self.assertEqual(boundary_issues(self.root, self.profile, self.settings), [])
        self.assertEqual(toc_issues(self.root, self.profile, self.settings), [])
        if kind == "report":
            self.assertEqual(len(json.loads((self.root / "artifacts/report_boundaries.json").read_text())), 1)
        elif kind == "minutes":
            orders = json.loads((self.root / "artifacts/minutes_boundaries.json").read_text())
            self.assertEqual(len(orders), 2 if date_value else 0)
            self.assertTrue(all(order["date"] == date_value for order in orders))
            toc = (self.root / "artifacts/toc.txt").read_text()
            self.assertEqual(toc.count(date_value if date_value else "Date unresolved"), 1 if date_value else 0)
            with patch.object(ui, 'load_classifier_settings', return_value=self.settings):
                self.assertTrue(ui.RecordPrepWindow._step_artifact_complete(worker, "correct_toc", self.root))
            if date_value:
                from recordprep import minute_summaries as minutes
                project = self.root / "project/.pi"
                import shutil
                shutil.copytree(Path(__file__).resolve().parents[1] / ".pi", project)
                # Classifier settings are explicitly the synthetic generation identity.
                (project.parent / "config.json").write_text(json.dumps({
                    'classifier_api_url': self.settings['api_url'], 'classifier_model_id': self.settings['model_id'],
                    'classifier_disable_reasoning': self.settings['disable_reasoning']}))
                generate = Mock(return_value={'artifact': 'recordprep-minute-candidate', 'hearing': 'Review',
                                               'orders': 'A separate ruling.', 'appearances': []})
                minutes.run_stage(self.root, project, generate)
                self.assertEqual(generate.call_count, 2)
                watched = [self.root / 'artifacts/minutes_boundaries.json', minutes.checkpoint_path(self.root)]
                before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in watched}
                with patch.object(ui.GLib, 'idle_add'), patch.object(ui, 'load_classifier_settings', return_value=self.settings):
                    self.assertTrue(ui.RecordPrepWindow._run_step_correct_toc(worker))
                self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in watched})
                minutes.run_stage(self.root, project, generate)
                self.assertEqual(generate.call_count, 2)

        else:
            self.assertEqual(entries[0]["page_type"], "CT_form_first_page" if kind == "CT_form" else kind)
            if kind == "CT_form":
                self.assertFalse(entries[0].get("name"))
                forms = (self.root / "artifacts/toc.txt").read_text().split("REPORTS")[0]
                self.assertNotIn("0001", forms)
                self.assertNotIn("Untitled form", forms)
            for category in ("report", "minutes", "hearing"):
                self.assertEqual(json.loads((self.root / f"artifacts/{category}_boundaries.json").read_text()), [])

    def test_profile_unmatched_form_is_not_given_a_provisional_toc_entry(self):
        self._run_gui_pipeline("CT_form")

    def test_certificate_survives_pipeline_without_becoming_report_or_order(self):
        self._run_gui_pipeline("CT_certificate")

    def test_legacy_structural_types_are_prompted_and_accepted_on_first_attempt(self):
        from recordprep.classification_profiles import PAGE_TYPES, classifier_prompt
        ui, worker = self._basic_worker()
        self.assertEqual(PAGE_TYPES, {
            "rt": ("RT_cover", "RT_index", "RT_body", "RT_certificate", "RT_other"),
            "ct": ("CT_cover", "CT_index", "CT_minute_order", "CT_report", "CT_form",
                   "CT_certificate", "CT_motion", "CT_notice", "CT_proof_of_service", "CT_other"),
        })
        for kind, values in PAGE_TYPES.items():
            settings = self.settings | {"profile_snapshot": self.profile, "profile_kind": kind}
            prompt, _ = classifier_prompt(self.profile, kind)
            for value in values:
                with self.subTest(value=value), patch.object(
                    ui, "_post_json_with_retries", return_value=json.dumps({"page_type": value})
                ) as request:
                    self.assertIn(value, prompt)
                    result = ui.RecordPrepWindow._classify_image_with_page_type(
                        worker, settings, "0001.txt", self.root / "image_pages/0001.png")
                    self.assertEqual(result["page_type"], value)
                    request.assert_called_once()
        for kind, value in (("rt", "CT_certificate"), ("ct", "RT_certificate"), ("ct", "CT_invented")):
            with self.assertRaises(ValueError):
                normalize_classifier({"page_type": value}, kind)

    def test_actual_gui_worker_classification_pipeline_uses_frozen_contracts(self):
        self.settings.update(reasoning_effort='low', disable_reasoning=False)
        self._run_gui_pipeline()

    def test_gui_worker_pipeline_accepts_existing_synced_checkpoint_parent(self):
        work = self.root / ".recordprep/profile-work"
        work.mkdir(parents=True, exist_ok=True)
        work.chmod(0o775)
        self._run_gui_pipeline()
        self.assertEqual(work.stat().st_mode & 0o777, 0o775)

    def test_old_derived_selection_is_stale_without_staling_classification_or_writing(self):
        from recordprep.boundary_profiles import boundary_issues, toc_issues
        self._run_gui_pipeline()
        watched = []
        for name in ('profile-toc.json', 'profile-boundaries.json'):
            path = self.root / 'artifacts' / name
            data = json.loads(path.read_text()); data['inputs']['contract_version'] = 1
            path.write_text(json.dumps(data)); watched.append(path)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in watched}
        self.assertTrue(toc_issues(self.root, self.profile, self.settings))
        self.assertTrue(boundary_issues(self.root, self.profile, self.settings))
        for stage in STAGES:
            self.assertEqual(stage_issues(self.root, stage, self.profile, self.settings), [])
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in watched})

    def test_profile_orders_with_unknown_dates_preserve_sources_but_omit_selection(self):
        (self.root / "text_pages/0002.txt").write_text("Another distinct minute order.")
        (self.root / "image_pages/0002.png").write_bytes(b"second synthetic image payload")
        apply_manual_override(self.root, mode="ct_only")
        sources = list((self.root / 'text_pages').iterdir()) + list((self.root / 'image_pages').iterdir())
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in sources}
        self._run_gui_pipeline("minutes")
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in sources})
        rows = [json.loads(line) for line in (self.root / 'classification/CT_basic_advanced_dates_names.jsonl').read_text().splitlines()]
        self.assertEqual([r['page_type'] for r in rows], ['CT_minute_order_first_page'] * 2)
        from recordprep import minute_summaries as minutes
        project = self.root / 'project/.pi'
        import shutil
        shutil.copytree(Path(__file__).resolve().parents[1] / '.pi', project)
        generate = Mock()
        minutes.run_stage(self.root, project, generate)
        generate.assert_not_called()

    def test_known_same_day_orders_have_one_toc_entry_but_two_boundaries_and_checkpoints(self):
        (self.root / 'text_pages/0002.txt').write_text('A separate same-day ruling.')
        (self.root / 'image_pages/0002.png').write_bytes(b'separate order image')
        apply_manual_override(self.root, mode='ct_only')
        self._run_gui_pipeline('minutes', 'March 5, 2026')

    def _basic_worker(self):
        from recordprep.ui import main_window as ui
        worker = SimpleNamespace(
            _raise_if_stop_requested=Mock(),
            _extract_response_text=lambda payload: payload,
            _extract_json_payload=lambda text: text,
        )
        worker._classify_image = lambda *args: ui.RecordPrepWindow._classify_image(worker, *args)
        return ui, worker

    def test_profile_basic_retries_invalid_responses_without_relaxing_taxonomy(self):
        ui, worker = self._basic_worker()
        settings = self.settings | {"profile_snapshot": self.profile, "profile_kind": "ct"}
        for invalid in ('not JSON', '[]', '{}', '{"page_type":"RT_body"}',
                        '{"page_type":"private model prose"}', '{"page_type":true}'):
            with self.subTest(invalid=invalid), patch.object(
                ui, "_post_json_with_retries",
                side_effect=[invalid, invalid, '{"page_type":"CT_report"}'],
            ) as request:
                result = ui.RecordPrepWindow._classify_image_with_page_type(
                    worker, settings, "0001.txt", self.root / "image_pages/0001.png")
                self.assertEqual(result, {"file_name": "0001.txt", "page_type": "CT_report"})
                self.assertEqual(request.call_count, 3)

    def test_profile_basic_exhaustion_is_bounded_actionable_and_content_free(self):
        ui, worker = self._basic_worker()
        settings = self.settings | {"profile_snapshot": self.profile, "profile_kind": "ct"}
        before = {p: p.read_bytes() for p in (self.root / "classification").iterdir()}
        with patch.object(ui, "_post_json_with_retries",
                          return_value='{"page_type":"PRIVATE RESPONSE CONTENT"}') as request:
            with self.assertRaises(RuntimeError) as error:
                ui.RecordPrepWindow._classify_image_with_page_type(
                    worker, settings, "0001.txt", self.root / "image_pages/0001.png")
        self.assertEqual(request.call_count, 3)
        self.assertIn("0001.txt after 3 attempts", str(error.exception))
        self.assertIn("unsupported_page_type", str(error.exception))
        self.assertNotIn("PRIVATE RESPONSE CONTENT", str(error.exception))
        self.assertEqual(before, {p: p.read_bytes() for p in (self.root / "classification").iterdir()})

    def test_profile_basic_does_not_retry_operational_errors_or_ignore_stop(self):
        from recordprep.classification_profiles import ClassifierResponseError
        ui, worker = self._basic_worker()
        for error in (OSError("source unavailable"), ValueError("invalid configuration"),
                      RuntimeError("transport failed")):
            with self.subTest(error=type(error).__name__):
                worker._classify_image = Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    ui.RecordPrepWindow._classify_image_with_page_type(
                        worker, self.settings, "0001.txt", self.root / "image_pages/0001.png")
                worker._classify_image.assert_called_once()
        worker._classify_image = Mock(side_effect=ClassifierResponseError("invalid response"))
        worker._raise_if_stop_requested = Mock(side_effect=[None, InterruptedError("stopped")])
        with self.assertRaises(InterruptedError):
            ui.RecordPrepWindow._classify_image_with_page_type(
                worker, self.settings, "0001.txt", self.root / "image_pages/0001.png")
        worker._classify_image.assert_called_once()

    def test_advanced_retries_invalid_answers_for_all_five_tasks(self):
        ui, worker = self._basic_worker()
        for task in ("first_hearing", "first_minute", "first_form", "first_report", "first_motion"):
            settings = self.settings | {"profile_kind": task}
            for invalid in ('not JSON', '[]', '{}', '{"first_page":"unknown"}',
                            '{"first_page":1}', '{"is_first_page":"yes"}'):
                with self.subTest(task=task, invalid=invalid), patch.object(
                    ui, "_post_json_with_retries",
                    side_effect=[invalid, invalid, '{"first_page":false}'],
                ) as request:
                    result = ui.RecordPrepWindow._classify_image_with_first_page(
                        worker, settings, "0001.txt", self.root / "image_pages/0001.png")
                    self.assertEqual(result, {"file_name": "0001.txt", "first_page": "no"})
                    self.assertEqual(request.call_count, 3)

    def test_advanced_exhaustion_is_bounded_and_content_free(self):
        ui, worker = self._basic_worker()
        with patch.object(ui, "_post_json_with_retries",
                          return_value='{"first_page":"PRIVATE RESPONSE CONTENT"}') as request:
            with self.assertRaises(RuntimeError) as error:
                ui.RecordPrepWindow._classify_image_with_first_page(
                    worker, self.settings | {"profile_kind": "first_report"},
                    "0001.txt", self.root / "image_pages/0001.png")
        self.assertEqual(request.call_count, 3)
        for text in ("0001.txt", "report first-page check", "after 3 attempts", "Retry Classification advanced"):
            self.assertIn(text, str(error.exception))
        self.assertNotIn("PRIVATE RESPONSE CONTENT", str(error.exception))

    def test_advanced_does_not_retry_operational_errors_or_ignore_stop(self):
        from recordprep.classification_profiles import ClassifierResponseError
        ui, worker = self._basic_worker()
        settings = self.settings | {"profile_kind": "first_motion"}
        for error in (OSError("source unavailable"), ValueError("invalid configuration"),
                      RuntimeError("transport failed"), ui.StopRequested()):
            worker._classify_image = Mock(side_effect=error)
            with self.assertRaises(type(error)):
                ui.RecordPrepWindow._classify_image_with_first_page(
                    worker, settings, "0001.txt", self.root / "image_pages/0001.png")
            worker._classify_image.assert_called_once()
        worker._classify_image = Mock(side_effect=ClassifierResponseError("invalid response"))
        worker._raise_if_stop_requested = Mock(side_effect=[None, ui.StopRequested()])
        with self.assertRaises(ui.StopRequested):
            ui.RecordPrepWindow._classify_image_with_first_page(
                worker, settings, "0001.txt", self.root / "image_pages/0001.png")
        worker._classify_image.assert_called_once()

    def test_structural_response_contract_cannot_be_changed_by_guidance(self):
        self.assertEqual(normalize_classifier({"page_type": "ct_report"}, "ct"), {"page_type": "CT_report"})
        with self.assertRaises(ValueError):
            normalize_classifier({"page_type": "new_executable_stage"}, "ct")
        self.assertEqual(normalize_classifier({"date": "February 30, 2026"}, "date_minute"), {"date": ""})


if __name__ == "__main__":
    unittest.main()
