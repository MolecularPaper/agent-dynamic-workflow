from __future__ import annotations

from tests.wording import tooltip_faults


def test_the_tooltip_rule_accepts_one_polite_sentence_only():
    """One sentence, in the polite form, short. A dot inside a file name does not end a sentence, and with
    ``facts`` the lines that are no sentence do not count."""
    assert tooltip_faults("비우면 프로젝트 폴더의 .adw/models.yaml을 사용합니다.") == []
    assert tooltip_faults("값이 없으므로 값을 입력하고 저장을 누르세요.") == []
    assert tooltip_faults("값이 없습니다. 값을 입력하고 저장을 누르세요.") == ["is not one sentence"]
    assert tooltip_faults("화면에 표시하는 이름이다.") == ["does not end in the polite form"]
    assert tooltip_faults("") == ["is not one sentence", "does not end in the polite form"]
    assert tooltip_faults("가" * 118 + "니다.") == ["is longer than 120 characters"]
    saved = "변경한 값을 설정 파일에 저장합니다.\n저장 위치: /home/user/project/.adw/config.yaml"
    assert tooltip_faults(saved) == ["does not end in the polite form"] and tooltip_faults(saved, facts=True) == []
    assert tooltip_faults("주소 director\n모델 claude-opus-5-5 · 점수 100", facts=True) == []
    assert tooltip_faults("모델을 배정합니다.\n결과는 저장하지 않습니다.", facts=True) == ["is not one sentence"]
