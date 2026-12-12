"""Point Nori at a temporary config.toml for the duration of one test."""
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

PERTH = 'home_place = "Perth, Western Australia"\ntimezone = "Australia/Perth"\n'


def use_config(test, text=PERTH):
    folder = Path(test.enterContext(tempfile.TemporaryDirectory()))
    path = folder / 'config.toml'
    path.write_text(text, encoding='utf-8')
    test.enterContext(patch.dict(os.environ, {'NORI_CONFIG': str(path)}))
    return path
