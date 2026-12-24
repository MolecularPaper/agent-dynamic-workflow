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
    assert tooltip_faults("사본을 올리는 간격이며, 10초 이상이어야 합니다.") == ["has a comma"]
    counts = "주소 director\n모델 claude-opus-5-5 · 점수 100"
    assert tooltip_faults(counts) == ["is not one sentence to a line", "does not end in the polite form"]
    assert tooltip_faults(counts, facts=True) == []


def test_the_tooltip_rule_accepts_a_second_line_that_says_what_to_do():
    """What the element means, then what the operator does about it: two sentences at most, each on its line."""
    budget = "정해진 예산이 모두 소진되었습니다.\n계속하려면 작업의 '예산 승인' 항목에서 예산을 늘려주세요."
    assert tooltip_faults(budget) == []
    three = "모델을 배정합니다.\n결과는 저장하지 않습니다.\n다시 확인하세요."
    assert tooltip_faults(three) == ["has more than 2 sentences"]


def test_the_tooltip_rule_wants_a_value_on_its_own_line_and_no_brackets():
    """A value the reader needs is the second sentence or a line that names it. A sentence has no brackets,
    after it or inside it."""
    assert tooltip_faults("채널을 묶을 Discord 카테고리 이름입니다.\n비우면 프로젝트의 이름이 사용됩니다.") == []
    assert tooltip_faults("작업 목록을 새로고침 합니다.\n3초 전에 새로고침되었습니다.") == []
    assert tooltip_faults("서비스의 접속 주소입니다.\n예: https://api.deepseek.com") == []
    assert tooltip_faults("런타임의 실행 방식을 선택합니다.\n- 에이전트 실행: 에이전트가 작업을 처리\n- 관찰 전용: 진행 상황만 표시") == []
    assert tooltip_faults("변경한 값을 저장합니다.\n저장 위치: /p/.adw/config.yaml") == []
    assert tooltip_faults("예: 4g") == ["has no sentence"] and tooltip_faults("예: 4g", facts=True) == []
    in_brackets = ["has brackets", "does not end in the polite form"]
    assert tooltip_faults("횟수입니다. (0은 제한 없음)") == in_brackets
    assert tooltip_faults("횟수입니다. (0은 제한 없음)", facts=True) == in_brackets
    assert tooltip_faults("기다릴 시간(분)을 순서대로 입력합니다.") == ["has brackets"]
    assert tooltip_faults("모델을 배정합니다.\n저장 위치: C:\\Program Files (x86)\\adw", facts=True) == []  # no sentence
