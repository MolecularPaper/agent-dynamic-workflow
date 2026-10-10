# 02. 메신저 통신 프로토콜

## 1. 원칙
- 메신저(Discord)는 **통신 계층이자 유일한 대화 원장**이다. 별도 DB나 이벤트 로그 파일을 두지 않는다.
- 에이전트 A의 턴 결과는 메시지로 게시된다. Runtime은 메신저에서 **수신한** 메시지로만 수신자 B의 핸들러를 실행한다. 자신이 게시한 webhook 메시지도 gateway 이벤트로 다시 수신된다.
- 구현: `src/adw/messaging/base.py`의 `Messenger` 포트(전송 계층이 런타임에 요구하는 사용자 명령 인터페이스 `CommandSink` 포함), 운영용 `discord_transport.py`, 테스트 더블 `memory_transport.py`. 생성은 `messaging/factory.py::build_messenger(cfg)`가 설정 `messenger.type`(`discord` | `memory`)에 따라 수행하며, CLI와 데스크톱 컨트롤러는 이 함수만 호출한다

## 2. 봉투(Envelope)
각 게시물은 사람이 읽는 머리글과 기계가 읽는 JSON 블록으로 구성된다(`envelope_codec.py`).

```
[engineering · Division → develop · Manager] WORK_ORDER `W1/develop`
calc.py 구현
```adw
{"v":1,"run":"r20260924-010000","id":"3f2a…","type":"WORK_ORDER","sender":"div:engineering",
 "to":"mgr:develop","work_item":"W1/develop","branch":"adw/r…/develop.w1/_dept",
 "summary":"calc.py 구현","payload":{…},"usage":{"model":"…","input_tokens":1234,"output_tokens":567,"usd":0.0123}}
```
```

| 필드 | 의미 |
|---|---|
| `run` | run 식별자(`rYYYYMMDD-HHMMSS-xxxx`; 시각 뒤의 4자리 16진수는 같은 초에 시작된 run을 구분한다. 2026-09-30 이전 run은 접미어가 없다). runs 포럼에서 이 형식이 아닌 스레드 이름은 run으로 취급하지 않는다 |
| `id` | 메시지 식별자(멱등성 키) |
| `type` | 메시지 유형(아래 표) |
| `sender`, `to` | 메신저 주소(01-organization 참조). `user`와 `log`는 처리기가 없는 수동 주소이다. |
| `reply_to` | 응답 대상 메시지 id |
| `work_item` | 계층형 작업 id: `W1` → `W1/develop` → `W1/develop/core` → `W1/develop/core/K1` |
| `branch` | 관련 git 브랜치 |
| `payload` | 유형별 구조화 데이터. 판정은 `payload.verdict`, 판정 범위는 `payload.scope`에 둔다. |
| `usage` | 해당 턴의 모델, 토큰, 비용. 비용 집계에 사용한다. |

- **크기 제한**
  - Discord 메시지 본문은 2,000자로 제한된다(출처 R17).
  - 초과하면 JSON을 `envelope.json` 첨부 파일로 보내고, 본문에는 요약만 둔다.
  - 코드 diff는 첨부하지 않고 브랜치와 커밋 SHA로만 참조한다.
- **판정 범위(`scope`)**
  - `work`(기본값)는 제출물(SUBMISSION)에 대한 판정이다. work item의 상태를 바꾼다.
  - `plan`, `proposal`, `org`는 계획서나 제안에 대한 판정이다. work item의 상태를 바꾸지 않는다(`domain/work.py`의 `is_state_event`).

