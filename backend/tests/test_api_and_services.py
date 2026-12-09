import io
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from pptx import Presentation
from pypdf import PdfWriter

# Ensure backend/ is on sys.path and dummy env vars exist if running in isolated CI
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-supabase-key")
os.environ.setdefault("GOOGLE_API_KEY", "test-google-key")

from app.main import app  # noqa: E402
from app.services import llm as llm_service  # noqa: E402
from app.services import extractors  # noqa: E402
from app.services.limiter import limiter  # noqa: E402


def _make_sample_pptx_bytes() -> bytes:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Neural Networks Overview"
    slide.placeholders[1].text = "Backpropagation updates weights using gradient descent."
    table_shape = slide.shapes.add_table(2, 2, 100, 100, 500000, 200000)
    table_shape.table.cell(0, 0).text = "Layer"
    table_shape.table.cell(0, 1).text = "Activation"
    table_shape.table.cell(1, 0).text = "Hidden"
    table_shape.table.cell(1, 1).text = "ReLU"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _make_blank_pdf_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class TestMultiModelAndRoutes(unittest.TestCase):
    def setUp(self):
        limiter.reset()
        self.client = TestClient(app)

    def test_root_health_check(self):
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "online")

    def test_list_models_defaults_to_deepseek(self):
        with patch.dict(os.environ, {
            "DEEPSEEK_API_KEY": "sk-ds-test",
            "GOOGLE_API_KEY": "g-test",
        }):
            res = self.client.get("/api/models")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data["default_model"], "deepseek")
            ids = [m["id"] for m in data["models"]]
            self.assertEqual(ids, ["deepseek", "gemini"])
            model_names = {m["id"]: m["model_name"] for m in data["models"]}
            display_names = {m["id"]: m["display_name"] for m in data["models"]}
            self.assertEqual(model_names["deepseek"], "deepseek-v4-pro")
            self.assertEqual(model_names["gemini"], "gemini-4-hydrogen")
            self.assertEqual(display_names["deepseek"], "DeepSeek V4 Pro")
            self.assertEqual(display_names["gemini"], "Gemini 4 Hydrogen")
            self.assertTrue(all(m["configured"] for m in data["models"]))

    def test_resolve_model_id_and_factory(self):
        self.assertEqual(llm_service.resolve_model_id(None), "deepseek")
        self.assertEqual(llm_service.resolve_model_id(""), "deepseek")
        self.assertEqual(llm_service.resolve_model_id("DeepSeek"), "deepseek")
        self.assertEqual(llm_service.resolve_model_id("deepseek-v4-pro"), "deepseek")
        self.assertEqual(llm_service.resolve_model_id("gemini"), "gemini")
        self.assertEqual(llm_service.resolve_model_id("gemini-4-hydrogen"), "gemini")

        # ChatGPT / unknown models must be rejected
        for unsupported in ("chatgpt", "openai", "unknown-model"):
            with self.assertRaises(ValueError):
                llm_service.resolve_model_id(unsupported)

        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-ds-test", "GOOGLE_API_KEY": "g-test"}):
            ds_llm = llm_service.get_chat_llm("deepseek")
            self.assertEqual(ds_llm.model_name, "deepseek-v4-pro")
            self.assertEqual(str(ds_llm.openai_api_base).rstrip("/"), "https://api.deepseek.com")

            gem_llm = llm_service.get_chat_llm("gemini")
            self.assertIn("gemini-4-hydrogen", gem_llm.model)

    def test_missing_deepseek_key_raises_clear_error(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}, clear=False):
            with self.assertRaises(ValueError) as ctx:
                llm_service.get_chat_llm("deepseek")
            self.assertIn("DEEPSEEK_API_KEY", str(ctx.exception))

    def test_quiz_json_parser_handles_fences_and_prose(self):
        fenced = """Here is your quiz:
```json
{
  "questions": [
    {
      "question": "What is RAG?",
      "options": ["A", "B", "C", "D"],
      "correct_index": 0,
      "explanation": "Retrieval-Augmented Generation."
    }
  ]
}
```
Hope that helps!"""
        parsed = llm_service._parse_quiz_json(fenced)
        self.assertEqual(len(parsed["questions"]), 1)
        self.assertEqual(parsed["questions"][0]["correct_index"], 0)

    def test_pptx_extractor_reads_text_and_tables(self):
        import asyncio
        pptx_bytes = _make_sample_pptx_bytes()
        chunks = asyncio.run(extractors.extract_text_from_pptx(pptx_bytes, "deck.pptx"))
        self.assertEqual(len(chunks), 1)
        self.assertIn("Backpropagation", chunks[0]["content"])
        self.assertIn("ReLU", chunks[0]["content"])
        self.assertEqual(chunks[0]["metadata"]["slide"], 1)

    def test_youtube_extractor_validates_url_and_chunks(self):
        import asyncio
        fake_transcript = [
            SimpleNamespace(start=0.0, text="Welcome to machine learning basics."),
            SimpleNamespace(start=12.5, text="Today we study gradient descent."),
        ]
        fake_transcript_obj = MagicMock()
        fake_transcript_obj.fetch.return_value = fake_transcript
        fake_list = MagicMock()
        fake_list.find_transcript.return_value = fake_transcript_obj

        with patch("app.services.extractors.YouTubeTranscriptApi") as mock_yt:
            mock_yt.return_value.list.return_value = fake_list
            chunks = asyncio.run(extractors.extract_text_from_youtube("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
            self.assertEqual(len(chunks), 1)
            self.assertEqual(chunks[0]["metadata"]["timestamp"], "0:00")
            self.assertEqual(chunks[0]["metadata"]["type"], "youtube")

        with self.assertRaises(ValueError):
            asyncio.run(extractors.extract_text_from_youtube("https://example.com/not-youtube"))

    def test_process_route_pptx_and_empty_pdf_validation(self):
        # Empty/blank PDF should return 400 (not 500)
        blank_pdf = _make_blank_pdf_bytes()
        res_empty = self.client.post(
            "/api/process",
            data={"source_type": "pdf", "session_id": "sess-1"},
            files={"file": ("blank.pdf", blank_pdf, "application/pdf")},
        )
        self.assertEqual(res_empty.status_code, 400)
        self.assertIn("No readable text", res_empty.json()["detail"])

        # Valid PPTX upload with mocked vector_store and summary
        pptx_bytes = _make_sample_pptx_bytes()
        with patch("app.api.file_upload.generate_source_summary", new=AsyncMock(return_value="Intro to neural networks.")), \
             patch("app.api.file_upload.process_and_store_chunks", new=AsyncMock(return_value={"chunks_stored": 2})):
            res_ok = self.client.post(
                "/api/process",
                data={"source_type": "pptx", "session_id": "sess-1", "model": "deepseek"},
                files={"file": ("slides.pptx", pptx_bytes, "application/vnd.openxmlformats-officedocument.presentationml.presentation")},
            )
        self.assertEqual(res_ok.status_code, 200)
        body = res_ok.json()
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["chunks_embedded"], 2)
        self.assertEqual(body["summary"], "Intro to neural networks.")

    def test_chat_and_stream_routes_default_and_switch_models(self):
        fake_chunks = [
            {
                "content": "Gradient descent minimizes loss.",
                "metadata": {"source": "notes.pdf", "type": "pdf", "page": 3},
            }
        ]

        class FakeLLM:
            def __init__(self, reply_text: str):
                self.reply_text = reply_text

            async def ainvoke(self, messages):
                return SimpleNamespace(content=self.reply_text)

            async def astream(self, messages):
                for part in self.reply_text.split(" "):
                    yield SimpleNamespace(content=part + " ")

        with patch("app.services.llm.retrieve_relevant_chunks", new=AsyncMock(return_value=fake_chunks)), \
             patch("app.services.llm.get_chat_llm", side_effect=lambda model=None, temperature=0.3: FakeLLM(f"Answer from {model}")), \
             patch("app.api.chat.get_chat_llm", side_effect=lambda model=None, temperature=0.3: FakeLLM(f"Answer from {model}")):

            # 1. Standard /api/chat omitting model -> defaults to deepseek
            res = self.client.post("/api/chat", json={"session_id": "sess-1", "message": "What is gradient descent?"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["model"], "deepseek")
            self.assertIn("Answer from deepseek", res.json()["answer"])
            self.assertEqual(len(res.json()["citations"]), 1)

            # 2. /api/chat/stream with gemini
            stream_res = self.client.post(
                "/api/chat/stream",
                json={"session_id": "sess-1", "message": "Explain", "model": "gemini"},
            )
            self.assertEqual(stream_res.status_code, 200)
            events = [
                json.loads(line[6:])
                for line in stream_res.text.splitlines()
                if line.startswith("data: ")
            ]
            self.assertEqual(events[0]["type"], "citations")
            self.assertEqual(events[0]["model"], "gemini")
            tokens = "".join(e["content"] for e in events if e["type"] == "token")
            self.assertIn("Answer from gemini", tokens)

    def test_chat_stream_returns_400_if_model_key_missing(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}, clear=False):
            res = self.client.post(
                "/api/chat/stream",
                json={"session_id": "sess-1", "message": "Hello"},
            )
            self.assertEqual(res.status_code, 400)
            self.assertIn("DEEPSEEK_API_KEY", res.json()["detail"])

    def test_quiz_route_supports_default_deepseek_and_model_override(self):
        with patch("app.api.chat.generate_quiz_questions", new=AsyncMock(return_value={
            "questions": [{"question": "Q1?", "options": ["A", "B", "C", "D"], "correct_index": 1, "explanation": "Because B."}],
            "model": "deepseek",
        })) as mock_quiz:
            res = self.client.post("/api/sessions/sess-1/quiz")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["model"], "deepseek")
            mock_quiz.assert_awaited_once_with("sess-1", model=None)

            res2 = self.client.post("/api/sessions/sess-1/quiz?model=gemini")
            self.assertEqual(res2.status_code, 200)
            mock_quiz.assert_awaited_with("sess-1", model="gemini")

    def test_delete_session_and_source_routes(self):
        mock_table = MagicMock()
        mock_exec = MagicMock()
        mock_exec.execute.return_value = SimpleNamespace(data=[{"id": 1}, {"id": 2}])
        mock_table.delete.return_value.eq.return_value = mock_exec
        mock_exec.eq.return_value = mock_exec

        with patch("app.api.file_upload.supabase") as mock_sb:
            mock_sb.table.return_value = mock_table
            res_src = self.client.delete("/api/sessions/sess-1/sources?source=notes.pdf")
            self.assertEqual(res_src.status_code, 200)
            self.assertEqual(res_src.json()["chunks_deleted"], 2)

            res_sess = self.client.delete("/api/sessions/sess-1")
            self.assertEqual(res_sess.status_code, 200)
            self.assertEqual(res_sess.json()["chunks_deleted"], 2)


if __name__ == "__main__":
    unittest.main()
