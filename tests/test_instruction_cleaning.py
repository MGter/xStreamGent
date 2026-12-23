"""过长项目指令的清洗：章节切分、输出解析、覆盖校验、缓存与失败退回。"""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from xsgent.agent import instruction_cleaning as ic
from xsgent.agent.instruction_cleaning import (
    InstructionCleaning,
    cached_replacements,
    ensure_cleaned,
    parse_clean_output,
    split_sections,
)
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TokenUsage, TurnComplete
from xsgent.project_context import project_instructions_note

DOC = """# 项目约定

## 规则
- 必须通过 EMR 下发配置，不得绕过。
- 例外：字幕可自行下发。

## 状态快照
2026-11-24 08:20 设备正常。
```bash
# 代码块里的井号不是标题
echo ok
```

## 文件清单
- a.md
- b.md
"""


class FakeLLM:
    """按剧本返回清洗输出（或抛异常），并记录请求。"""

    def __init__(self, responses: list[str | Exception]) -> None:
        self._responses = list(responses)
        self.requests: list[list[Any]] = []

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append(copy.deepcopy(messages))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        yield TurnComplete(
            AssistantTurn(content=item), TokenUsage(prompt_tokens=10, completion_tokens=5)
        )


def _llm(fake: FakeLLM) -> LLM:
    return cast(LLM, fake)


@pytest.fixture(autouse=True)
def _reset_failures() -> None:
    ic._FAILED_KEYS.clear()


def _workspace(tmp_path: Path, text: str = DOC) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "AGENTS.md").write_text(text, "utf-8")
    return ws


def test_split_sections_uses_original_line_numbers_and_skips_fenced_hashes() -> None:
    sections = split_sections(DOC)
    assert [(s.id, s.title, s.start, s.end) for s in sections] == [
        ("S0", "项目约定", 1, 2),
        ("S1", "规则", 3, 6),
        ("S2", "状态快照", 7, 13),
        ("S3", "文件清单", 14, 16),
    ]
    assert not sections[0].has_body and sections[1].has_body


def test_parse_clean_output_ignores_unknown_ids() -> None:
    sections = split_sections(DOC)
    keep, kept, index = parse_clean_output(
        "<keep>规则原文</keep>\n<kept_sections>S1, S9</kept_sections>\n"
        "<index>\nS2 | 设备状态快照\n- S3: 文档清单\nS9 | 不存在\n</index>",
        sections,
    )
    assert keep == "规则原文"
    assert kept == {"S1"}
    assert index == {"S2": "设备状态快照", "S3": "文档清单"}


def test_parse_clean_output_rejects_missing_tags() -> None:
    with pytest.raises(ic.InstructionCleaningError):
        parse_clean_output("随便写点什么", split_sections(DOC))


async def test_ensure_cleaned_builds_index_with_code_line_numbers_and_caches(
    tmp_path: Path,
) -> None:
    ws = _workspace(tmp_path, DOC + "\n## 背景\n" + "很长的背景说明。" * 200 + "\n")
    cache = tmp_path / "cache"
    cleaning = InstructionCleaning(threshold=100, model="cheap")
    fake = FakeLLM(
        [
            "<keep>- 必须通过 EMR 下发配置，不得绕过。\n- 例外：字幕可自行下发。</keep>\n"
            "<kept_sections>S0, S1</kept_sections>\n"
            "<index>\nS2 | 11-24 设备状态\nS3 | 文档清单\nS4 | 项目背景\n</index>"
        ]
    )
    usages: list[TokenUsage] = []
    outcomes = await ensure_cleaned(
        ws, cleaning, _llm(fake), home=tmp_path / "nohome", directory=cache, on_usage=usages.append
    )
    assert len(outcomes) == 1 and not outcomes[0].cached and outcomes[0].cleaned_tokens
    assert len(usages) == 1
    sent = fake.requests[0][1]["content"]
    assert "[S2]" in sent and "<document>" in sent

    replacements = cached_replacements(ws, cleaning, home=tmp_path / "nohome", directory=cache)
    text = replacements[(ws / "AGENTS.md").resolve()]
    assert "不得绕过" in text
    assert "- L7-13 状态快照: 11-24 设备状态" in text
    assert "设备正常" not in text  # 被索引的章节不再整段注入

    # 原文不变：第二次命中缓存，不再调模型
    again = await ensure_cleaned(
        ws, cleaning, _llm(FakeLLM([])), home=tmp_path / "nohome", directory=cache
    )
    assert again[0].cached

    note = project_instructions_note(ws, tmp_path / "nohome", replacements)
    assert note is not None and "(condensed)" in note and "很长的背景说明" not in note


