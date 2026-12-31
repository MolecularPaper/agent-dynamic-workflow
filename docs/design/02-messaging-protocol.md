# 02. 메신저 통신 프로토콜

## 1. 원칙

- 메신저는 통신 계층이자 유일한 대화 이력이다.
  별도 DB를 두지 않는다.
  Discord에서는 서버의 메시지 이력이, `messenger.type: file`에서는 run별 JSONL 이력 파일(7절)이 그 이력이다.
- 에이전트 A의 턴 결과는 메시지로 게시된다.
  Runtime은 메신저에서 수신한 메시지로만 수신자 B의 핸들러를 실행한다.
  자신이 게시한 webhook 메시지도 gateway 이벤트로 다시 수신된다.
- 구현: `src/messaging/base.py`의 `Messenger` 포트(전송 계층이 런타임에 요구하는 사용자 명령 인터페이스 `CommandSink` 포함), 운영용 `discord_transport.py`, 메시지 이력 파일 `file_transport.py`(무인 운영·컨테이너용, 7절), 테스트 더블 `memory_transport.py`.
  생성은 `messaging/factory.py::build_messenger(cfg, project_root=...)`가 설정 `messenger.type`(`discord` | `memory` | `file`)에 따라 수행하며, 데스크톱 컨트롤러는 이 함수만 호출한다.

## 2. 봉투(Envelope)

각 게시물은 사람이 읽는 머리글과 기계가 읽는 JSON 블록으로 구성된다(`envelope_codec.py`).

````text
[engineering · Division → develop · Manager] WORK_ORDER `W1/develop`
calc.py 구현
```adw
{"v":1,"run":"r20260924-010000","id":"3f2a…","type":"WORK_ORDER","sender":"div:engineering",
 "to":"mgr:develop","work_item":"W1/develop","branch":"adw/r…/develop.w1/_dept",
 "summary":"calc.py 구현","payload":{…},"usage":{"model":"…","input_tokens":1234,"output_tokens":567,"usd":0.0123,"subscription_usd":0.0}}
```
````

| 필드 | 의미 |
|---|---|
| `run` | run 식별자이다(`rYYYYMMDD-HHMMSS-xxxx`; 시각 뒤의 4자리 16진수는 같은 초에 시작된 run을 구분한다. 2026-09-30 이전 run은 접미어가 없다). runs 포럼에서 이 형식이 아닌 스레드 이름은 run으로 취급하지 않는다. |
| `id` | 메시지 식별자(멱등성 키)이다. |
| `type` | 메시지 유형이다(아래 표). |
| `sender`, `to` | 메신저 주소이다(01 문서 참조). `user`와 `log`는 처리기가 없는 수동 주소이다. |
| `reply_to` | 응답 대상 메시지 ID이다. |
| `work_item` | 계층형 작업 ID이다(`W1` → `W1/develop` → `W1/develop/core` → `W1/develop/core/K1`). |
| `branch` | 관련 git 브랜치이다. |
| `payload` | 유형별 구조화 데이터이다. 판정은 `payload.verdict`, 판정 범위는 `payload.scope`에 둔다. |
| `usage` | 해당 턴의 모델, 토큰, 비용(`usd`)이다. 비용 집계에 사용한다. `subscription_usd`는 `usd` 가운데 구독 로그인으로 사용한 금액이며 run 예산에 집계하지 않는다(07 문서 2절). |

