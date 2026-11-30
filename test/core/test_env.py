"""`agibot.core.env`：.env 优先、缺失回落 .env.example、系统环境变量优先、空值即未配置。"""

import pytest

from agibot.core import env


def _point_at(monkeypatch, tmp_path, *, with_env):
    example = tmp_path / ".env.example"
    example.write_text("FOO_URL=https://example.invalid\nFOO_KEY=\n", encoding="utf-8")
    dotenv = tmp_path / ".env"
    if with_env:
        dotenv.write_text("FOO_URL=https://real.invalid\nFOO_KEY=secret\n", encoding="utf-8")
    monkeypatch.setattr(env, "ENV_PATH", dotenv)
    monkeypatch.setattr(env, "EXAMPLE_PATH", example)
    monkeypatch.delenv("FOO_URL", raising=False)
    monkeypatch.delenv("FOO_KEY", raising=False)
    return dotenv, example


def test_prefers_dotenv_when_present(monkeypatch, tmp_path):
    dotenv, _ = _point_at(monkeypatch, tmp_path, with_env=True)
    assert env.env_file() == dotenv
    assert env.get("FOO_URL") == "https://real.invalid"
    assert env.require("FOO_KEY", "测试密钥") == "secret"


def test_falls_back_to_example_without_dotenv(monkeypatch, tmp_path):
    _, example = _point_at(monkeypatch, tmp_path, with_env=False)
    assert env.env_file() == example
    assert env.get("FOO_URL") == "https://example.invalid"


def test_empty_value_counts_as_missing(monkeypatch, tmp_path):
    _, example = _point_at(monkeypatch, tmp_path, with_env=False)
    assert env.get("FOO_KEY", "dflt") == "dflt"
    with pytest.raises(ValueError, match=r"FOO_KEY.*\.env\.example"):
        env.require("FOO_KEY", "测试密钥")


def test_process_env_overrides_file(monkeypatch, tmp_path):
    _point_at(monkeypatch, tmp_path, with_env=True)
    monkeypatch.setenv("FOO_URL", "https://override.invalid")
    assert env.get("FOO_URL") == "https://override.invalid"


def test_explicit_path_ignores_process_env(monkeypatch, tmp_path):
    dotenv, _ = _point_at(monkeypatch, tmp_path, with_env=True)
    monkeypatch.setenv("FOO_URL", "https://override.invalid")
    assert env.get("FOO_URL", path=dotenv) == "https://real.invalid"


def test_parse_handles_comments_export_quotes_and_bom(tmp_path):
    path = tmp_path / ".env"
    path.write_text("﻿# c\n\nexport A=1\nB=\"two words\"\nC='x=y'\nnot a pair\n",
                    encoding="utf-8")
    assert env.parse_env(path) == {"A": "1", "B": "two words", "C": "x=y"}


def test_edits_to_the_file_are_picked_up(monkeypatch, tmp_path):
    dotenv, _ = _point_at(monkeypatch, tmp_path, with_env=True)
    assert env.get("FOO_KEY") == "secret"
    dotenv.write_text("FOO_URL=https://real.invalid\nFOO_KEY=rotated\n", encoding="utf-8")
    import os
    stat = dotenv.stat()
    os.utime(dotenv, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert env.get("FOO_KEY") == "rotated"


def test_placeholder_counts_as_missing(tmp_path):
    path = tmp_path / ".env"
    path.write_text("HOST=<workspace-host>\n", encoding="utf-8")
    assert env.is_placeholder("<workspace-host>")
    assert env.get("HOST", "dflt", path=path) == "dflt"
    with pytest.raises(ValueError, match="HOST"):
        env.require("HOST", "测试地址", path=path)


#: 非公开地址：example 里必须是占位符。
PRIVATE_URLS = ("DASHSCOPE_API_HOST", "DASHSCOPE_OPENAI_COMPATIBLE_URL", "DASHSCOPE_BASE_URL",
                "GPT_REALTIME_BASE_URL", "GPT_OSS_BASE_URL")
#: 公开的官方端点：example 里保留真实值。
PUBLIC_URLS = ("MOSS_API_ORIGIN", "DOUBAO_ENDPOINT", "GEMINI_API_HOST")


def test_repo_example_is_desensitized():
    """入库的 .env.example：密钥全空、非公开地址全是占位符、公开端点齐全。"""
    values = env.parse_env(env.EXAMPLE_PATH)
    secrets = [k for k in values if k.endswith("_API_KEY")]
    assert secrets and all(values[k] == "" for k in secrets)
    for name in PRIVATE_URLS:
        assert env.is_placeholder(values.get(name)), name
    for name in PUBLIC_URLS:
        assert values.get(name) and not env.is_placeholder(values[name]), name
