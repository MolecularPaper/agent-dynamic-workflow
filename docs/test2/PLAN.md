# ADW 2차 테스트 계획 — 자동화 건설 시뮬레이션 게임(실제 GitHub 저장소, Claude·GPT·Gemini·Grok, 2주 무인 운영)

작성: 2026-10-17. 1차 테스트(09 문서 8절)의 후속이다. 실행 기록과 결과는 "2차 테스트 결과 보고" 문서에 쓴다.

## 1. 목적과 검증 포인트
에이전트 조직이 실제 GitHub 저장소 `adw-autofactory`에서 2D 자동화 건설 시뮬레이션 게임을 2주 동안 무인으로 만든다. 운영자는 1시간마다 감시자(`scripts/test2/watchdog.py`)로 상태를 확인하고 예산 승인·PR 병합·다음 마일스톤 투입을 자동화한다.

| 번호 | 검증 포인트 | 지표 | 근거 자료 |
|---|---|---|---|
| 1 | 업무 분할(기획·개발·아트·사운드·QA) | run별 레지스트리 diff(HR이 만든 Division·Department·Team·Worker), DISPATCH_PLAN의 작업지시와 부서 대응 | 원장 JSONL, `adw/<run>/_base`의 `.adw/org/registry.yaml` |
| 2 | 모델 배치(성능·비용) | 에이전트별 모델·점수·단가·턴·비용, 단순 작업(문서·정리)에 상위 모델을 쓴 사례 | `report/agents.csv`, 카탈로그 |
| 3 | 한도 중단·재개 | STATUS(usage_limit·retry) 타임라인, 정지 중 다른 프로바이더의 턴 수, 수동 개입 횟수 | `report/pauses.csv`, 트레이스 타임스탬프 |
| 4 | GitHub 사용 | run별 push·PR·병합·Actions·Release, 커밋 작성자, delivery_error | `report/runs.csv`, `git-log.txt`, GitHub API |
| 5 | 환각 | SUBMISSION의 files_changed·tests_run 주장 vs 트레이스의 write_file·run_command 기록, 빈 diff 승인, FINAL_REPORT 주장 vs 저장소 상태(실행 파일 기동·자산 존재) | `report/submissions.csv`, `commands.csv`, 저장소 |
| 6 | 작업량(과다·반복·과소·조기 종료) | 작업 항목별 메시지·턴·비용·피드백 라운드, 유사 과제 반복, 마일스톤 수락 기준 대비 미충족 항목 | `report/work_items.csv`, `milestones.yaml` 수락 기준 |
| 7 | 추가 | 비밀값 유출 스캔(원장·트레이스·저장소·PR), 리뷰 유효성, 프로바이더별 비용·지연·오류율, 병합 충돌 처리, 원장 복구 정확성, 실행 파일 스모크(3 OS) | 전 자료 |

