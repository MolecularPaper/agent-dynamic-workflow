# 00. 개요 — 동적 에이전트 워크플로우(ADW)

## 1. 목적
ADW는 기획서 [`docs/Agent_Workflow.md`](../Agent_Workflow.md)를 구현한 시스템이다. 대상 프로젝트(git 저장소)에 적용하며, AI 에이전트 조직이 다음 작업을 수행한다.

- 사용자 지시를 받아 워크플로우를 **동적으로 구성**한다.
- 작업을 **계획하고, 수행하고, 검증**한다.
- 결과를 사용자가 지정한 브랜치에 대한 Pull Request로 제출한다.

## 2. 핵심 설계 원칙
| 원칙 | 내용 | 근거 |
|---|---|---|
| 메신저 단일 통신 | 에이전트 간 지시, 제출, 검토, 제안, 판정, 질의는 모두 Discord 메시지로만 전달한다. 프로세스 내부의 직접 호출은 없다. | 사용자 결정(2026-09-23): 내부 이벤트 저장소 금지, 메신저 소통 |
| 별도 저장소 없음 | 영속 상태는 ① 메신저 이력과 ② git(산출물·브랜치·조직 레지스트리) 두 곳뿐이다. | 사용자 결정 |
| 절차는 코드, 판단은 LLM | 지시 → 계획 → 검토 → 병합 순서는 결정론적 코드로 고정한다. 조직 구성, 작업 분해, 판정은 LLM이 결정한다. | 재현성과 검증 가능성 확보 |
| Management는 Claude 전용 | Director, Division, HR(그리고 Division을 겸임하는 Manager)은 Claude 모델로만 실행한다. | 사용자 결정 |
| 하위 계층은 자동 모델 선택 | Manager, Planner, Leader, Worker는 요구사항에 따라 모든 가용 프로바이더의 모델 중에서 선택한다. | 사용자 결정 |
| 성능 서열 강제 | 모델 성능은 Management > Department > Team 순서여야 한다. | 기획서 "역할별 성능" |
| 파일 쓰기는 Worker만 | Worker 이외의 에이전트에는 쓰기 도구를 부여하지 않는다. | 기획서 Worker 절 |

## 3. 구성 요소
```
Discord 서버 ──(gateway 수신 / webhook 게시)── ADW Runtime
                                               ├─ Message Router: 수신 주소별 mailbox(직렬 처리)
                                               ├─ Role Handlers: Director / HR / Division / Manager / Planner / Leader / Worker
                                               ├─ Agent Executor: 프로바이더 중립 tool loop
                                               │    └─ LLM Providers: Anthropic / OpenAI 호환 / Gemini
                                               ├─ Model Router + Catalog: 모델 선택과 성능 서열 검증
                                               ├─ Tool Registry: 역할별 도구, 경로 샌드박스
                                               └─ GitOps: 브랜치·worktree·merge-tree 병합·PR
```

## 4. 문서 목록
| 문서 | 내용 |
|---|---|
| [01-organization](01-organization.md) | 조직 모델, 역할, 동적 조직 변경 |
| [02-messaging-protocol](02-messaging-protocol.md) | 메시지 봉투, 유형, 라우팅, Discord 채널 구조 |
| [03-workflow](03-workflow.md) | 단계별 흐름, 판정 의미론, 루프 한도 |
| [04-agent-runtime](04-agent-runtime.md) | 실행기, 프로바이더, 모델 라우터, 도구 |
| [05-git-strategy](05-git-strategy.md) | 브랜치 명명, 병합, 충돌 해결, PR |
| [06-recovery](06-recovery.md) | 상태 도출, 멱등성, 재개 |
| [07-security-cost](07-security-cost.md) | 보안 경계, 비용 통제 |
| [08-configuration](08-configuration.md) | 설정 파일과 환경 변수 |
| [09-operations](09-operations.md) | 설치, Discord 설정, 운영 절차, 관리자 대시보드, 검증 한계 |
| [10-completeness](10-completeness.md) | 기획서·설계 항목별 구현 위치와 검증 테스트 대응표 |
| [references](references.md) | 출처 목록 |
| [open-questions](open-questions.md) | 사용자 확인이 필요한 항목 |
| [plan](plan.md) | 승인된 설계 계획(원본) |

## 5. 구현 위치
| 영역 | 경로 |
|---|---|
| 공통 예외 | `src/adw/errors.py` (`SetupError`; `config.py`가 재수출한다) |
| 도메인 모델 | `src/adw/domain/` (`envelope.py`, `org.py`, `work.py`, `seed.py`) |
| 메신저 | `src/adw/messaging/` (`base.py`: `Messenger` 포트와 `CommandSink`, `factory.py`: `messenger.type`에 따른 생성, `discord_transport.py`, `memory_transport.py`) |
| 오케스트레이션 | `src/adw/orchestration/` (`context.py`: `RunContext`·run id·재개 판단, `runtime.py`: 라우팅·수명주기, 역할 핸들러 `director.py`·`hr.py`·`division.py`·`department.py`·`team.py`) |
| 에이전트 실행 | `src/adw/agents/` (`executor.py`, `prompting.py`: 프롬프트 조립, 프롬프트: `agents/prompts/*.md`) |
| LLM | `src/adw/llm/` (카탈로그: `resources/models.yaml`) |
| 도구 | `src/adw/tools/` |
| Git | `src/adw/gitops/` |
| CLI | `src/adw/cli.py` |
| 관리자 대시보드 | `src/adw/dashboard/` (`data.py`: 읽기 모델, `server.py`: HTTP), 페이지 `src/adw/resources/dashboard.html` |
| 테스트 | `tests/unit/`, `tests/integration/` |

## 6. 계획 대비 변경 사항
| 계획 | 구현 | 사유 |
|---|---|---|
| Division별 텍스트 채널에 Department 스레드를 둔다. | **Department별 채널**(`adw-dept-<dept>`)에 작업지시 스레드를 둔다. | Department가 Division 사이를 이동해도(HR의 재편) 채널 라우팅이 바뀌지 않는다. 조직 조회 없이 work item만으로 경로를 결정할 수 있다. |
| Team 모델 상한을 Department 에이전트 전체로 둔다. | Team 모델 상한을 **Department의 Manager(부서장) 점수**로 둔다. | Planner가 저가 모델로 선택되면 Team이 선택할 모델이 없어지는 문제가 테스트에서 확인되었다. |
| `domain/proposals.py`, `config/*.yaml` | 제안 스키마는 `agents/schemas.py`에, 기본 설정은 `src/adw/resources/`에 둔다. | 패키지 배포 시 리소스를 함께 포함하기 위함이다. |
