"""The optional model tag (/tag_on): a fixed last line naming the model that wrote the answer."""
import unittest
from unittest import mock

import config
from core import pipeline
from core.session import Session
from services import ai_router as router
from tests import test_ai_router as router_tests


class ServedByTests(router_tests.RouterTestCase):
    def served(self, **kwargs):
        served_by = []
        router.process_ai_query("سلام", served_by=served_by, **kwargs)
        return served_by

    def test_groq_answer_is_labelled_with_the_model_name_without_vendor_prefix(self):
        self.assertEqual(self.served(model_name="openai/gpt-oss-120b"), ["gpt-oss-120b"])
        self.assertEqual(self.served(model_name="qwen/qwen3.8-27b"), ["qwen3.8-27b"])
        self.assertEqual(self.served(model_name="plain-name"), ["plain-name"])

    def test_gemini_answer_is_labelled_gemini(self):
        self.assertEqual(self.served(model_name=config.MODEL_GEMINI), ["Gemini"])

    def test_failover_labels_the_model_that_actually_answered(self):
        self.groq_behavior = self.failing()
        self.assertEqual(self.served(model_name="openai/gpt-oss-120b"), ["Gemini"])
        self.groq_behavior = lambda *a, **k: "GROQ-ANSWER"
        self.gemini_behavior = self.failing()
        self.assertEqual(self.served(model_name=config.MODEL_GEMINI), [router.groq_label(config.MODEL_FAST)])

    def test_image_and_pdf_are_labelled_gemini(self):
        self.assertEqual(self.served(image={"data": b"x", "mime": "image/png"}), ["Gemini"])

    def test_nothing_is_labelled_when_every_provider_fails(self):
        self.groq_behavior = self.failing()
        self.gemini_behavior = self.failing()
        served_by = []
        with self.assertRaises(RuntimeError):
            router.process_ai_query("q", model_name=config.MODEL_FAST, served_by=served_by)
        self.assertEqual(served_by, [])

    def test_served_by_is_optional(self):
        answer, note = router.process_ai_query("q", model_name=config.MODEL_FAST)
        self.assertEqual((answer, note), ("GROQ-ANSWER", ""))


class PipelineTagTests(unittest.TestCase):
    def setUp(self):
        self.label = "Gemini"
        self.note = ""

        def fake_process(user_text, **kwargs):
            if self.label:
                kwargs["served_by"].append(self.label)
            kwargs["web_sources"].extend(["https://example.com/a"])
            return "ANSWER", self.note

        for target, value in (("process_ai_query", fake_process), ("prepare_link_prompt", lambda text: (None, None, None))):
            p = mock.patch.object(pipeline, target, value)
            p.start()
            self.addCleanup(p.stop)

    def test_off_by_default(self):
        self.assertFalse(Session().show_model)
        self.assertNotIn("🧠", pipeline.run_chat(Session(), "q"))

    def test_on_adds_a_fixed_last_line(self):
        out = pipeline.run_chat(Session(show_model=True), "q")
        self.assertTrue(out.endswith("\n\n🧠 Gemini"))
        self.assertEqual(out.count("🧠"), 1)

    def test_tag_comes_after_sources_and_the_failover_note(self):
        self.note = "\n[NOTE]"
        out = pipeline.run_chat(Session(show_model=True), "q")
        self.assertLess(out.index("https://example.com/a"), out.index("[NOTE]"))
        self.assertLess(out.index("[NOTE]"), out.index("🧠 Gemini"))

    def test_turning_it_off_restores_the_old_output(self):
        s = Session(show_model=True)
        s.apply_action("tag_off")
        self.assertNotIn("🧠", pipeline.run_chat(s, "q"))

    def test_exam_mode_never_gets_a_tag(self):
        self.assertNotIn("🧠", pipeline.run_chat(Session(show_model=True, exam_mode=True), "q"))

    def test_no_tag_when_the_router_named_no_model(self):
        self.label = None
        self.assertNotIn("🧠", pipeline.run_chat(Session(show_model=True), "q"))

    def test_memory_never_stores_the_tag(self):
        s = Session(show_model=True, memory_on=True)
        pipeline.run_chat(s, "q")
        self.assertEqual(s.history[-1]["content"], "ANSWER")

    def test_error_replies_get_no_tag(self):
        with mock.patch.object(pipeline, "process_ai_query", side_effect=RuntimeError("down")):
            self.assertNotIn("🧠", pipeline.run_chat(Session(show_model=True), "q"))


if __name__ == "__main__":
    unittest.main()