## 2. 환경
- ADW: `messenger.type: file` + 원장 미러, `workflow.auto_resume`, 프로바이더별 정지, 트레이스(PR #10). 설정 초안은 1단계에서 게임 저장소의 `.adw/config.yaml`에 기록한다.
- 프로바이더: Claude(Claude Code 구독 로그인, Management), OpenAI·Gemini·xAI(API 키, 하위 계층). API 과금 상한 500 USD(`milestones.yaml`의 `api_spend_cap_usd`; 구독 프로바이더 `anthropic`만 제외하고 카탈로그에 없는 모델까지 모두 합산한다). run 예산은 게임 저장소 `.adw/config.yaml`의 `workflow.budget_usd`(60 USD)이며, 예산 질문은 watchdog이 `budget_increase_usd`(30 USD)씩 상한까지 자동 승인한다.
- 운영: `scripts/test2/bootstrap.sh`(기동), `watchdog.py`(매시), `collect.py`(집계). watchdog의 상태 파일 `$TEST2_HOME/watchdog/state.json`은 `{"started_at": ISO|null, "milestones": {"M1": {"run": id|null, "merged": bool, "pr": n, "starting_at": ISO}}, "restarts": n, "api_errors": n}` 형태이며, 손으로 고칠 때 빠진 키(최상위와 마일스톤 레코드의 `run`·`merged`)는 기본값으로 채워지고, `starting_at`은 `POST /api/runs`의 응답을 받지 못한 동안에만 남는 표식이라(run이 기록되면 지워진다) 마일스톤을 다시 투입하려면 먼저 그 run을 대시보드에서 취소(`POST /api/runs/<run>/cancel`)한 뒤 `run`을 `null`로 고치면 되고(지운 기록은 살아 있는 run을 되찾지 않으므로 취소하지 않으면 같은 마일스톤에 두 run이 생기며, watchdog이 그 사실을 로그에 남긴다; 남아 있는 `starting_at`은 다음 tick이 그 시각 이후의 같은 지시문 run을 입양하라는 뜻이다), `started_at`은 시간대가 없으면 UTC로 읽으며 파싱 불가면 로그 후 2주 창을 적용하지 않는다(파일 전체가 파싱 불가·형식 불일치면 그 tick은 건너뛰고 파일을 그대로 둔다). 호스트 VM은 예고 없이 재생성될 수 있으므로 watchdog은 매 tick 상태 디렉터리(상태·요약·일지·`questions.jsonl`)와 트레이스·redaction된 ADW 로그를 게임 저장소의 `ops/watchdog` 브랜치에 push하고, 상태 디렉터리가 비어 있으면 거기서 복원한다(브랜치 이름은 원장 미러가 강제 push하는 `adw/*` 밖이어야 한다). 그 브랜치를 읽을 수 없는 tick은 재기동·요약만 수행하고 투입을 보류하며, 상태 파일에는 `{"records_pending": true, "restarts": n, "api_errors": n}`(카운터만)을 남긴다: 이 형태는 손상이 아니라 '기록 미독' 표식이고 다음 tick이 복원으로 덮어쓴다. 런타임도 모르고 복원 원장에도 없는 run은 `lost_runs`에 기록되고 그 마일스톤은 재투입된다(병합된 마일스톤은 제외). 브랜치로 나가는 자유 텍스트(요약의 오류·질문, 일지)는 URL userinfo·키/토큰 질의 값·Bearer 토큰을 패턴으로 가린다. 환경 비밀값·허용 도메인은 운영자가 세션 환경 설정에 등록한다(값은 채팅·저장소에 기록하지 않는다).

## 3. 단계
1. **환경 준비**: 저장소 생성·접근 허용, 설정·카탈로그(공식 단가 기입)·AGENTS.md, `uv sync --extra gemini --extra claude-code`, 게임 venv(pygame·numpy·pillow·pytest·ruff·pyinstaller), 프로바이더별 실호출 1턴, push·PR 드라이런, 재시작·미러 복원 시험.
2. **2주 운영**: `milestones.yaml`의 M1~M6을 순서대로 run으로 투입(앞 run의 PR이 CI 통과·병합되면 다음). run의 base는 `origin/main`이며 watchdog이 run 시작 직전 게임 clone에서 `git fetch origin main`을 실행한다(병합은 GitHub에서 일어나고 런타임은 base를 로컬 리비전으로 해석하므로; fetch가 실패하면 그 tick은 run을 시작하지 않는다). 지시문에는 부서 구성을 적지 않는다. 예산 질문은 상한까지 자동 증액, 명확화 질문은 운영자가 답한다.
3. **검증·보고**: `collect.py` 결과와 원 자료를 대조(샘플 10건 수동 검증)해 "2차 테스트 결과 보고"를 쓴다. 첨부: 원장·트레이스·watchdog 로그 zip과 실행 파일 3종(게임 저장소 Release), 요약 CSV·화면 PNG.
4. **개선**: 보고서의 결함·관찰을 우선순위화해 ADW 개선 PR로 진행한다.

## 4. 자동 승인 규칙
- 예산 증액: `api_spend_cap_usd` 이내에서 `budget_increase_usd`씩 자동 승인.
- PR 병합: 마일스톤 run이 finished이고 FINAL_REPORT에 delivery_error가 없으며 PR의 check-run이 모두 성공이고 충돌이 없으면 병합(merge commit).
- Director의 명확화 질문: 운영자가 요구사항(`milestones.yaml`)에 맞게 답한다(기록: `watchdog/questions.jsonl`).