async def test_unclassified_sections_are_kept_verbatim(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, DOC + "\n## 背景\n" + "背景。" * 300 + "\n")
    cleaning = InstructionCleaning(threshold=100, model="m")
    fake = FakeLLM(
        [
            "<keep>只保留规则</keep>\n<kept_sections>S1</kept_sections>\n"
            "<index>\nS3 | 清单\nS4 | 背景\n</index>"
        ]
    )
    await ensure_cleaned(ws, cleaning, _llm(fake), home=tmp_path / "h", directory=tmp_path / "c")
    text = next(
        iter(
            cached_replacements(
                ws, cleaning, home=tmp_path / "h", directory=tmp_path / "c"
            ).values()
        )
    )
    # S2（状态快照）既没保留也没进索引：原样补回，不让内容悄悄丢失
    assert "Sections kept verbatim" in text and "设备正常" in text


async def test_below_threshold_files_are_not_cleaned(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    fake = FakeLLM([])
    outcomes = await ensure_cleaned(
        ws,
        InstructionCleaning(threshold=100_000, model="m"),
        _llm(fake),
        home=tmp_path / "h",
        directory=tmp_path / "c",
    )
    assert outcomes == [] and fake.requests == []


async def test_failure_falls_back_to_original_and_is_not_retried_in_process(
    tmp_path: Path,
) -> None:
    ws = _workspace(tmp_path)
    cleaning = InstructionCleaning(threshold=10, model="m")
    fake = FakeLLM([RuntimeError("网关 502")])
    outcomes = await ensure_cleaned(
        ws, cleaning, _llm(fake), home=tmp_path / "h", directory=tmp_path / "c"
    )
    assert outcomes[0].error == "网关 502"
    assert ic.describe_outcome(outcomes[0]) is not None
    assert cached_replacements(ws, cleaning, home=tmp_path / "h", directory=tmp_path / "c") == {}
    # 同一进程内不再重试（FakeLLM 已没有剧本，若重试会抛 IndexError）
    assert (
        await ensure_cleaned(
            ws, cleaning, _llm(fake), home=tmp_path / "h", directory=tmp_path / "c"
        )
        == []
    )
    note = project_instructions_note(ws, tmp_path / "h")
    assert note is not None and "设备正常" in note


async def test_result_not_shorter_keeps_original(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    cleaning = InstructionCleaning(threshold=10, model="m")
    fake = FakeLLM(
        [f"<keep>{DOC}{DOC}</keep>\n<kept_sections>S0,S1,S2,S3</kept_sections>\n<index>\n</index>"]
    )
    outcomes = await ensure_cleaned(
        ws, cleaning, _llm(fake), home=tmp_path / "h", directory=tmp_path / "c"
    )
    assert outcomes[0].cleaned_tokens is None
    assert cached_replacements(ws, cleaning, home=tmp_path / "h", directory=tmp_path / "c") == {}
    # 记了 null：下次不再调模型
    again = await ensure_cleaned(
        ws, cleaning, _llm(FakeLLM([])), home=tmp_path / "h", directory=tmp_path / "c"
    )
    assert again[0].cached


def test_cache_key_changes_with_model() -> None:
    assert ic.cache_key(InstructionCleaning(1, "a"), DOC) != ic.cache_key(
        InstructionCleaning(1, "b"), DOC
    )


async def test_switching_model_reuses_cached_cleaning_without_llm_call(tmp_path: Path) -> None:
    ws = _workspace(tmp_path, DOC + "\n## 背景\n" + "很长的背景说明。" * 200 + "\n")
    cache = tmp_path / "cache"
    home = tmp_path / "nohome"
    first = InstructionCleaning(threshold=100, model="model-a")
    second = InstructionCleaning(threshold=100, model="model-b")
    fake = FakeLLM(
        [
            "<keep>- 必须通过 EMR 下发配置，不得绕过。</keep>\n"
            "<kept_sections>S0, S1</kept_sections>\n"
            "<index>\nS2 | 设备状态\nS3 | 文档清单\nS4 | 背景\n</index>"
        ]
    )
    outcomes = await ensure_cleaned(ws, first, _llm(fake), home=home, directory=cache)
    assert len(outcomes) == 1 and not outcomes[0].cached
    # 切换主模型后命中按原文索引的回退缓存，不重复调用模型且保留同一份清洗前缀
    reused = await ensure_cleaned(ws, second, _llm(FakeLLM([])), home=home, directory=cache)
    assert len(reused) == 1 and reused[0].cached and reused[0].cleaned_tokens
    rep_a = cached_replacements(ws, first, home=home, directory=cache)
    rep_b = cached_replacements(ws, second, home=home, directory=cache)
    assert rep_a == rep_b
