# 05. Git 전략

## 1. 브랜치 명명(`src/gitops/naming.py`)

| 단위 | 이름 | 분기 기준 |
|---|---|---|
| 작업용 | `adw/<run>/_base` | 사용자가 지정한 브랜치 |
| Department | `adw/<run>/<dept>.<w>/_dept` | 작업용 브랜치(작업 시작 시점) |
| Team | `adw/<run>/<dept>.<w>/<team>/_team` | Department 브랜치 |
| Worker | `adw/<run>/<dept>.<w>/<team>/<worker>.<k>` | Team 브랜치 |

- git은 ref를 파일로 저장하므로 `a/b`와 `a/b/c` 브랜치는 공존할 수 없다(출처: [gitrepository-layout 문서](https://git-scm.com/docs/gitrepository-layout)).
  - 통합 브랜치의 리프 이름을 `_base`/`_dept`/`_team`으로 두어 어떤 브랜치 이름도 다른 브랜치의 디렉터리 접두어가 되지 않게 했다.
  - 이 성질은 `tests/unit/test_tools_and_git.py::test_branch_names_never_collide`와 `test_branches_can_coexist_in_git`로 검증한다.
- 구성 요소는 `[a-z0-9][a-z0-9.-]*`만 허용하고, `..`, `.lock` 접미어, `.`로 끝나는 이름은 거부한다.
- 생성 순서는 기획서와 같다: 사용자 브랜치 → 작업용 → Department → Team → Worker

## 2. 병합(`src/gitops/service.py`)

- 순서는 기획서와 같다.
  1. Worker → Team: Leader 승인 시
  2. Team → Department: Manager 승인 시
  3. Department → 작업용: Division 승인 시
  4. 작업용 → 사용자 브랜치: PR
- 통합 브랜치는 worktree 없이 병합한다.
  1. `git merge-tree --write-tree --name-only`로 병합 트리를 계산하고 충돌을 판정한다(출처: [git-merge-tree 문서](https://git-scm.com/docs/git-merge-tree)).
     이 옵션은 git 2.38에서 추가되었으며(출처: [git 2.38 릴리스 노트](https://github.com/git/git/blob/master/Documentation/RelNotes/2.38.0.txt)), 개발 환경은 2.43이다.
  2. `git commit-tree <tree> -p <target> -p <source>`로 부모가 둘인 병합 커밋을 만든다.
  3. `git update-ref refs/heads/<target> <new> <old>`로 반영한다.
     `<old>` 값을 비교해 동시 갱신을 방지한다(CAS).
- 이미 포함된 브랜치는 병합하지 않는다(`is_ancestor`).
- ref를 바꾸는 모든 작업은 단일 asyncio 락(ref 락)으로 직렬화한다.
  worktree의 생성·삭제·정리(`worktree add|remove|prune`)와 목록 조회(`worktree list`)는 별도의 worktree 락으로 서로 배제한다(git이 새 항목의 파일을 차례로 쓰는 동안 조회하면 `failed to read .git/worktrees/<id>/commondir`로 실패한다).
  worktree 락은 항상 ref 락보다 먼저 획득하고 ref 락을 보유한 채로는 기다리지 않으므로, 수 초가 걸리는 체크아웃을 기다리는 동안에도 다른 브랜치의 커밋·병합은 진행된다.
  대시보드의 브랜치 표처럼 정합성보다 응답성이 중요한 읽기 전용 조회는 `worktrees_snapshot()`으로 락 없이 조회하고, 항목을 쓰는 중에 나는 일시 오류(`failed to read .git/worktrees/<id>/commondir`)만 재시도한다(`tests/integration/test_review_followups.py`의 worktree 회귀 테스트).
- worktree는 Worker 브랜치에만 만든다(출처: [git-worktree 문서](https://git-scm.com/docs/git-worktree)).
  경로는 프로젝트 폴더 안의 `.adw/worktree/<branch 치환>`이며(사용자 결정, 2026-12-23), `git.worktree_root`로 다른 디렉터리를 지정할 수 있다.
  - worktree 루트가 저장소 안에 있으면 `GitService`가 그 디렉터리에 내용이 `*`인 `.gitignore`를 생성한다.
    프로젝트의 `git status`와 `git add -A`에 worktree가 나타나지 않으며, 프로젝트의 `.gitignore`는 수정하지 않는다.
    git은 `.gitignore`를 파일이 있는 디렉터리부터 그 작업 트리의 최상위 디렉터리까지만 읽으므로(출처: [gitignore 문서](https://git-scm.com/docs/gitignore)), worktree 루트의 `.gitignore`는 그 아래 worktree 안의 파일에 적용되지 않는다.
    그 디렉터리에 `.gitignore`가 이미 있으면 내용을 변경하지 않고, 저장소 자체를 루트로 지정하면 `.gitignore`를 생성하지 않는다.
    이 두 경우에 저장소의 다른 제외 규칙도 worktree를 제외하지 않으면 worktree가 프로젝트의 추적되지 않는 파일로 나타난다.
    `GitService`는 첫 worktree를 생성한 뒤 `git check-ignore`로 제외 여부를 조회하여, 제외되지 않으면 경고를 한 번 로그에 남긴다(출처: [git-check-ignore 문서](https://git-scm.com/docs/git-check-ignore)).
    저장소 안의 worktree 루트는 worktree 전용 디렉터리로 사용한다.
  - worktree 루트를 변경하기 전에 생성한 worktree는 원래 위치에서 계속 사용한다.
    `ensure_worktree`, `reset_branch`, `remove_worktrees`와 이력 미러는 `git worktree list`가 보고하는 위치를 사용하고, `worktree_path`는 새 worktree를 생성할 위치에만 사용한다.
    통합 브랜치(`naming.is_integration`)는 worktree가 없으므로 `reset_branch`가 목록을 조회하지 않고 ref만 이동한다.
    프로젝트의 작업 폴더가 그 브랜치를 체크아웃하고 있으면 `reset_branch`는 ref만 이동하고 작업 폴더는 초기화하지 않는다.
  - `git worktree remove`를 사용하지 않고 디렉터리를 삭제한 worktree는 git의 자동 정리나 `git worktree prune`이 실행되기 전까지 `git worktree list`에 남는다(출처: [git-worktree 문서](https://git-scm.com/docs/git-worktree)).
    목록에 있어도 디렉터리가 없는 worktree는 없는 것으로 취급한다(`GitService._checkout_of`).
    `ensure_worktree`는 `git worktree prune`을 실행한 뒤 새 worktree를 생성하고, `reset_branch`와 이력 미러는 ref만 이동한다.
  - worktree가 프로젝트 폴더 안에 있으므로 상위 디렉터리를 탐색하는 도구는 프로젝트 작업 폴더의 파일을 찾을 수 있다.
    Node.js는 `node_modules`를 상위 디렉터리로 올라가며 찾는다(출처: [Node.js 문서](https://nodejs.org/api/modules.html#loading-from-node_modules-folders)).
- run이 끝나거나(`DirectorAgent.finalize`) 취소되면(`/adw cancel` → `CANCEL`) `Runtime.cleanup_run`이 그 run의 worktree를 모두 제거한다.
  오류로 멈춘 run은 취소하여 정리한다.
  `git.keep_branches: false`이면 작업용 브랜치에 이미 병합된 중간 브랜치(Department·Team·Worker)만 삭제한다(`merge-base --is-ancestor`로 확인).
  취소된 run처럼 병합되지 않은 브랜치는 커밋 유실을 막기 위해 남긴다.
  작업용 브랜치(`adw/<run>/_base`)는 PR의 head이므로 항상 남긴다.
- 운영자가 대시보드에서 run을 삭제하면 `Delivery.delete_branches`가 그 run의 worktree를 제거하고, 병합 여부와 관계없이 그 run의 로컬 브랜치를 모두 삭제한다(09 문서 7절).
  작업용 브랜치(`adw/<run>/_base`)도 삭제한다.
  원격 저장소에 push된 브랜치는 삭제하지 않는다.

## 3. 충돌 해결(자식 브랜치 쪽에서 해결)

| 충돌 지점 | 감지 | 해결 |
|---|---|---|
| Worker → Team | Leader 승인 후 병합 실패 | Runtime이 Team 브랜치를 Worker worktree에 병합해 충돌 마커를 남긴다. 같은 Worker에게 `TASK(kind=conflict)`를 보낸다. |
| Team → Department | Manager의 `can_merge` 사전 확인 | `REVIEW(FEEDBACK, conflict.sync_ref=Department 브랜치)`를 보낸다. Leader가 동기화 과제 `S<n>`을 만든다. |
| Department → 작업용 | Division의 `can_merge` 사전 확인 | `REVIEW(FEEDBACK, conflict.sync_ref=작업용 브랜치)`를 보낸다. Manager, Leader를 거쳐 동기화 과제를 만든다. |

- `can_merge`는 `merge`와 같은 `_merge_tree`를 쓰므로 같은 입력에 같은 답을 준다.
  merge-tree 자체가 실패하면(손상된 객체 등) "병합 가능"이 아니라 `GitError`로 끝나므로 검토 턴을 소모하지 않는다(`tests/integration/test_quality_regressions.py`).
- 충돌 `FEEDBACK`은 품질 검토 라운드(`max_feedback_rounds`)에 포함되지 않지만 별도로 센다(`RunView.review_rounds(conflicts=True)`).
  같은 work item에 `max_feedback_rounds`회의 충돌 `FEEDBACK`이 나간 뒤에도 병합할 수 없으면(다른 브랜치가 계속 먼저 병합되는 경합 등) 검토자는 충돌 `FEEDBACK` 대신 `REJECT`와 `ESCALATION`(Manager → `log`, Division → Director)을 보낸다.
  제출 브랜치는 상위 브랜치로 리셋되고 작업지시가 다시 내려가므로 예산이 소진될 때까지 동기화를 반복하지 않는다(`AgentHandler.conflict_review`, `tests/integration/test_review_followups.py`).
  `max_feedback_rounds`가 0이면 충돌 라운드에도 상한이 없어 충돌 `FEEDBACK`을 계속 보낸다(03 문서 5절).
- 동기화 과제에서는 `sync_ref`를 Worker 브랜치에 병합하므로, 이후 상향 병합이 충돌 없이 진행된다.
- Worker 제출 시 해당 파일에 충돌 마커(`<<<<<<<`, `=======`, `>>>>>>>`)가 남아 있으면 제출을 거부한다(`files_with_markers`).
- 모든 파일 수정은 Worker가 한다.
  Runtime은 `git merge`를 실행해 충돌 마커를 남기는 일까지만 한다.

## 4. 커밋 주체

| 커밋 | 작성자 |
|---|---|
| Worker 산출물 | `adw wkr:<dept>/<team>/<worker>`(Runtime이 Worker 제출 후 `git add -A && git commit`) |
| 병합 커밋 | `adw-runtime` |
| 조직 레지스트리 | `adw-runtime`(임시 인덱스로 worktree 없이 커밋, `commit_file`) |

## 5. PR·MR 생성(`src/gitops/pr.py`)

- 완료 시 작업용 브랜치를 `git push -u <remote> <branch>`로 올린다.
- 호스팅 선택(`git.hosting`, 기본 `auto`)
  - 원격 URL이 `github.com`이면 GitHub를 쓴다.
  - 호스트 이름에 `gitlab`이 있거나 `git.gitlab_url`의 호스트와 같으면 GitLab을 쓴다.
  - `github`/`gitlab`으로 고정할 수도 있다.
- GitHub: REST `POST /repos/{owner}/{repo}/pulls`로 PR(head=작업용, base=사용자 브랜치)을 생성한다(출처: [GitHub REST API 문서](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request)).
  토큰은 `GITHUB_TOKEN`이다.
  같은 head/base의 PR이 이미 있으면(422) 그 PR의 URL을 반환한다.
- GitLab(2026-09-25 사용자 결정으로 추가): REST `POST /api/v4/projects/:id/merge_requests`로 MR(source=작업용, target=사용자 브랜치)을 생성한다(출처: [GitLab Merge requests API 문서](https://docs.gitlab.com/api/merge_requests/)).
  - `:id`에는 URL 인코딩한 프로젝트 경로를 지정한다.
    중첩 그룹 `group/sub/project`도 지원한다.
  - 토큰은 `GITLAB_TOKEN`이고 `PRIVATE-TOKEN` 헤더로 보낸다.
  - 같은 브랜치의 열린 MR이 이미 있으면(409) `state=opened`로 조회해 그 MR의 URL을 반환한다.
  - 자체 호스팅 GitLab은 `git.gitlab_url`(예: `https://git.example.com`)을 API 기준 주소로 쓴다.
- 둘 다 아닌 원격 저장소는 push까지만 수행한다.
  최종 보고서의 `delivery_error`에 사유와 설정 방법을 기록한다.
