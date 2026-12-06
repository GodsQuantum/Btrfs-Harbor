"""Offline regression for durable release-baseline verification."""
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import qa_release_baseline as baseline

class BaselineTests(unittest.TestCase):
    def test_valid_asset_and_checksum(self):
        data = b"pinned package contents"
        digest = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with patch.dict(baseline.ASSETS, {"qa": ("package.deb", len(data), digest)}), \
                 patch.object(baseline, "urlopen", return_value=io.BytesIO(data)):
                self.assertEqual(baseline.fetch("qa", out).read_bytes(), data)
                self.assertEqual((out / "SHA256SUMS").read_text(), f"{digest}  package.deb\n")

    def test_invalid_fetch_cannot_replace_existing_package(self):
        data = b"expected"
        digest = hashlib.sha256(data).hexdigest()
        for bad in (b"tampered", b"too long payload", b"short"):
            with self.subTest(payload=bad), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)
                (out / "package.deb").write_bytes(data)
                with patch.dict(baseline.ASSETS, {"qa": ("package.deb", len(data), digest)}), \
                     patch.object(baseline, "urlopen", return_value=io.BytesIO(bad)):
                    with self.assertRaises(ValueError):
                        baseline.fetch("qa", out)
                self.assertEqual((out / "package.deb").read_bytes(), data)
                self.assertFalse((out / "SHA256SUMS").exists())
                self.assertEqual(list(out.iterdir()), [out / "package.deb"])

if __name__ == "__main__":
    unittest.main()