- 크기 제한
  - Discord 메시지 본문은 2,000자로 제한된다(출처: [Discord Message 문서](https://discord.com/developers/docs/resources/message)).
  - 초과하면 JSON을 `envelope.json` 첨부 파일로 보내고, 본문에는 요약만 둔다.
  - 코드 diff는 첨부하지 않고 브랜치와 커밋 SHA로만 참조한다.
- 판정 범위(`scope`)
  - `work`(기본값)는 제출물(`SUBMISSION`)에 대한 판정이다.
    work item의 상태를 바꾼다.
  - `plan`, `proposal`, `org`는 계획서나 제안에 대한 판정이다.
    work item의 상태를 바꾸지 않는다(`domain/work.py`의 `is_state_event`).

## 3. 메시지 유형

| 유형 | 발신 → 수신 | 용도 |
|---|---|---|
| `DIRECTIVE` | user → director | 사용자 지시(`instruction`, `base_branch`: 작업용 브랜치를 만들 리비전(지정한 그대로, 예: `origin/feature`), `pr_base`: PR이 대상으로 삼을 브랜치 이름, `remote_url`: 시작 시점의 remote URL) |
| `QUESTION` / `ANSWER` | director ↔ user | 명확화 질문, 예산 승인 |
| `ORG_ASSESS_REQUEST` | director → hr | 조직 충분성 확인 요청 |
| `ORG_PROPOSAL` | hr → director | Department·Division 변경 제안 |
| `ORG_ASSESSMENT` | hr → director | 조직 확인 완료 통지 |
| `DISPATCH_PLAN` | director → log | Division 작업지시 DAG(후속 작업지시 포함, 첫 계획은 최종 검증 명령(`check_commands`)을 함께 기록하고 검증 실패의 수정 지시는 `kind: check_fix`로 표시, 03 문서 7절) |
| `WORK_ORDER` | 상위 → 하위 | 작업지시(Division, Department, Team 단위) |
| `DIVISION_PLAN` | division → log | Department별 작업지시 계획 |
| `PLAN_REQUEST` / `PLAN` | manager ↔ planner | 계획 요청과 제출 |
| `TEAM_PROPOSAL` | manager → hr | Team 생성 계획 |
| `TEAM_PLAN` | leader → log | Worker 과제 분할 결과 |
| `WORKER_PROPOSAL` | leader → manager → hr | Worker 생성 계획 |
| `TASK` | leader → worker | Worker 과제(`kind`: work, conflict, sync) |
| `SUBMISSION` | 하위 → 상위 | 작업 결과 제출 |
| `REVIEW` | 상위 → 하위 | 판정(`APPROVE`, `FEEDBACK`, `REJECT`) |
| `MERGE_NOTICE` | 병합 수행자 → log | 병합 기록(source, target, commit) |
| `ESCALATION` | 검토자 → 상위 또는 user | 검토 한도 초과 보고 |
| `STATUS` | director → log | 현황 기록 |
| `FINAL_REPORT` | director → user | 최종 보고(PR URL 포함) |
| `CANCEL` / `ERROR` | user / runtime | 취소, 처리 오류 보고 |

## 4. 라우팅과 처리

- `Runtime.on_message()`는 `to` 주소별 메일박스(asyncio 큐)에 메시지를 추가한다.
  - 같은 에이전트의 메시지는 직렬로 처리하고, 서로 다른 에이전트는 병렬로 처리한다.
  - 직렬 처리 덕분에 "모든 하위 작업 승인 시 제출" 같은 집계 판단에서 경쟁 조건이 생기지 않는다.
- 처리가 끝나면 `Messenger.ack()`로 표시한다(Discord에서는 ✅ 반응).
  ack되지 않은 메시지는 재개 시 다시 처리한다(06 문서).
- 처리 중 예외가 발생하면 `ERROR` 메시지를 사용자에게 게시하고, 실패한 메시지는 ack하지 않는다.
  다시 시도할지, 다른 모델로 옮길지, 배달 실패로 남길지는 실패 정책이 원인에 따라 정한다(06 문서 6절).
  LLM 프로바이더의 일시 오류(429·5xx)가 재시도 횟수를 넘겨 실패한 경우(`payload.retryable: true`)에는 그 프로바이더를 `workflow.retry_backoff_minutes`의 n번째 값(회차마다 증가, 마지막 값 반복)만큼 쿨다운한 뒤 보류된 메시지를 자동으로 다시 전달한다(`STATUS(kind=retry)`로 기록, 06 문서 3절).
  목록이 비어 있으면 `/adw resume`까지 기다린다.
  쿨다운은 그 프로바이더의 에이전트에만 걸리고 다른 프로바이더의 메일박스는 계속 처리된다.
  run이 취소된 뒤에 끝난 핸들러의 실패는 취소의 결과이므로 `ERROR`를 게시하지 않는다.

## 5. Discord 채널 구조(`resolve_destination`)

채널은 프로젝트마다 하나씩 두는 카테고리 안에 만든다(사용자 결정, 2026-12-22).
카테고리 이름은 `messenger.discord.category`이며, 비어 있으면 프로젝트 이름(`project`)을 사용한다(`AdwConfig.discord_category`).
런타임을 시작할 때 그 이름의 카테고리를 찾고, 없으면 만든다(`DiscordMessenger._own_category`).

| 대상 | 채널 | 스레드 |
|---|---|---|
| HR ↔ Director, work item 없음 | `#adw-org` | `<run> · org` |
| work item 없음 또는 Division 단위(`W1`) | `adw-runs` 포럼 | 게시글 `<run>` |
| Department 이하(`W1/<dept>/…`) | `#adw-dept-<dept>` | `<run> · W1/<dept>` |

- 프로젝트 구분: 한 서버에서 여러 프로젝트를 같은 봇으로 실행하면 각 프로세스는 자기 프로젝트의 카테고리만 사용한다.
  채널은 카테고리 안에서만 조회하고 생성한다(`_channel`).
  카테고리 밖의 채널과 스레드에 게시된 메시지는 읽지 않고, 카테고리 밖에서 입력된 slash command는 실행하지 않는다(`_in_category`, `_CategoryCommandTree`).
  스레드는 부모 채널이 속한 카테고리로 판정한다.
  채널의 `parent_id`는 카테고리의 ID이고, 스레드의 `parent_id`는 스레드를 만든 채널의 ID다(출처: [Discord Channel 문서](https://docs.discord.com/developers/resources/channel), 2026-12-21 확인).
  봉투의 형식은 변경하지 않았으며, 봉투에 프로젝트 식별자를 두지 않는다.
- 명령: 프로젝트 카테고리 안의 채널과 스레드에서 입력한 slash command `/adw run base instruction`, `/adw answer text [run] [budget_usd]`, `/adw cancel run`, `/adw status [run]`, `/adw resume run`을 받는다(인자는 이름으로 지정한다).
  `/adw status`의 답장은 진행도 요약과 상태 문서로 구성된다.
  두 내용의 합이 1,990자를 초과하면 각각 하나의 메시지로 나누어 보내고, 메시지마다 1,990자까지만 보낸다.
  에이전트가 작성한 제목이 답장에 포함되므로 답장의 멘션은 알림을 보내지 않도록 설정한다(`allowed_mentions`).
  명령을 입력할 채널로 `#adw-control`을 카테고리에 만든다.
  slash command에는 privileged intent가 필요 없다(출처: [Discord Message Content Privileged Intent FAQ](https://support-dev.discord.com/hc/en-us/articles/4404772028055)).
- 프로그램 알림: `Messenger.notify`는 프로그램이 운영자에게 알리는 글을 게시한다.
  이 글은 봉투가 아니다.
  에이전트에게 전달되지 않고 run의 메시지 이력에 기록되지 않는다.
  Discord에서는 `DiscordMessenger.notify`가 프로젝트 카테고리의 `#adw-control` 채널(`messenger.discord.control_channel`)에 채널 webhook으로 게시한다.
  webhook으로 게시하므로 봇에 채널의 메시지 보내기 권한을 추가할 필요가 없다.
  봇은 이미 Manage Webhooks 권한을 사용한다(09 문서 2절).
  발신자 이름은 `ADW`이고, 글은 1,990자까지만 보내며, 멘션은 알림을 보내지 않도록 설정한다(`allowed_mentions`).
  런타임은 봉투로 해석되지 않는 글을 무시하므로(`_ingest`), 자신이 게시한 이 글을 수신해도 처리하지 않는다.
  `file` 메신저와 `memory` 메신저에는 운영자가 명령을 입력하는 자리가 없으므로 `notify`가 아무것도 게시하지 않는다.
  이 알림을 사용하는 기능은 프로그램 업데이트의 시작과 결과 알림이다(09 문서 8절의 '프로그램 업데이트')(사용자 요청, 2026-12-31).
  검증: `tests/unit/test_messaging.py`의 `test_a_notice_of_the_program_is_posted_in_the_control_channel`이 Discord를 대신하는 객체로 게시 내용을 확인한다.
  실제 Discord 서버에서는 게시를 확인하지 않았다.
- 화자 표시: 채널 webhook의 `username`/`avatar_url` 오버라이드로 에이전트별 이름을 표시한다(출처: 비공식 자료 [discord-webhook.com](https://discord-webhook.com/en/blog/discord-webhook-username-avatar/)).
  에이전트가 동적으로 생성되므로 에이전트마다 봇 계정을 만들 수 없기 때문이다.
- 본문 읽기: webhook 메시지와 사용자 메시지의 본문을 읽기 위해 MESSAGE_CONTENT privileged intent를 켠다(출처: [Discord Message Content Privileged Intent FAQ](https://support-dev.discord.com/hc/en-us/articles/4404772028055), [discord.py Intents 문서](https://discordpy.readthedocs.io/en/latest/intents.html)).
  사용자 수가 10,000명 미만인 앱은 Developer Portal에서 켤 수 있다(출처: [Discord Message Content Privileged Intent FAQ](https://support-dev.discord.com/hc/en-us/articles/4404772028055)).
- Discord 스레드는 중첩할 수 없다.
  따라서 Team과 Worker의 대화는 Department 스레드 안에서 `to` 주소로 구분한다.
- 이 절과 6절에 인용한 Discord 문서의 내용은 문서를 작성할 때 원문을 직접 조회하지 못하여 웹 검색 결과로 확인했다.

## 6. 레이트리밋

- Discord는 봇당 전역 50 req/s, webhook당 약 30건/분의 한도가 있다(출처: [Discord Rate Limits 문서](https://discord.com/developers/docs/topics/rate-limits), 비공식 자료 [discord-webhook.com](https://discord-webhook.com/en/blog/discord-webhook-username-avatar/)).
- `RateLimiter`(`ratelimit.py`)는 전역 버킷(45/s)과 webhook별 버킷(0.5/s, burst 5)을 적용한다.
  429 응답의 `retry_after`는 discord.py가 처리한다.
- 메시지를 합치지 않는다.
  각 메시지가 프로토콜 단위이기 때문이다.
- 이 한도가 처리량의 상한이 된다.
  Department별 채널마다 webhook이 따로 있으므로 병렬도가 늘어난다.

## 7. 메시지 이력 파일(`messenger.type: file`, `src/messaging/file_transport.py`)

- Discord 없이 운영하는 무인 환경(서버·컨테이너)용 전송 계층이다.
  의미는 `memory` 전송과 같되(게시는 비동기로 되돌아오고 ack는 메시지에 기록), 모든 게시와 ack를 `<ledger_dir>/<run>.jsonl`에 먼저 추가한 뒤 메모리에 반영한다.
  재시작한 프로세스는 이 파일로 run 이력을 재구성한다(`load_run`·`history`·`list_runs`).
  `ledger_dir`의 기본값은 `$ADW_HOME/ledger/<프로젝트>`이다(`messenger.file.dir`).
- 레코드(한 줄에 JSON 객체 하나, UTF-8):

```text
{"v": 1, "k": "msg", "seq": 7, "ts": "2026-10-16T09:00:00+00:00", "env": {<Envelope>}}
{"v": 1, "k": "ack", "ts": "2026-10-16T09:00:05+00:00", "env_id": "<봉투 id>"}
```

- 파일은 다시 쓰지 않는다(append-only).
  ack는 별도 레코드이며, `message_id`는 파일 안 `msg` 레코드의 순번(`seq`)이라 재시작 후에도 같다.
  다음 순번은 파일에서 본 가장 큰 `seq` + 1이다(손상되어 건너뛴 줄의 순번을 다시 쓰지 않는다).
  레코드마다 flush와 fsync를 수행한다(`messenger.file.fsync`, 기본 true).
- 손상 처리: 마지막 줄이 불완전하면(기록 도중 중단) 경고 후 그 줄을 잘라내고 파일을 마지막 완전한 레코드까지 되돌린다.
  중간의 손상된 줄과 모르는 `k`는 경고 후 건너뛴다.
  run ID는 대시보드와 같은 형식(`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`)만 파일 이름으로 받아 경로 탈출을 막는다.
- 프로세스 하나: 서빙 프로세스(에이전트 실행 방식의 데스크톱 프로그램)는 `<ledger_dir>/.lock`에 배타적 advisory lock(`fcntl`)을 건다.
  두 번째 서빙 프로세스는 `SetupError`로 기동을 거부한다.
  관찰 전용 프로세스(관찰 전용 방식의 데스크톱 프로그램)는 이력 파일을 읽을 수 있지만, Discord와 달리 게이트웨이 에코가 없어 그 프로세스의 게시가 서빙 런타임에 닿지 않으므로 서빙 프로세스가 살아 있는 동안 `post`는 거부된다(서빙 프로세스가 없으면 이력 파일에 직접 기록된다).
  손상 파일의 복구(절단)는 락을 쥔 프로세스가 수행하고, 서빙 프로세스가 없을 때 게시하는 관찰 전용 프로세스도 자기가 유일한 기록자이므로 추가 직전에 수행한다(끊긴 꼬리 뒤에 이어 쓰면 두 줄이 한 줄로 합쳐져 읽을 수 없게 된다).
  그 옆의 독자가 보는 부분 꼬리는 진행 중인 기록일 수 있으므로 메모리에서만 버리고, 파일이 커지면 run을 다시 읽어 서빙 프로세스의 게시·ack를 반영한다(게이트웨이 에코가 없기 때문).
  레코드는 `O_APPEND` 디스크립터에 한 번의 `write`로 쓴다.
  락은 메모리를 신뢰할 수 있는 경계다: 서빙 프로세스가 락을 놓았다가(데스크톱의 정지) 다시 쥐면(시작) run 캐시를 모두 버리고 파일을 다시 읽으므로, 그 사이 다른 프로세스가 추가한 레코드나 미러에서 복원된 파일이 반영된다.
  `fcntl`이 없는 Windows에서는 락이 없다.
- 디스크가 사라질 수 있는 기기에서는 `messenger.file.mirror`로 이력 디렉터리와 `adw/*` 브랜치를 원격 저장소에 미러링한다(06 문서 5절).
- run 삭제: 운영자가 대시보드에서 run을 삭제하면 `FileMessenger.delete_run`이 그 run의 이력 파일을 삭제한다(09 문서 7절).
  파일의 레코드를 수정하거나 일부만 삭제하는 동작은 없다.
  다른 프로세스가 이력 디렉터리를 서비스 중이면 삭제를 거부한다.
- 검증: `tests/unit/test_file_messenger.py`, `tests/integration/test_unattended.py`.
