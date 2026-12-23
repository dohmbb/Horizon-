"""Ensure the Replit web artifact publishes the actual Horizon dashboard."""
import pathlib
import shutil
import subprocess
import tempfile
try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]

class PublishedDashboardTest(unittest.TestCase):
    def test_public_artifact_uses_canonical_ticket(self):
        if tomllib is None:
            self.skipTest("tomllib/tomli not available")
        canonical = pathlib.Path("horizon-one/horizon/luxury.html")
        legacy = pathlib.Path("horizon-one/horizon/dashboard.html")
        fallback = pathlib.Path("artifacts/btc-paper-markets/index.html")
        metadata = ROOT / "artifacts/btc-paper-markets/.replit-artifact/artifact.toml"
        production = tomllib.loads(metadata.read_text())["services"][0]["production"]
        self.assertEqual((ROOT / fallback).read_bytes(), (ROOT / canonical).read_bytes())
        with tempfile.TemporaryDirectory() as scratch:
            work = pathlib.Path(scratch)
            for path in (canonical, fallback, legacy):
                (work / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, work / path)
            subprocess.run(production["build"], cwd=work, check=True)
            public = work / production["publicDir"] / "index.html"
            self.assertEqual(public.read_bytes(), (ROOT / canonical).read_bytes())
            self.assertIn("Horizon Luxury", public.read_text())
            self.assertIn("LIVE TICKET", public.read_text())
            self.assertEqual((public.parent / "legacy.html").read_bytes(), (ROOT / legacy).read_bytes())
            self.assertNotIn("m15-", public.read_text())


