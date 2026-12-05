"""Network boundaries for the optional upstream check, without network access."""
import importlib.util
import io
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("check_upstream", ROOT / "scripts/check_upstream.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


@pytest.mark.parametrize("url", [
    "http://api.github.com/repos/a/b",
    "https://api.github.com.evil.test/repos/a/b",
    "https://api.github.com:443/repos/a/b",
    "https://user@api.github.com/repos/a/b",
])
def test_fetch_rejects_other_origins(url):
    with pytest.raises(ValueError):
        check.fetch(url)


def test_upstream_pin_parser_keeps_credentials_out_of_errors():
    assert check.owner_repo("https://github.com/iFurySt/open-computer-use.git") == ("iFurySt", "open-computer-use")
    with pytest.raises(ValueError, match="^Invalid GitHub repository URL in the upstream pin\\.$"):
        check.owner_repo("https://fixture-credential@github.com/owner/repo")


def test_missing_gh_uses_anonymous_request(monkeypatch):
    monkeypatch.setattr(check.subprocess, "run", Mock(side_effect=FileNotFoundError()))
    opener = MagicMock()
    opener.open.return_value.__enter__ = Mock(return_value=io.BytesIO(b'{"ok": true}'))
    opener.open.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(check.urllib.request, "build_opener", Mock(return_value=opener))
    assert check.fetch("https://api.github.com/repos/a/b") == {"ok": True}
    request = opener.open.call_args.args[0]
    assert not request.has_header("Authorization")


@pytest.mark.parametrize("stdout", [
    "fixture_first\nfixture_second\n",
    "fixture_first\rfixture_second\n",
    "fixture_first\x00fixture_second\n",
    "fixture_first fixture_second\n",
])
def test_malformed_gh_output_uses_anonymous_request(monkeypatch, capsys, stdout):
    monkeypatch.setattr(check.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, stdout)))
    opener = MagicMock()
    opener.open.return_value.__enter__ = Mock(return_value=io.BytesIO(b'{}'))
    monkeypatch.setattr(check.urllib.request, "build_opener", Mock(return_value=opener))

    assert check.fetch("https://api.github.com/repos/a/b") == {}
    request = opener.open.call_args.args[0]
    assert not request.has_header("Authorization")
    assert capsys.readouterr() == ("", "")


def test_redirects_stay_on_origin_and_do_not_forward_token(monkeypatch):
    monkeypatch.setattr(check.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, "secret\n")))
    opener = MagicMock()
    opener.open.return_value.__enter__ = Mock(return_value=io.BytesIO(b'{}'))
    opener.open.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(check.urllib.request, "build_opener", Mock(return_value=opener))
    check.fetch("https://api.github.com/repos/a/b")
    request = opener.open.call_args.args[0]
    assert request.get_header("Authorization") == "Bearer secret"
    handler = check.ApiRedirectHandler()
    redirected = handler.redirect_request(request, None, 302, "Found", {}, "https://api.github.com/repos/a/c")
    assert not redirected.has_header("Authorization")
    with pytest.raises(urllib.error.URLError):
        handler.redirect_request(request, None, 302, "Found", {}, "https://evil.test/")
