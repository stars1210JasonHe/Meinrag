""".txt / .md uploads must load as UTF-8 whatever the host's default encoding is.

The bug: LangChain's TextLoader with no encoding opens files in the platform
codepage, which is GBK on a Chinese-locale Windows host, so a UTF-8 file with
Chinese text failed at parse. CI runs on Linux, where the default is already
UTF-8, so a plain upload test would pass with or without the fix. These tests
therefore simulate the Windows host: every text-mode open() that does not name
an encoding is forced to GBK, which is exactly what CPython does there.
"""
import asyncio
import builtins

import pytest

from app.config import Settings
from app.services.document_processor import DocumentProcessor

TEXT = "量子力学中，位置和动量不能同时精确测量。\n\nThe uncertainty principle applies to every particle.\n"


@pytest.fixture
def gbk_default_open(monkeypatch):
    """Make open() behave like a Chinese-locale Windows host: no encoding -> GBK."""
    real_open = builtins.open

    def open_like_chinese_windows(file, mode="r", buffering=-1, encoding=None, *args, **kwargs):
        if "b" not in mode and encoding is None:
            encoding = "gbk"
        return real_open(file, mode, buffering, encoding, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_like_chinese_windows)


def _load(path, monkeypatch, fallbacks=""):
    monkeypatch.setenv("TEXT_FALLBACK_ENCODINGS", fallbacks)
    return asyncio.run(DocumentProcessor(Settings()).load_and_split(path))


def test_simulated_host_really_defaults_to_gbk(tmp_path, gbk_default_open):
    """Control: under the fixture, a bare open() of a UTF-8 Chinese file fails the way
    it did on the Windows host. If this ever passes, the tests below prove nothing."""
    p = tmp_path / "control.txt"
    p.write_bytes(TEXT.encode("utf-8"))
    with pytest.raises(UnicodeDecodeError):
        with open(p) as f:
            f.read()


@pytest.mark.parametrize("suffix", [".txt", ".md"])
def test_utf8_chinese_file_loads_on_gbk_default_host(tmp_path, monkeypatch, gbk_default_open, suffix):
    p = tmp_path / f"notes{suffix}"
    p.write_bytes(TEXT.encode("utf-8"))
    chunks = _load(p, monkeypatch)
    joined = "".join(c.page_content for c in chunks)
    assert "位置和动量不能同时精确测量" in joined
    assert "uncertainty principle" in joined


def test_utf8_bom_is_dropped(tmp_path, monkeypatch, gbk_default_open):
    p = tmp_path / "bom.txt"
    p.write_bytes(b"\xef\xbb\xbf" + TEXT.encode("utf-8"))
    chunks = _load(p, monkeypatch)
    assert not chunks[0].page_content.startswith("﻿")
    assert chunks[0].page_content.startswith("量子力学")


def test_non_utf8_file_is_rejected_not_guessed(tmp_path, monkeypatch):
    """A GBK-encoded file must fail loudly by default: decoding it as anything else
    would index garbled text without an error."""
    p = tmp_path / "legacy.txt"
    p.write_bytes(TEXT.encode("gbk"))
    with pytest.raises(ValueError, match="TEXT_FALLBACK_ENCODINGS"):
        _load(p, monkeypatch)


def test_fallback_encoding_is_opt_in(tmp_path, monkeypatch):
    p = tmp_path / "legacy.txt"
    p.write_bytes(TEXT.encode("gbk"))
    chunks = _load(p, monkeypatch, fallbacks="gb18030")
    assert "位置和动量不能同时精确测量" in "".join(c.page_content for c in chunks)
