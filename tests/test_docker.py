import shlex
import unittest
from pathlib import Path
from unittest.mock import patch


class DockerHealthcheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
        line = next(
            line.strip() for line in dockerfile.read_text().splitlines()
            if line.strip().startswith("CMD python -c ")
        )
        cls.probe = compile(shlex.split(line)[3], "Dockerfile HEALTHCHECK", "exec")

    def check_probe(self, private_mode, status, expected_status):
        with patch.dict("os.environ", {"PRIVATE_APP": private_mode, "PORT": "8123"}, clear=True):
            with patch("http.client.HTTPConnection") as client:
                client.return_value.getresponse.return_value.status = status
                if status == expected_status:
                    exec(self.probe, {})
                else:
                    with self.assertRaisesRegex(AssertionError, f"received {status}"):
                        exec(self.probe, {})
                client.assert_called_once_with("127.0.0.1", 8123, timeout=4)
                path = "/api/state" if private_mode.lower() in {"true", "1"} else "/"
                client.return_value.request.assert_called_once_with("GET", path)
                client.return_value.close.assert_called_once()

    def test_public_app_requires_success(self):
        for mode in ("false", "0"):
            for status in (200, 401, 403, 500):
                with self.subTest(mode=mode, status=status):
                    self.check_probe(mode, status, 200)

    def test_private_app_requires_authentication(self):
        for mode in ("true", "TRUE", "1"):
            for status in (200, 401, 403, 500):
                with self.subTest(mode=mode, status=status):
                    self.check_probe(mode, status, 401)

    def test_unreachable_app_fails_healthcheck(self):
        with patch("http.client.HTTPConnection") as client:
            client.return_value.request.side_effect = TimeoutError("App unavailable")
            with self.assertRaises(TimeoutError):
                exec(self.probe, {})


if __name__ == "__main__":
    unittest.main()
