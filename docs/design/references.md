# 출처

| ID | 출처 | 사용 위치 |
|---|---|---|
| R1 | Claude Code 번들 `claude-api` 스킬(모델 표 2026-06-24 캐시, `shared/model-migration.md`, `python/claude-api/README.md`, `tool-use.md`). 모델 ID·가격, adaptive thinking·effort, 강제 tool_choice 400, refusal 처리, 서버측 fallbacks(`server-side-fallback-2026-07-01`, `fallbacks: "default"`), 프롬프트 캐싱 | 04, 07, 08, `llm/anthropic_provider.py`, `resources/models.yaml` |
| R2 | Claude Agent SDK Python 레퍼런스 — https://code.claude.com/docs/en/agent-sdk/python , hooks — https://code.claude.com/docs/en/agent-sdk/hooks | 설계 검토(Agent SDK 대신 프로바이더 중립 실행기를 채택한 비교 근거) |
| R3 | Discord Rate Limits — https://discord.com/developers/docs/topics/rate-limits | 02, 07, `messaging/ratelimit.py` |
| R4 | Discord webhook username/avatar 오버라이드와 webhook 한도 — https://discord-webhook.com/en/blog/discord-webhook-username-avatar/ | 02 |
| R5 | Discord Message Content Privileged Intent FAQ — https://support-dev.discord.com/hc/en-us/articles/4404772028055 , Privileged Intent Review — https://docs.discord.com/developers/gateway/getting-started-with-privileged-intent-review | 02, 09 |
| R6 | discord.py Intents 문서 — https://discordpy.readthedocs.io/en/latest/intents.html | 02, 09 |
| R7 | git merge-tree — https://git-scm.com/docs/git-merge-tree | 05, `gitops/service.py` |
| R8 | git 저장소 구조(ref는 파일로 저장) — https://git-scm.com/docs/gitrepository-layout | 05, `gitops/naming.py` |
| R9 | git worktree — https://git-scm.com/docs/git-worktree | 05 |
| R10 | GitHub REST API: Create a pull request — https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request | 05, `gitops/pr.py` |
| R11 | 기획서 — `docs/Agent_Workflow.md` | 전체 |
| R12 | Claude Agent SDK overview / Python reference — https://code.claude.com/docs/en/agent-sdk/overview , https://code.claude.com/docs/en/agent-sdk/python | 04, 08, `llm/claude_code_provider.py` |
| R13 | GitLab Merge requests API — https://docs.gitlab.com/api/merge_requests/ (create MR, list project MRs), namespaced paths — https://docs.gitlab.com/api/rest/#namespaced-paths . 중복 MR의 409 응답은 https://github.com/renovatebot/renovate/discussions/26262 , https://forum.gitlab.com/t/409-this-merge-request-already-exists-api/21212 로 확인했다(이 환경에서 docs.gitlab.com 직접 조회 불가) | 05, `gitops/pr.py` |
| R14 | MDN `Number.MAX_SAFE_INTEGER`(2^53 − 1) — https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Number/MAX_SAFE_INTEGER | 08, `dashboard/settings.py` |
| R15 | PyInstaller 사용 설명서(one-file 모드, `--collect-data`·`--collect-submodules`, 빌드한 OS에서만 실행) — https://pyinstaller.org/en/stable/usage.html , https://pyinstaller.org/en/stable/operating-mode.html | 09, `desktop/build.py` |
| R16 | pywebview 문서(플랫폼별 렌더러: Windows WebView2·macOS WebKit·Linux GTK/Qt, PyInstaller 훅 동봉) — https://pywebview.flowrl.com/guide/installation.html , https://pywebview.flowrl.com/guide/freezing.html | 09, `desktop/app.py` |
| R17 | Discord Message 객체(`content` 최대 2,000자) — https://discord.com/developers/docs/resources/message | 02 |
| R18 | git 2.38 릴리스 노트(`git merge-tree --write-tree` 도입) — https://github.com/git/git/blob/master/Documentation/RelNotes/2.38.0.txt | 05, 09 |
| R19 | Discord 지원 문서 "Where can I find my User/Server/Message ID?" — https://support.discord.com/hc/en-us/articles/206346498 | 09 |
| R20 | proc(5) 매뉴얼(`/proc/<pid>/environ`) — https://man7.org/linux/man-pages/man5/proc.5.html | 07 |
| R21 | Python `os.chmod` 문서(Windows에서는 읽기 전용 플래그만 변경) — https://docs.python.org/3/library/os.html#os.chmod | 08 |
| R22 | IEC 60073:2002 Basic and safety principles for man-machine interface, marking and identification - Coding principles for indicators and actuators(제6판, 2002-05-22. 색의 의미 표 2, 화면 표시 4.2.1.2, 점멸 4.2.3, 정지 조작기 색 5.2.1.2) — https://webstore.iec.ch/en/publication/587 . 교차 확인: ABB Training Manual No. 1 Pilot Devices 101 — https://library.e.abb.com/public/3353c204b10b3c12852575d200666f58/1SXU150185X0201.pdf | 09, `resources/dashboard.html` |
| R23 | GitHub Actions 문서: Workflow syntax의 `run-name`(실행 목록에 표시되는 실행 제목) — https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax , Contexts의 Context availability 표(`run-name`은 `github`, `inputs`, `vars` 컨텍스트만 참조) — https://docs.github.com/en/actions/reference/workflows-and-actions/contexts , REST API endpoints for workflow runs(실행 제목을 수정하는 엔드포인트가 목록에 없음) — https://docs.github.com/en/rest/actions/workflow-runs | 09, `.github/workflows/desktop-build.yml` |

- 비고: 이 개발 환경에서는 메신저 공식 문서 도메인(discord.com, api.slack.com, docs.slack.dev, core.telegram.org)을 직접 조회할 수 없었다. R3~R5·R17~R19는 웹 검색 결과로 확인한 내용이며, R4는 비공식 자료이다. 운영 전에 원문을 다시 확인하는 것을 권장한다.
- 비고: R22는 IEC 웹스토어에서 판과 발행일을 확인했고(2026-12-12), 본문은 IEC의 공식 판매본이 아니라 제3자 사이트에 게시된 사본으로 확인한 뒤 ABB 자료의 표시등 색 의미와 대조했다.
- 비고: R23은 2026-12-16에 조회했다. 조회 도구가 돌려준 사본의 저장일은 Workflow syntax 2026-12-03, Contexts 2026-12-04, REST API 2026-11-01이다.
