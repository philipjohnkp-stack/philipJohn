import base64
import importlib.util
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import create_app
from ocr import extract_text


class OCRRouteTests(unittest.TestCase):
    def test_empty_ocr_is_an_explicit_error(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({
                "TESTING": True,
                "STORE_PATH": Path(directory) / "store.sqlite3",
                "LOG_DIR": Path(directory) / "logs",
            })
            client = app.test_client()
            client.get("/")
            with client.session_transaction() as session:
                csrf = session["csrf"]
            for text, expected in (("", 422), ("   ", 422), ("SUMIF by Region", 200)):
                with self.subTest(text=text), patch("app.extract_text", return_value=text):
                    response = client.post(
                        "/api/ocr",
                        json={"image": "data:image/png;base64," + base64.b64encode(b"image").decode()},
                        headers={"X-CSRF-Token": csrf},
                    )
                    self.assertEqual(response.status_code, expected)
                    if expected == 200:
                        self.assertEqual(response.get_json()["text"], text)
                    else:
                        self.assertIn("No readable text", response.get_json()["error"])


@unittest.skipUnless(
    all(importlib.util.find_spec(name) for name in ("PIL", "numpy", "rapidocr_onnxruntime")),
    "Optional local OCR dependencies are not installed",
)
class LocalOCRTests(unittest.TestCase):
    def image_bytes(self):
        from PIL import Image

        image = Image.new("RGBA", (120, 24), (0, 0, 0, 0))
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    def test_empty_result_retries_upscaled_with_white_background(self):
        engine = MagicMock(side_effect=[
            (None, None),
            ([[None, "SUMIF by Region", 0.99]], None),
        ])
        with patch("ocr._engine", engine), patch("ocr.vision_text") as vision:
            self.assertEqual(extract_text(self.image_bytes()), "SUMIF by Region")
            self.assertEqual(engine.call_count, 2)
            first = engine.call_args_list[0].args[0]
            second = engine.call_args_list[1].args[0]
            self.assertEqual(first.shape, (24, 120, 3))
            self.assertTrue((first == 255).all())
            self.assertEqual(second.shape, (48, 240, 3))
            vision.assert_not_called()

    def test_success_does_not_retry(self):
        engine = MagicMock(return_value=([[None, "Original text", 0.99]], None))
        with patch("ocr._engine", engine):
            self.assertEqual(extract_text(self.image_bytes()), "Original text")
            engine.assert_called_once()

    def test_blank_stays_blank_without_external_fallback(self):
        engine = MagicMock(return_value=(None, None))
        with patch("ocr._engine", engine), patch("ocr.vision_text") as vision:
            self.assertEqual(extract_text(self.image_bytes()), "")
            self.assertEqual(engine.call_count, 2)
            vision.assert_not_called()
