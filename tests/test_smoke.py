import os
import re
import sys

import pytest

import wlcgConverter
from wlcg import __version__

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_script_imports():
    assert callable(wlcgConverter.main)


def test_version_matches_the_changelog():
    with open(os.path.join(ROOT, "CHANGELOG.md")) as f:
        top = next(line for line in f if line.startswith("## "))
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)
    assert top.split()[1] == __version__


def test_version_option(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", "--version"])
    with pytest.raises(SystemExit) as exit_info:
        wlcgConverter.main()
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == "wlcgConverter %s" % __version__