## 3. 메시지 유형
| 유형 | 발신 → 수신 | 용도 |
|---|---|---|
| DIRECTIVE | user → director | 사용자 지시(`instruction`, `base_branch`: 작업용 브랜치를 만들 리비전(지정한 그대로, 예: `origin/feature`), `pr_base`: PR이 대상으로 삼을 브랜치 이름, `remote_url`: 시작 시점의 remote URL) |
| QUESTION / ANSWER | director ↔ user | 명확화 질문, 예산 승인 |
| ORG_ASSESS_REQUEST | director → hr | 조직 충분성 확인 요청 |
| ORG_PROPOSAL | hr → director | Department·Division 변경 제안 |
| ORG_ASSESSMENT | hr → director | 조직 확인 완료 통지 |
| DISPATCH_PLAN | director → log | Division 작업지시 DAG(후속 작업지시 포함) |
| WORK_ORDER | 상위 → 하위 | 작업지시(Division, Department, Team 단위) |
| DIVISION_PLAN | division → log | Department별 작업지시 계획 |
| PLAN_REQUEST / PLAN | manager ↔ planner | 계획 요청과 제출 |
| TEAM_PROPOSAL | manager → hr | Team 생성 계획 |
| TEAM_PLAN | leader → log | Worker 과제 분할 결과 |
| WORKER_PROPOSAL | leader → manager → hr | Worker 생성 계획 |
| TASK | leader → worker | Worker 과제(`kind`: work, conflict, sync) |
| SUBMISSION | 하위 → 상위 | 작업 결과 제출 |
| REVIEW | 상위 → 하위 | 판정(APPROVE, FEEDBACK, REJECT) |
| MERGE_NOTICE | 병합 수행자 → log | 병합 기록(source, target, commit) |
| ESCALATION | 검토자 → 상위 또는 user | 검토 한도 초과 보고 |
| STATUS | director → log | 현황 기록 |
| FINAL_REPORT | director → user | 최종 보고(PR URL 포함) |
| CANCEL / ERROR | user / runtime | 취소, 처리 오류 보고 |

## 4. 라우팅과 처리
- `Runtime.on_message()`는 `to` 주소별 mailbox(asyncio 큐)에 메시지를 넣는다.
  - 같은 에이전트의 메시지는 **직렬로** 처리하고, 서로 다른 에이전트는 **병렬로** 처리한다.
  - 직렬 처리 덕분에 "모든 하위 작업 승인 시 제출" 같은 집계 판단에서 경쟁 조건이 생기지 않는다.
- 처리가 끝나면 `Messenger.ack()`로 표시한다(Discord에서는 ✅ 반응). ack되지 않은 메시지는 재개 시 다시 처리한다(06-recovery).
- 처리 중 예외가 발생하면 `ERROR` 메시지를 사용자에게 게시하고 ack한다. 무한 재시도를 방지하기 위함이다. 예외: LLM 프로바이더의 일시 오류(429·5xx)가 재시도 횟수를 넘겨 실패한 경우(`payload.retryable: true`)에는 ack하지 않고 남겨 두어, 프로바이더가 회복된 뒤 `/adw resume`이 그 턴을 다시 처리한다(재개는 수동이므로 무한 루프가 되지 않는다). run이 취소된 뒤에 끝난 핸들러의 실패는 취소의 결과이므로 ERROR를 게시하지 않는다.

## 5. Discord 채널 구조(`resolve_destination`)
| 대상 | 채널 | 스레드 |
|---|---|---|
| HR ↔ Director, work item 없음 | `#adw-org` | `<run> · org` |
| work item 없음 또는 Division 단위(`W1`) | `adw-runs` 포럼 | 게시글 `<run>` |
| Department 이하(`W1/<dept>/…`) | `#adw-dept-<dept>` | `<run> · W1/<dept>` |

- 명령: `#adw-control`의 slash command로 `/adw run base instruction`, `/adw answer text [run] [budget_usd]`, `/adw cancel run`, `/adw status [run]`, `/adw resume run`을 받는다(인자는 이름으로 지정한다). slash command에는 privileged intent가 필요 없다(출처 R5).
- 화자 표시: 채널 webhook의 `username`/`avatar_url` 오버라이드로 에이전트별 이름을 표시한다(출처 R4). 에이전트가 동적으로 생성되므로 에이전트마다 봇 계정을 만들 수 없기 때문이다.
- 본문 읽기: webhook 메시지와 사용자 메시지의 본문을 읽기 위해 MESSAGE_CONTENT privileged intent를 켠다(출처 R5, R6). 사용자 수가 10,000명 미만인 앱은 Developer Portal에서 켤 수 있다(출처 R5).
- Discord 스레드는 중첩할 수 없다. 따라서 Team과 Worker의 대화는 Department 스레드 안에서 `to` 주소로 구분한다.

## 6. 레이트리밋
- Discord는 봇당 전역 50 req/s, webhook당 약 30건/분의 한도가 있다(출처 R3, R4).
- `RateLimiter`(`ratelimit.py`)는 전역 버킷(45/s)과 webhook별 버킷(0.5/s, burst 5)을 적용한다. 429 응답의 `retry_after`는 discord.py가 처리한다.
- 메시지를 합치지 않는다. 각 메시지가 프로토콜 단위이기 때문이다.
- 이 한도가 처리량의 상한이 된다. Department별 채널마다 webhook이 따로 있으므로 병렬도가 늘어난다.
