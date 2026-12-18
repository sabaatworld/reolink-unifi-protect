import re
from pathlib import Path

from unifi.version import __version__


def test_version_is_generated_and_shaped():
    assert re.fullmatch(r"\d+\.\d+\.\d+(\+\d+\.g[0-9a-f]+)?", __version__)
    text = Path("unifi/version.py").read_text()
    assert "do not edit by hand" in text
    assert "cut-release" in text
