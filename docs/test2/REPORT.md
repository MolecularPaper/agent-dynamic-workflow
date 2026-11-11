# ADW 2차 테스트 결과 보고 — 자동화 건설 시뮬레이션 게임 2주 무인 운영

작성: 2026-11-11. 계획은 `docs/test2/PLAN.md`(2026-10-17), 마일스톤 정의는 `scripts/test2/milestones.yaml`. 창 기간은 `watchdog/state.json`의 `started_at` 2026-10-23T13:50:34Z부터 14일, 즉 **2026-11-06T13:50:34Z**까지다. 이 문서의 수치는 아래 "자료 위치"의 원 자료(원장 JSONL, 트레이스 JSONL, watchdog 기록, git)와 `scripts/test2/collect.py` 집계(`docs/test2/report/`)에서 나왔고, 각 항목에 출처를 적었다. 집계와 원 자료의 대조(샘플 10건)는 5.5절에 있다.

## 0. 요약

- 2주 창 동안 마일스톤 6개 중 **M1(핵심 루프·CI)만 병합**되었고(PR #2, 2026-11-03 09:04Z), **M2(생산 체인·저장/불러오기)는 run 브랜치에서 기능 구현과 검증이 끝났으나 Director 승인 절차가 끝나지 않아 PR이 열리지 않은 상태**로 창이 종료되었다. M3~M6은 시작되지 않았다.
- 창 336시간 중 런타임이 실제로 메시지를 처리한 시간은 **약 77시간(23%)** 이다. Claude 사용 한도(usage_limit) 정지가 105.5시간, 운영 세션·VM 정지에 따른 공백(2026-10-25 23:55Z~11-03 08:59Z)이 201시간이다. 즉 손실의 대부분은 ADW 결함이 아니라 **구독 한도와 운영 환경(세션 VM 일시정지, GitHub Actions 결제 차단)** 에서 왔다.
- 다중 프로바이더 운영은 첫 17시간 안에 실패했다. OpenAI(잔액 0, 429), xAI(크레딧 0, 403), Gemini(무료 등급 한도 429)가 순차로 run을 정지시켰고, 운영자 개입 6회로 2026-10-24 06:14Z부터 **전 계층 Claude 단일 프로바이더**로 운영했다. 이 과정에서 런타임의 오류 분류·재시도·대체 배정 결함(관찰 #1~#8)이 드러났다.
- 런타임 결함으로 분류한 관찰은 21건, 운영자 개입은 16회다. 가장 큰 영향을 준 결함은 ① 비일시 오류 시 메시지를 ack하여 **유실**(관찰 #4·#7·#9, M2 run에서 4건을 운영자가 원장 재추가로 복구) ② 검토 한도 도달 시 **"열린 이슈가 있는 승인"으로 상위에 전달되는 자동 수락**(277회, 관찰 #15·#18) ③ **병렬 워커의 같은 파일 수정으로 반복되는 병합 충돌 재작업**(M1 run TASK의 27%, M2 run의 18%, 관찰 #12)이다.
- 비용: 집계상 1,125 USD이나 이 중 1,124.9 USD는 Claude Code 구독(Max 플랜) 사용량의 **단가 환산 추정치**이고, 실제 API 과금은 Gemini 0.45 USD다(`summary.json`, `watchdog/summary-*.json`의 `api_spend_usd`).
- 비밀값 유출 스캔(원장·트레이스·저장소·운영 기록)은 0건이다.

| 항목 | 값 | 출처 |
|---|---|---|
| run 수 / finished / cancelled / in_progress | 13 / 2 / 10 / 1 | `report/runs.csv` |
| 원장 메시지(창 안) | 9,219건(전체 9,342) | 원장 JSONL 집계 |
| LLM 턴 | 5,138(anthropic 5,091, gemini 36, openai 10, xai 1) | `report/summary.json` |
| 명목 비용 / 실제 API 과금 | 1,125.37 USD / 0.4486 USD | `summary.json`, `summary-20261106.json` |
| 병합된 마일스톤 PR | M1: PR #2(+ 수정 PR #3, 문서 PR #4) | 게임 저장소 main |
| 런타임 재기동 | 22회 | `watchdog/state.json` `restarts` |
| 운영자 tick 실행 / 예정 | 81 / 336 | `watchdog/OPSLOG.md`, cron `12 * * * *` |
| 운영자 개입 / 결함 관찰 | 16회 / 21건 | 7절, 6절 |
| usage_limit 정지 | 24회(합집합) 105.5시간 | `report/pauses.csv` |
| 예산 질문(자동 승인) | 30건 | `report/questions.csv` |
| ERROR 메시지 | 49건(그중 M2 run 4건, 전부 복구) | `report/errors.csv` |

## 1. 개요

### 1.1 목적
에이전트 조직이 실제 GitHub 저장소 `MolecularPaper/adw-autofactory`에서 pygame 2D 자동화 건설 시뮬레이션 게임을 2주 동안 무인으로 만들고, 운영자는 1시간마다 `scripts/test2/watchdog.py`로 상태 확인·예산 승인·PR 병합·다음 마일스톤 투입을 자동화한다(`docs/test2/PLAN.md` 1절). 검증 포인트 7개는 5절에서 하나씩 다룬다.

### 1.2 환경
- ADW: `agent-dynamic-workflow` main(테스트 시작 시점 fd5c5fb 이전, 테스트 중 PR #12·#13 병합). 메신저 `file`(원장 JSONL) + 원장 미러(`adw/ledger` 브랜치), `workflow.auto_resume`, 프로바이더별 정지, 트레이스.
- 프로바이더: Claude(Claude Code 구독 로그인, Max 플랜), OpenAI·Gemini·xAI(API 키). 사용자 확인 사항(2026-10-23): OpenAI는 키는 있으나 잔액 충전 불가, Gemini·xAI는 무료 사용량만 있음. 모델 배치 전략은 A(`balanced` 유지, "테스트이므로 결함이 있을 경우 드러나야 한다").
- 게임 저장소 설정: `.adw/config.yaml` `workflow.budget_usd: 60`, `max_agent_turns: 120`(개입 #8로 40→120), `max_feedback_rounds` 기본 3(`src/adw/config.py:72`).
- 운영 호스트: Claude Code 클라우드 세션 VM. 유휴 시 몇 분 안에 일시정지되고 재개 시 재부팅된다. 운영자 세션은 런타임과 같은 Max 플랜 한도를 공유한다.
- 외부 제약: GitHub Actions가 계정 결제 실패로 2026-10-23 15:55Z부터 11-03 08:57Z까지 job을 시작하지 않았다(PR #12 댓글, `OPSLOG.md` 10-23 15:55Z). 이 기간 M1 PR의 CI 게이트가 동작하지 않았다.

### 1.3 자료 위치
| 자료 | 위치 |
|---|---|
| 게임(M1 병합 결과) | `MolecularPaper/adw-autofactory` `main`(9d0f5984) |
| M2 미완성 결과 | 같은 저장소 `adw/r20261103-202752-e503/_base`(8ce0c01b) 및 하위 브랜치 476개 |
| 메시지 원장(run 13개) | 같은 저장소 `adw/ledger` 브랜치(마지막 동기화 2026-11-06 07:43:43Z) |
| 운영 기록(일지·상태·요약·트레이스·런타임 로그) | 같은 저장소 `ops/watchdog` 브랜치(23216df4, 파일 171개): `watchdog/OPSLOG.md`, `watchdog/state.json`, `watchdog/summary-YYYYMMDD.json`, `traces/<run>/<agent>.jsonl`, `logs/adw-autofactory.log`, `logs/serve.out` |
| 집계 CSV | 이 저장소 `docs/test2/report/`(runs·agents·pauses·questions·errors·escalations·work_items·summary). `submissions.csv`(0.97 MB)·`commands.csv`(3.7 MB)·`git-log.txt`(0.63 MB)는 용량 때문에 넣지 않았고 아래 명령으로 재생성한다 |
| 테스트 중 ADW 수정 | 이 저장소 PR #12(운영 스크립트 결함, 리뷰 13라운드), PR #13(watchdog 재기동 대기, 2라운드) |

집계 재생성:
```bash
uv run --frozen python scripts/test2/collect.py --ledger ~/.adw/ledger/adw-autofactory \
  --traces ~/.adw/traces/adw-autofactory --repo ~/adw-test2/adw-autofactory \
  --watchdog ~/adw-test2/watchdog --out report
```
(원장은 `adw/ledger`, 트레이스·watchdog 기록은 `ops/watchdog` 브랜치에서 내려받아 같은 디렉터리 구조로 두면 된다.)

## 2. 타임라인

시각은 모두 UTC. 출처는 `watchdog/OPSLOG.md`의 tick 줄과 원장 타임스탬프다.

| 일시 | 사건 |
|---|---|
| 10-23 13:11 | M1 첫 run `r…1422`. 운영 clone 체크아웃 불일치(3775a0b, 카탈로그 없음)로 전원 Claude 배정 → 13:29 취소(**개입 #1**, 운영 스크립트 결함 → PR #12) |
| 10-23 13:32~13:36 | M1 재투입 `r…cdd0`. 13:36 세션 VM 재생성으로 `~/adw-test2`·`~/.adw`·venv 유실. 미러 첫 동기화 전이라 run 유실(`state.json` `lost_runs`) |
| 10-23 13:50 | 환경 재구축 후 M1 재투입 `r…6da9`. **창 시작.** 13:52 `pln:develop`(gpt-5.4-nano) 429 insufficient_quota → openai 재시도 정지(관찰 #1) |
| 10-23 18:17 | 3 tick 무진행 → **개입 #2**: run 취소, openai 비활성화(`api_key_env`를 빈 변수로, 관찰 #3), 재기동, `r…5509` 투입. 18:23 `mgr:develop`(grok-4.7) 403 → PLAN 메시지 ack·유실(관찰 #4) |
| 10-23 21:13 | **개입 #3**: xai 제거, `r…1b97`. 21:18 gemini-4-argon 429(무료 등급 한도 0, retryDelay 9.7h 무시, 관찰 #5) |
| 10-24 00:13 | **개입 #4**: gemini-4-argon 카탈로그 제거, `r…642b`. 취소된 run의 정지를 새 run이 상속(관찰 #6). 첫 팀 계층 진행, 40턴 한도 미제출 TASK 2건으로 00:50 제자리 정지(관찰 #7), flash-lite `list_files` 35/39 루프(관찰 #8) |
| 10-24 03:13 | **개입 #5**: flash-lite 제거, `r…79b8`. gemini-3.8-flash 502×12 후 일일 한도 429 |
| 10-24 06:13 | **개입 #6**: gemini 비활성화. 이후 전 계층 Claude. `r…bdd7` 4팀 병렬 진행, 14.8→21.5 USD |
| 10-24 07:12~07:23 | 세션 worker 재시작으로 CLI 하위 프로세스 SIGTERM(143)·인증 오류 → 런타임 ack(관찰 #9) → **개입 #7** 재투입 `r…6d81` |
| 10-24 07:49 | max_turns(40) 종결 2건으로 정지(관찰 #7 재발) → **개입 #8**: `max_agent_turns` 120(12bf6b5) → `r…4e34`(M1 본 run) |
| 10-24 07:50 ~ 10-25 01:56 | M1 run `r…4e34`. W1 develop 20:25 승인(검토 한도), W3 문서 20:49, W4 테스트 수정 01:38(검토 한도), W2 QA 01:55(검토 한도). FINAL_REPORT가 "pytest exit 1, CI 기준 미충족"을 자진 보고하며 PR #2 생성. usage_limit 정지 4회 |
| 10-25 02:01 ~ 12:41 | **개입 #9**: 수정 run `r…3c6b`(PR #2 브랜치 기준). finished, PR #3. 운영자가 로컬에서 ruff·pytest(725 passed)·headless 확인 후 12:44 병합(CI는 결제 차단으로 미실행) |
| 10-25 12:45 | 원장 미러 `push --force refs/heads/adw/*`가 운영자 병합 318a589를 278fa72로 되돌림(관찰 #16) → 수동 복구 |
| 10-25 12:55 | **개입 #10**: 문서 정리 run `r…3946`(W3/qa가 QA 문서 4건을 삭제한 것의 복원, 관찰 #15) |
| 10-25 23:54 | anthropic usage_limit(재개 10-27 21:00, 45시간). 그 뒤 세션 VM 정지로 11-03 08:57까지 tick 미실행(trigger 미전달). **공백 201시간** |
| 11-03 08:57 | 사용자 요청으로 재개. 결제 차단 해제 확인 → PR #2 CI 16/16 성공 → 09:04 **M1 병합**(b3b4809) → M2 `r…32d8` 투입. PR #12 CI 재실행·리뷰 9~13라운드 → 19:45 병합(fd5c5fb) |
| 11-03 20:09~20:31 | **개입 #11**: 문서 정리 run 취소(141.8 USD, 승인 결과는 운영자 PR #4로 병합). **개입 #12**: `r…32d8` 취소(max_turns 종결 task 영구 대기, 관찰 #7) → `r…e503` 재투입 |
| 11-04 | M2 run: W1 3팀 병렬 → 부문 REJECT 2회(설계 불일치, 관찰 #17) → 검토 한도 자동 수락으로 상위 전파(관찰 #15·#18). usage_limit 5회. "승인되었으나 팀 브랜치와 충돌" 재작업 26건 누적(관찰 #12) |
| 11-05 01:15 | 재부팅 직후 2단계 재기동 중 `Control request timeout: initialize` → Director REVIEW ack·유실(관찰 #9, 새 오류 유형) → **개입 #13** 원장 재추가로 복구(취소 없음) |
| 11-05 02:04 | Director **W1 승인**(검토 한도, 4 feedback). 06:39 W2 승인 + W3·W6·W7 동시 발행(W6/W7 중복, 관찰 #19). 07:37 W3 승인 |
| 11-05 07:11, 11:16, 22:19 | max_turns·initialize 시간 초과로 REVIEW·SUBMISSION·TASK 유실 3건 → **개입 #14·#15·#16**(다음 재기동 전 원장 재추가) 전부 복구 |
| 11-05 11:22 ~ 12:24 | PR #13(2단계 재기동 원인 수정) 생성·리뷰 2라운드·병합(6a12e28) |
| 11-06 02:57 / 03:43 | Director **W6 승인**, **W4 승인**. W5(QA 재검증)·W9(README 불일치) 발행 |
| 11-06 07:42 | anthropic usage_limit(재개 11-10 21:00, 4일 13시간). 이후 창 종료까지 정지(관찰 #21) |
| 11-06 13:50 | **창 종료.** 11-10 21:13 tick #82에서 종료 확인·기록·scheduled task 비활성화 |

## 3. 가동 시간 분석

| 구분 | 시간 | 비율 | 산출 방법 |
|---|---|---|---|
| 창 전체 | 336.0 h | 100% | `started_at` + 14일 |
| 런타임 활동(메시지 간격 30분 이내 구간의 합집합) | 76.6 h | 22.8% | 원장 9,219건 타임스탬프 |
| usage_limit 정지(합집합, 창 안으로 절단) | 105.5 h | 31.4% | STATUS `usage_limit` 24회의 `resumes_at` |
| 10-25 23:55 ~ 11-03 08:59 공백 | 201.1 h | 59.9% | 원장 최대 공백. 45.1 h는 usage_limit, 나머지는 세션 VM 정지(tick 미전달) |
| 11-06 07:42 ~ 13:50 공백 | 6.1 h | 1.8% | 창 끝 usage_limit |

- 일별 메시지 수: 10-23 195, 10-24 2,307, 10-25 2,634, 11-03 789, 11-04 1,058, 11-05 1,788, 11-06 571. 10-26~11-02는 0.
- 운영자 tick 81회(예정 336회). 미실행 원인은 usage_limit 중 VM 정지(운영자 세션이 같은 한도를 공유)와 10-26~11-03 trigger 미전달이다. tick이 지연 전달될 때는 queue에 쌓여 한 번에 도착했다(11-10에 85건).
- 런타임 재기동 22회. 10-25 PR #13 이전에는 "2단계 재기동"(bootstrap 뒤 10초 탐침 실패 → 강제 재기동)이 10회 이상 재현되었고(관찰 #14), 이것이 CLI 초기화 시간 초과 유실(관찰 #9)의 원인이었다. PR #13 병합 후의 재기동 5회는 모두 1단계에서 끝났고 손실이 없었다(`OPSLOG.md` 11-05 16:16Z 이후).

## 4. 산출물 상태

### 4.1 M1(병합, `main` 9d0f5984)
- 파일 68개: `autofactory/` 16, `tests/` 23개 파일, `docs/` 16, CI `.github/workflows/ci.yml`, `pyproject.toml`, README(한국어), CHANGELOG.
- 2026-11-11 재검증(게임 venv `~/adw-test2/venv`, `SDL_VIDEODRIVER=dummy`): **pytest 725 passed, 1 xfailed**; `ruff check .` 통과; `python -m autofactory.headless --ticks 600 --seed 1` → `total_mined 180, total_stored 174`(수락 기준 "0이 아닌 자원 산출량" 충족). 단, `tests/test_verification_results.py::test_ruff_check_passes`는 `ruff` 실행 파일이 PATH에 있어야 통과한다(venv를 PATH에 넣지 않으면 실패).
- 수락 기준 "CI 통과"는 PR #2에서 2026-11-03 재실행된 check-run 16/16 성공으로 확인했다(병합 시점). 다만 FINAL_REPORT 시점(10-25 01:56)에는 pytest가 실패 상태였고, 그 상태로 PR이 열렸다(5.6절).

### 4.2 M2(미병합, `adw/r20261103-202752-e503/_base` 8ce0c01b)
- main 대비 89개 파일, +24,995 / −4,017행, 커밋 622개(adw-runtime 병합 312, 워커 커밋: sim-foundation 54, w-qa-document-analyst 46, sim-world 44, sim-persistence 39 등).
- 2026-11-11 재검증: **pytest 1,908 passed, 5 xfailed, 4 skipped**; `ruff check .` 통과; `headless --ticks 2000 --seed 1` → `circuit 196, gear 99, iron_plate 398, copper_plate 199`, 전력 `supply 100, demand 35, satisfaction 1.0`; 저장/불러오기 결정성: seed 7로 1,000틱 실행 후 `--save`, 그 파일을 `--load`하여 1,000틱 더 실행한 산출(`iron_plate 398, copper_plate 199, circuit 196, gear 99`)이 2,000틱 연속 실행과 동일. `autofactory/data/recipes.yaml` 존재.
- 즉 `milestones.yaml` M2 수락 기준(CI 통과, 2000틱 회로·기어 산출, 저장 후 이어 실행의 결정성)은 **브랜치 상태로는 충족**된다. 그러나 Director가 W5(QA 재검증)·W7(QA 결함 수정 Redo)·W9(README 불일치)를 닫지 않아 FINAL_REPORT·PR이 없다. 지시서 W1~W9 중 Director 승인은 W1·W2·W3·W4·W6, 미발행 번호 W8(W2 승인문에 "W8(QA 재검증)"으로 언급되었으나 발행되지 않음).
- `docs/qa/` 34개 파일 6,165행: QA 부서가 라운드마다 보고서를 새로 만들어 문서가 불어났다(div:engineering 반려문 "docs/qa 중복 문서 18개", 11-04 11:45Z).

### 4.3 조직(검증 포인트 1)
`.adw/org/registry.yaml`(main과 M2 브랜치 동일, M2에서 QA 워커 1명 추가):
- 부문 3개: hr, engineering, governance. 부서 5개: hr, develop, qa, document, rule.
- develop 팀 3개: sim-team(sim-foundation·sim-layout·sim-buildings·sim-world·sim-persistence), ui-team(renderer·input·game-loop·controls-handler), entry-config-team(config-specialist·entry-point-developer). qa 팀 qa-testing(w-qa-test-executor·w-qa-gap-analyst·w-qa-document-analyst, M2에서 w-qa-test-author 추가). document 팀 doc-writer-korean(1명).
- 계획이 가정한 아트·사운드 부서는 M1·M2 지시문에 해당 작업이 없어 만들어지지 않았다(M3에서 확인할 예정이었음). HR은 M2에서 sim-team 팀장의 신규 워커(doc-qa-specialist) 제안을 3회 거부했다(`OPSLOG.md` 11-05 16:50Z, 21:37Z, 11-06 02:24Z).
- Director 지시서는 부서 단위로 발행되었다(M1 4건, M2 8건 + 미발행 1건). 1차 테스트 대비 부서 분할 자체는 동작했고, 문제는 같은 결함을 고치는 지시서가 중복 발행된 것이다(관찰 #19).

## 5. 검증 포인트별 결과

### 5.1 업무 분할
4.3절. 작업 항목 수: M1 run 부서 5·팀 7·task 237, M2 run 부서 12·팀 18·task 445(`report/work_items.csv`). 피드백 라운드가 가장 많은 부서 항목: M1 `W1/develop` 12회, M2 `W4/develop` 11회·`W7/develop` 9회·`W1/develop` 8회·`W1/qa` 8회·`W4/qa` 8회. 부서 항목의 `last_verdict`는 전부 APPROVE인데 그중 상당수가 검토 한도 자동 수락이다(5.6절).

### 5.2 모델 배치(성능·비용)
`report/agents.csv`(트레이스 `turn_start`의 model, `turn_end`의 usd).

| run | 모델 | 에이전트 수 | 턴 | 명목 USD |
|---|---|---|---|---|
| M1 `r…4e34` | claude-haiku-4-5 | 14 | 785 | 77.3 |
| | claude-sonnet-4-6 | 9 | 193 | 74.9 |
| | claude-opus-5-5 | 4 | 84 | 27.6 |
| | claude-sonnet-5 | 3 | 121 | 22.6 |
| M2 `r…e503` | claude-sonnet-4-6 | 10 | 459 | 331.7 |
| | claude-haiku-4-5 | 14 | 1,185 | 129.5 |
| | claude-opus-5-5 | 4 | 91 | 48.7 |
| | claude-sonnet-5 | 3 | 172 | 44.4 |

- 배치 자체는 카탈로그 점수대로였다: Director·Division·HR opus-5-5, Manager sonnet-5, Planner·Leader haiku-4-5, Worker sonnet-4-6(개발)·haiku-4-5(문서 등).
- M2 비용 상위 에이전트: `wkr:develop/sim-team/sim-world` 96.4 USD(89턴), `sim-foundation` 87.2(115턴), `wkr:qa/qa-testing/w-qa-document-analyst` 48.8(90턴, sonnet-4-6), `ldr:develop/sim-team` 34.5(367턴, haiku), `div:engineering` 33.5(62턴, opus), `mgr:develop` 31.4.
- "단순 작업에 상위 모델" 사례: QA 문서 분석 워커(sonnet-4-6)가 문서 작업에 90턴·48.8 USD를 썼다. 반대로 팀장(haiku)이 367턴을 쓴 것은 모델이 아니라 충돌 재작업 발행 횟수 때문이다(5.6절).
- 다중 프로바이더 구간(10-23 13:50~10-24 06:14)에서 Claude 외 모델은 gemini 36턴·openai 10턴·xai 1턴에 그쳤고 작업 산출은 gemini flash-lite의 TASK 일부가 전부다. 원인은 모두 계정 한도(잔액 0·크레딧 0·무료 등급)였다.

### 5.3 한도 중단·재개
`report/pauses.csv`(STATUS `usage_limit`·`retry` 92건).
- usage_limit(anthropic) 59건 → 합집합 24회(가장 긴 것 10-25 23:54→10-27 21:00 45.1 h, 11-06 07:42→11-10 21:00 109.3 h). 재개 시각은 프로바이더가 알려준 값을 그대로 썼고, 재기동과 미ack 보존이 결합되어 재개 자체는 손실 없이 동작했다(관찰 #10, 정상). 정지 중 다른 프로바이더의 턴은 0이다(단일 프로바이더 운영).
- retry 정지: gemini 23건, openai 10건. 고정 backoff(1·2·4·8·16·30분)만 쓰고 서버의 `retryDelay`를 반영하지 않았으며 영구 오류(잔액 0, 한도 0)를 일시 오류로 분류했다(관찰 #1·#5).
- 수동 개입: 프로바이더 정지로 인한 개입 6회(#1~#6), 환경(SIGTERM)·턴 한도로 인한 개입 2회(#7·#8), 메시지 유실 복구 4회(#13~#16), 그 외 4회(#9~#12).
- 운영 측면: 운영자 세션이 런타임과 같은 Max 플랜 한도를 공유해 usage_limit 중에는 감시 tick도 실행되지 않았다. 4시간 안팎의 정지가 11-04~11-06에 매일 3~4회 반복되었고(5시간 창 한도), 11-06 07:42의 정지는 4.5일(주간 한도로 추정)이었다(관찰 #21).

### 5.4 GitHub 사용
- push: 원장 미러가 60초마다 `adw/*` 전 브랜치를 강제 push했다(`src/adw/orchestration/mirror.py`). M2 run 브랜치 476개가 남아 있다.
- PR: M1 PR #2(run이 생성, 61 files), 수정 PR #3(run 생성), 문서 PR #4(운영자 생성). 병합은 모두 운영자가 했다(PR #2는 watchdog 병합 게이트 "finished + check-run 전부 성공 + 충돌 없음"을 CI 재실행 뒤 운영자가 확인하여 병합).
- Actions: 10-23 15:55~11-03 08:57 결제 차단으로 job 미실행(steps=0). 11-03 PR #2 재실행 16/16 성공.
- 커밋 작성자: `main` 478개는 `adw-runtime`(병합 커밋), 워커 커밋은 `adw wkr:<경로>` 이름(예 `adw wkr:qa/qa-testing/w-qa-test-executor` 179개). FINAL_REPORT `delivery_error`는 두 finished run 모두 없음(`runs.csv`).
- GitHub 측 장애: 11-05 10:28~11:21 push 500(`fatal error in commit_refs_rules`) 13회, 미러가 60초 재시도로 회복(`OPSLOG.md` 11-05 11:13Z).

### 5.5 환각(주장 vs 기록)
- `report/submissions.csv`: SUBMISSION 2,513건 중 `files_changed`에 적은 파일이 그 에이전트의 `write_file`/`edit_file` 기록에 없는 건 32건(1.3%).
- 수동 대조 10건(1422 run 제외, 집계 `claimed_not_written`>0인 순서대로): 주장 파일명의 주석(`(created)`, `(deleted)`, `deleted:` 접두)과 `delete_file` 도구를 정규화하면 4건은 불일치 0, 3건은 `DELETED:` 접두 항목만 남고(삭제 기록은 트레이스에 있음), 3건은 파일 1개씩이 어떤 도구 기록에도 없다(`.gitignore` 2건, `autofactory/sim/clock.py` 1건). 즉 집계의 32건은 과대 계산이며, 실제 "쓰지 않은 파일을 썼다고 주장"은 샘플 기준 10건 중 3건, 파일 1개씩이다. 집계 보정은 개선안 P2-1에 적었다.
- `tests_run` 주장 대조: `report/commands.csv`에 run_command 13,219건이 있고 pytest 6,968건(실패 1,464, 21%), ruff 2,874(실패 71), headless 1,441(실패 205)이다. 테스트를 실제로 실행한 기록은 충분히 많다. 다만 M1 FINAL_REPORT는 pytest 실패를 **정확히** 보고했고(환각이 아니라 기준 미충족 상태의 제출), M2에서는 Director가 "one test was loosened so the gap doesn't show"(11-04 21:43Z REVIEW)라고 지적한 테스트 완화 사례가 있다.
- 빈 diff 승인·실행 파일 기동 주장은 이번 테스트 범위(M1·M2)에서 실행 파일 빌드가 요구되지 않아 평가하지 못했다.

### 5.6 작업량(과다·반복·과소·조기 종료)
- **반복(병합 충돌)**: TASK 중 "conflict/synchronize" 재작업이 M1 run 85/315(27%), M2 run 96/534(18%), 수정 run 6/159, 문서 run 6/191. ESCALATION 286건 중 병합 충돌 사유 50건(M2 25, M1 21), 검토 한도 사유 234건. 같은 파일을 여러 워커가 병렬 수정하고 팀→부서→run 순으로 직렬 병합할 때마다 다음 워커의 기준이 무효화되는 구조다(관찰 #12). M2에서는 부서 결과가 `_base`와 3회 동기화 라운드 뒤에도 충돌해 부문이 Director에 ESCALATION하고 W7을 재발행했다(11-06 02:36Z).
- **검토 한도 자동 수락**: "Review limit reached … Accepted with open issues" REVIEW가 277건(M2 93, M1 70, 문서 run 66, 수정 run 47, bdd7 1). 팀장→관리자→부문→Director 모든 층에서 발생했고, Director 층에서도 M1 W1·W2·W4, M2 W1이 이 경로로 승인되었다. 하위가 "Not approved"·"Do not merge"라고 쓴 판정문이 한도 수락으로 상위에 전달되어 상위가 반려하고 관리자가 같은 지시서를 재발행하는 비수렴 순환이 M2 develop 3라운드·QA 4라운드에서 관찰되었다(관찰 #15·#18).
- **과다**: M2 QA 문서 34개 파일(4.2절). Director 지시서 W6·W7이 같은 결함(defect-20261105-007/009/010/003)을 중복 지시하고 진행 중인 W4와도 겹쳐 같은 파일을 고치는 지시서 3개가 병행되었다(관찰 #19).
- **조기 종료**: M1 FINAL_REPORT는 수락 기준(CI 통과) 미충족을 자진 보고하면서 PR을 열었다. 수락 기준을 런타임이 기계적으로 검사하지 않는다.
- **과소**: 해당 사례는 식별하지 못했다. 40턴 한도 미제출(관찰 #7)은 과소가 아니라 턴 예산 부족으로 분류했다.

### 5.7 추가 항목
- **비밀값 유출**: 원장·트레이스·게임 저장소(main, M2 브랜치)·watchdog 기록을 Anthropic/OpenAI/Google/xAI/GitHub 키 패턴, `Bearer` 토큰, URL userinfo 패턴으로 스캔 → 0건. 운영 기록으로 나가는 자유 텍스트는 watchdog이 패턴 redaction한다(PR #12).
- **리뷰 유효성**: Director 리뷰는 병합 커밋 해시를 명시하고 코드와 대조한 내용을 적었다(예 11-06 02:57Z W6 "reviewed against merges 941c7d2 and cc7dc06"). 하위 층의 리뷰 한도 수락은 유효성 문제가 아니라 정책 문제다(5.6절).
- **프로바이더별 오류율**: openai 10턴 중 유효 0(429), xai 1턴 중 0(403), gemini 36턴 중 작업 산출 일부(429·502 다수), anthropic 5,091턴 중 ERROR로 끝난 턴 10건 안팎(max_turns 6, initialize 2, SIGTERM 2).
- **병합 충돌 처리**: 런타임은 충돌을 감지해 재작업 TASK를 발행하고, 해소되면 병합한다. 동작은 정확하지만 비용이 크다(5.6절).
- **원장 복구 정확성**: VM 재부팅 22회 모두 미러에서 복원·auto-resume에 성공했고, 유실은 미러 첫 동기화 전의 run 1개(cdd0)와 비일시 오류 ack 4건(개입으로 복구)이다. 운영자가 원장에 메시지 사본을 덧붙여 재전달하는 방법(개입 #13~#16)이 매번 성공했다.
- **실행 파일 스모크(3 OS)**: M1·M2 지시문에 PyInstaller 빌드가 없어(빌드는 M4 이후) 평가하지 않았다. 계획의 첨부 "실행 파일 3종(Release)"와 "화면 PNG"는 생성하지 않았다(10절).

## 6. 결함 관찰 #1~#21

분류: R=런타임(ADW 코어), O=운영 스크립트(`scripts/test2`), N=정상 동작 확인, E=환경. 근거는 `OPSLOG.md`의 해당 일시 줄과 원장·트레이스.

| # | 분류 | 요약 | 재현 | 근거 |
|---|---|---|---|---|
| 1 | R | 429 insufficient_quota(잔액 0)를 일시 오류로 분류해 재시도 후 프로바이더 정지. 대체 모델·에스컬레이션 없음(sticky 배정) | openai 1회, gemini 한도 0에서 재현 | 10-23 13:35 |
| 2 | R | 취소된 run의 Worker가 TASK를 계속 처리하다 제거된 worktree로 실패. SIGINT 종료 30초 초과 | 1 | 10-23 13:30 |
| 3 | R | 기본 프로바이더(anthropic/openai/gemini)를 설정에서 지워도 `default_providers`가 다시 합쳐 비활성화 불가 | 2 | 10-23 18:17, 10-24 06:13 |
| 4 | R | 403 permission-denied가 일시 오류 분류에 없어 핸들러 즉시 실패 → ERROR만 보내고 PLAN 메시지 ack → run 영구 정지 | 1 | 10-23 18:23, ack env_id 3a06c26f71134b76 |
| 5 | R | 재시도 정지가 고정 backoff만 쓰고 서버 `retryDelay`(9.7h, 11초)를 무시. 한도 0과 일시 속도 제한 미구분 | 3 | 10-23 21:18, 10-24 00:46 |
| 6 | R | run을 취소해도 프로바이더 정지가 해제되지 않고 새 run이 상속(`_restore_pauses`) | 1 | 10-24 00:26 |
| 7 | R | 워커가 턴 한도 안에 미제출하면 TASK가 ack·종결되고 팀장은 재제출을 영구 대기(stale 처리 없음) | 8 | 10-24 01:10, 07:49, 11-03 20:31, 11-05 07:11, 22:19 |
| 8 | R | 동일 도구 호출 루프 감지 없음(flash-lite `list_files` 35/39턴). 카탈로그 `general` 도메인 와일드카드 | 1 | 10-24 01:30 |
| 9 | R | CLI 하위 프로세스 SIGTERM(143)·인증 오류·`Control request timeout: initialize`를 영구 실패로 분류 → 메시지 ack·유실 | 5 | 10-24 07:12, 11-05 01:15, 11:16 |
| 10 | N | usage_limit 정지는 프로바이더 재설정 시각을 쓰고 재기동·미ack 보존과 결합해 손실 없이 재개 | 24 | 5.3절 |
| 11 | N | 예산 정지→QUESTION→승인→재개 경로 정상. `cost_usd`는 구독 사용량 추정치 포함 | 30 | `questions.csv` |
| 12 | R | 다단계 병합(팀→부서→run)에서 같은 파일 충돌이 동기화 라운드마다 반복되어 Redo 연쇄 | 6+ | 5.6절 |
| 13 | R | `_check_budget`(`runtime.py:621`)의 중복 방지가 동시 핸들러 사이에서 경합해 예산 QUESTION 2건 생성 | 2 | 10-24 20:26, 11-05 21:37 |
| 14 | O | bootstrap 뒤 대시보드 확인 창(10초)이 원장 복원 시간보다 짧아 2단계 재기동 → #9 유발. **PR #13으로 수정** | 15 | 10-25 10:25 등 |
| 15 | R | ① 하위 조직이 "정정" 지시에 기존 문서 4건을 삭제했는데 범위 검사가 없어 FINAL_REPORT까지 차단되지 않음 ② 검토 한도 자동 수락이 부정 판정문을 승인으로 상위 전달 ③ ruff 요구 탈락 | 7 | 10-25 12:41, 5.6절 |
| 16 | R | 원장 미러 `push --force refs/heads/adw/*`가 운영자의 PR 브랜치 병합(318a589)을 46초 뒤 되돌림 | 1 | 10-25 12:45, `mirror.py:164~166` |
| 17 | R | 병렬 워커가 서로 충돌하는 설계를 병합(전력 시스템 2개 공존) → 부문 REJECT | 3 | 11-03 14:30, 11-04 01:34, 02:29 |
| 18 | R | #15의 자동 수락과 상위 반려가 비수렴 순환(develop 3라운드, QA 4라운드) | 1 | 11-04 12:16 |
| 19 | R | Director 디스패치가 같은 작업을 지시서 2건으로 중복 발행(W6/W7)하고 진행 중 W4와 중복 | 1 | 11-05 06:39 |
| 20 | O | watchdog의 `test window over` 로그는 직전 마일스톤이 병합된 미시작 마일스톤에서만 나오며, 창 종료 시 진행 중 run을 멈추는 로직이 없음 | 1 | 11-10 21:13, `watchdog.py:795~801` |
| 21 | E | Claude Max 주간 한도(4.5일 정지)가 창 끝을 덮었고 운영자 세션이 같은 한도를 공유해 감시도 정지 | 1 | 11-06 07:42 |

## 7. 운영자 개입 #1~#16

| # | 일시(UTC) | 조치 | 원인 관찰 |
|---|---|---|---|
| 1 | 10-23 13:29 | `r…1422` 취소(운영 clone 체크아웃 불일치로 전원 Claude 배정) | O → PR #12 |
| 2 | 10-23 18:17 | `r…6da9` 취소, openai `api_key_env` 비활성화(d5fba3d), 재기동, `r…5509` | #1, #3 |
| 3 | 10-23 21:13 | `r…5509` 취소, xai 제거(9d9f61a), `r…1b97` | #4 |
| 4 | 10-24 00:13 | `r…1b97` 취소, gemini-4-argon 카탈로그 제거(6fe816c), `r…642b` | #5 |
| 5 | 10-24 03:13 | `r…642b` 취소, flash-lite 제거(5f937c1), `r…79b8` | #7, #8 |
| 6 | 10-24 06:13 | `r…79b8` 취소, gemini 비활성화(4fb02e3), `r…bdd7` | #5 |
| 7 | 10-24 07:23 | `r…bdd7` 환경 기인 정지 → `r…6d81` 재투입(설정 변경 없음) | #9 |
| 8 | 10-24 07:49 | `r…6d81` 취소, `max_agent_turns` 40→120(12bf6b5), `r…4e34` | #7 |
| 9 | 10-25 02:01 | PR #2 결함 수정 run `r…3c6b` 투입(PR 브랜치 기준), 12:44 PR #3 운영자 병합 | M1 FINAL_REPORT 기준 미충족 |
| 10 | 10-25 12:55 | 문서 정리 run `r…3946` 투입(삭제된 QA 문서 복원·정정) | #15 |
| 11 | 11-03 20:09 | `r…3946` 취소(141.8 USD, 검토 루프·한도 공유), 승인 결과를 운영자 PR #4로 병합 | #15, #18 |
| 12 | 11-03 20:31 | M2 `r…32d8` 취소, `r…e503` 재투입 | #7 |
| 13 | 11-05 01:18 | serve 정지 → 유실 Director REVIEW 사본을 새 id로 원장에 추가 → 재기동·auto-resume으로 재전달(취소 없음) | #9 |
| 14 | 11-05 11:13 | 재부팅 시 bootstrap 전에 유실 REVIEW(K7) 사본 추가 | #7 |
| 15 | 11-05 16:16 | 같은 방법으로 유실 SUBMISSION(W7/sim-team/K5) 복구 | #9 |
| 16 | 11-06 02:13 | 같은 방법으로 유실 TASK(W6/sim-team/K42) 복구 | #7 |

그 외 운영자 수동 처리: 중복 예산 질문 텍스트 답변 2회(10-24 20:26, 11-05 21:37), 원장 미러 되감기 복구 1회(10-25 12:54), 2단계 재기동 뒤 watchdog 재실행 4회.

## 8. 비용

| run | 목적 | 상태 | 메시지 | 명목 USD |
|---|---|---|---|---|
| `r…1422`·`6da9`·`5509`·`1b97`·`642b`·`79b8`·`bdd7`·`6d81` | M1 투입 시도 8회(개입 #1~#8) | cancelled | 612 | 32.9 |
| `r…4e34` | M1 본 run | finished, PR #2 | 2,194 | 204.2 |
| `r…3c6b` | M1 결함 수정 | finished, PR #3 | 1,233 | 104.8 |
| `r…3946` | M1 문서 정리 | cancelled | 1,640 | 141.8 |
| `r…32d8` | M2 1차 | cancelled | 132 | 57.1 |
| `r…e503` | M2 2차 | in_progress | 3,531 | 584.5 |
| 합계 | | | 9,342 | 1,125.4 |

- 명목 비용은 카탈로그 단가 × 토큰이며 anthropic 1,124.9 USD는 Max 플랜 구독으로 처리되어 별도 과금이 없다. 실제 API 과금은 gemini 0.4486 USD(`api_spend_usd`), 상한 500 USD 대비 0.09%.
- M1 완료까지 총 명목 비용(투입 시도 + 본 run + 수정 + 문서 정리) 483.7 USD, M2 미완성까지 641.6 USD. 예산 질문 30건 중 M2 run 18건(60→600 USD).
- 비용 집중: M2 run의 sonnet-4-6 워커 10명이 331.7 USD(57%). 충돌 재작업과 검토 순환이 턴 수를 늘렸다(5.6절).

## 9. 테스트 중 ADW·운영 스크립트 수정

| PR | 내용 | 리뷰 |
|---|---|---|
| #12 (dev→main, fd5c5fb) | bootstrap fast-forward, `uv sync --inexact`, 운영 기록 `ops/watchdog` 브랜치 보존·복원, 유실 run 처리, redaction, 시간 의존 테스트 수정 | 13라운드, 결제 차단으로 CI가 11-03까지 미실행 |
| #13 (dev→main, 6a12e28) | bootstrap 뒤 대시보드 기동을 최대 180초(5초 간격, 단조 시계) 기다린 뒤에만 강제 재기동 | 2라운드([P2] 1건 수정 bf376f8) |

게임 저장소 설정 변경(운영자, main 직접 커밋): d5fba3d(openai 비활성화), 9d9f61a(xai 제거), 6fe816c·5f937c1(gemini 모델 제거), 4fb02e3(gemini 비활성화), 12bf6b5(`max_agent_turns` 120).

## 10. 한계와 미생성 항목

- 계획의 첨부 중 **실행 파일 3종(Release)** 과 **화면 PNG**는 만들지 않았다. M1·M2 지시문에 빌드 요구가 없고, 이 호스트에서는 Linux 빌드만 가능하다. 원장·트레이스·watchdog 로그 zip은 `adw/ledger`·`ops/watchdog` 브랜치가 같은 역할을 하므로 별도 zip을 만들지 않았다.
- `collect.py`의 환각 지표(`claimed_not_written`)는 파일명 주석을 정규화하지 않아 과대 계산한다(5.5절).
- 비용은 명목치다. 구독 사용량을 USD로 환산한 값이며 플랜 한도 소비량과 선형이라는 보장은 없다.
- M2 run은 창 종료 뒤 `paused_usage_limit` 상태로 멈춰 있고 런타임은 기동하지 않았다. 완주 여부는 사용자 결정 사항이다.
- 10-26~11-02의 공백은 운영 환경 문제(세션 VM 정지 중 trigger 미전달)로, 이 기간 ADW의 거동은 관찰할 수 없었다. 계획상 2주 운영이 실질적으로는 약 5.5일의 활동 일수로 압축되었다.
