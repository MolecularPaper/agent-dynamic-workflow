# 사용자 확인이 필요한 항목

응답 가능 시간대(`docs/ops/availability.yaml`)에 일괄 질의한다. 그 전까지는 아래 "현재 적용"대로 진행한다.

| # | 질문 | 현재 적용(권장안) | 상태 |
|---|---|---|---|
| 1 | Management 기본 모델을 `claude-opus-5`로 둘지, `claude-opus-5-5`(더 저렴하고 최신)나 `claude-fable-5-1`(최고 성능, 고가)로 둘지 | `claude-opus-5`. 설정 `models.management_model`로 변경할 수 있다. | 미확인 |
| 2 | 타사 모델(OpenAI, Gemini 등)의 `performance_score`를 누가 어떤 기준으로 정할지 | 기본 카탈로그에 넣지 않았다. `adw models sync` 후 운영자가 입력한다. | 미확인 |
| 3 | PR 대상이 GitHub가 아닌 경우(GitLab 등)의 지원 필요 여부 | GitHub만 지원한다. 그 외에는 push까지만 수행한다. | 미확인 |
| 4 | Worker 명령 실행에 컨테이너 격리가 필요한지 | 허용목록 방식으로 실행한다. 격리는 실행 환경에 맡긴다. | 미확인 |

## Claude Code 구독 사용의 이용 정책(2026-09-24 추가)
- 배경: 사용자 요청으로 `ClaudeCodeProvider`(구독 로그인 사용)를 구현했다.
- 확인 필요: Agent SDK 문서의 "Unless previously approved, Anthropic does not allow third party developers to offer claude.ai login or rate limits for their products"가 본인 구독으로 본인이 ADW를 실행하는 경우에도 적용되는지. 문서만으로는 판단할 수 없어 Anthropic 지원팀 확인을 권장한다.
