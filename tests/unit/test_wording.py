from __future__ import annotations

from tests.wording import tooltip_faults


def test_the_tooltip_rule_accepts_short_polite_sentences_one_to_a_line():
    """A sentence is in the polite form, short, without a comma that joins clauses, alone on its line. A dot
    inside a file name does not end a sentence, and with ``facts`` the lines that are no sentence do not count."""
    assert tooltip_faults("비우면 프로젝트 폴더의 .adw/models.yaml을 사용합니다.") == []
    assert tooltip_faults("값을 입력하고 저장을 누르세요.") == []
    assert tooltip_faults("값이 없습니다. 값을 입력하고 저장을 누르세요.") == ["is not one sentence to a line"]
    assert tooltip_faults("화면에 표시하는 이름이다.") == ["does not end in the polite form"]
    assert tooltip_faults("") == ["is not one sentence to a line", "does not end in the polite form"]
    assert tooltip_faults("가" * 38 + "니다.") == ["is longer than 40 characters"]
    joined = "사본을 올리는 간격이며, 10초 이상이어야 합니다."
    assert tooltip_faults(joined) == ["has a comma"] and tooltip_faults("사본을 올리는 간격입니다. (10초 이상)") == []
    saved = "변경한 값을 저장합니다.\n저장 위치: /p/.adw/config.yaml"
    assert tooltip_faults(saved) == ["is not one sentence to a line", "does not end in the polite form"]
    assert tooltip_faults(saved, facts=True) == []
    assert tooltip_faults("주소 director\n모델 claude-opus-5-5 · 점수 100", facts=True) == []


def test_the_tooltip_rule_accepts_a_second_line_that_says_what_to_do():
    """What the element means, then what the operator does about it: two sentences at most, each on its line.
    The choices of a list are lines of facts."""
    budget = "정해진 예산이 모두 소진되었습니다.\n계속하려면 작업의 '예산 승인' 항목에서 예산을 늘려주세요."
    assert tooltip_faults(budget) == []
    mode = "런타임의 실행 방식을 선택합니다.\n- 에이전트 실행: 에이전트가 작업을 처리\n- 관찰 전용: 진행 상황만 표시"
    assert tooltip_faults(mode, facts=True) == []
    three = "모델을 배정합니다.\n결과는 저장하지 않습니다.\n다시 확인하세요."
    assert tooltip_faults(three, facts=True) == ["has more than 2 sentences"]


def test_the_tooltip_rule_accepts_a_value_in_brackets_after_the_sentence():
    """A value follows the sentence in brackets and is no part of it: it is no sentence itself and short."""
    assert tooltip_faults("작업 목록을 새로고침 합니다. (3초 전 새로고침됨)") == []
    assert tooltip_faults("서비스의 접속 주소입니다. (예: https://api.deepseek.com)") == []
    assert tooltip_faults("변경한 값을 저장합니다. (런타임 재시작 후 적용)\n저장 위치: /p/.adw/config.yaml", facts=True) == []
    assert tooltip_faults("추가할 AI 서비스의 이름입니다. (영문 소문자, 숫자, -, _)") == []  # a comma inside the brackets
    assert tooltip_faults("횟수입니다. (0이면 제한하지 않습니다.)") == ["is not one sentence to a line"]
    assert tooltip_faults("횟수입니다. (" + "가" * 61 + ")") == ["has a value longer than 60 characters"]
    unassigned = "모델 미정(작업을 시작할 때 배정)"
    assert tooltip_faults(unassigned) == ["is not one sentence to a line", "does not end in the polite form"]
