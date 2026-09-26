# 09. 운영

## 1. 설치
```bash
uv sync                      # 또는 pip install -e .
uv sync --extra gemini       # Gemini 사용 시
```

## 2. Discord 준비
1. Developer Portal에서 애플리케이션과 봇을 만든다.
2. Bot 설정에서 **MESSAGE_CONTENT intent**를 켠다(출처 R5, R6).
3. 봇을 서버에 초대한다. 필요한 scope와 권한은 다음과 같다.
   - scope: `bot`, `applications.commands`
   - 권한: Manage Channels, Manage Webhooks, Create Public Threads, Send Messages in Threads, Read Message History, Add Reactions, Attach Files
4. `DISCORD_BOT_TOKEN`을 설정하고, 서버 id를 `.adw/config.yaml`의 `messenger.discord.guild_id`에 기록한다.
5. 채널(`adw-control`, `adw-org`, `adw-runs` 포럼, `adw-dept-*`)이 없으면 봇이 자동으로 생성한다.

## 3. 대상 프로젝트 준비
```bash
cd <project>
adw init                     # .adw/config.yaml, .adw/org/registry.yaml 생성
git add .adw && git commit -m "chore: add ADW configuration"
adw models check             # 모델 배정과 성능 서열 확인
```

### 실연동 사전 점검(권장)
- 실제 API 키로 짧은 지시 1건을 로컬에서 실행한다: `adw run "README에 한 줄 소개 추가" --local --timeout 900`
- 목적: Anthropic 요청 형태(top-level `cache_control`, fallbacks 베타, effort)가 실제 API에서 수락되는지 확인한다. 단위 테스트는 설치된 SDK의 메서드 시그니처로만 검증한다.

## 4. 실행
| 방법 | 명령 |
|---|---|
| 상시 대기 | `adw serve`로 실행한 뒤, Discord `#adw-control`에서 `/adw run base:main instruction:<지시>` |
| CLI에서 시작 | `adw run "<지시>" --base main`(지시도 Discord에 게시됨) |
| 로컬 개발 | `adw run "<지시>" --local`(콘솔 메신저, 개발용. 운영 경로에서는 사용하지 않는다) |
| 질문 응답 | `/adw answer text:<답변> [budget_usd:<추가 예산>] [run:<run id>]` (run을 생략하면 가장 최근 run의 열린 질문에 답한다. 재기동 후 이전 run에 답하려면 run을 지정한다.) |
| 현황 | `/adw status` 또는 `adw status <run> --export STATUS.md` |
| 취소 | `/adw cancel run:<run>` 또는 `adw cancel <run>` |
| 재개 | `adw serve` 실행 중: Discord `/adw resume run:<run id>`. `adw serve`가 실행 중이 아닐 때만 CLI `adw resume <run>`을 쓴다. 두 프로세스가 같은 run을 동시에 처리하면 메시지가 중복 처리된다. |
| 조직 조회 | `adw org show --ref adw/<run>/_base` |
| 모델 | `adw models list`, `adw models sync`, `adw models check` |

## 5. 검증 방법과 결과
| 항목 | 명령 | 결과(2026-09-25) |
|---|---|---|
| 정적 검사 | `uv run ruff check src tests` | 통과 |
| 단위·통합 테스트 | `uv run pytest` | 92개 통과, 1개 skip(실호출 테스트) |
| E2E 시나리오 | `tests/integration/test_e2e_run.py` | 통과 |

- CI: `.github/workflows/ci.yml`이 `dev`/`main` push와 PR마다 Python 3.11·3.12에서 위 정적 검사와 테스트를 실행한다. 의존성은 `uv.lock`으로 고정한다(`uv sync --frozen --extra dev`).

E2E 시나리오는 스크립트 모델, InMemory 메신저, 실제 git 저장소, bare 원격 저장소, PR 모의 객체를 사용하며 다음을 검증한다.
- HR의 Department 생성 제안에 대해 Director가 FEEDBACK 후 APPROVE하고, 레지스트리가 커밋되는지
- 계획 FEEDBACK, Worker FEEDBACK과 REJECT, 충돌 해결 과제
- 병합 순서(Worker → Team → Department → 작업용)와 QA가 Develop 병합 이후에 시작하는지
- Director FEEDBACK의 하향 전파
- 파일 쓰기를 Worker만 했는지
- 모든 메시지가 메신저를 경유하고 ack되었는지
- push와 PR 생성
- 중단 후 새 Runtime의 재개, 예산 정지와 재개

## 6. 이 환경에서 검증하지 못한 항목
- 실제 LLM 호출: 이 개발 환경에는 LLM API 키가 없다. Anthropic 어댑터는 요청 형태(fallbacks 베타, effort, 강제 tool_choice 미사용, refusal 처리)를 모의 클라이언트로 검증했다.
- 실제 Discord 연동: 이 개발 환경에서는 discord.com으로 나가는 연결이 차단되어 있다. 채널 라우팅 규칙과 봉투 인코딩은 단위 테스트로 검증했다. 실연동은 위 2~4절 절차로 확인해야 한다.
- Gemini 어댑터: 실 API로 검증하지 않았다.
