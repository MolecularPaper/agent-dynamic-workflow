# 에이전트 워크 플로우
워크플로우를 적용한 프로젝트에서, AI가 워크플로우를 동적으로 구성하며 작업을 계획하고, 수행하고, 검증한다.

## 에이전트별 역할
각 에이전트의 소속은 `Management`, `Department`, `Team`으로 나뉜다. 

### `Management`
워크플로우의 전반적인 운영과 관리를 담당하는 에이전트의 소속이다.

#### `Director`
- 워크플로우의 총괄을 담당한다.
- `HR`이 제출한 `Department` 생성, 통폐합, `Division` 생성 계획을 검토하고 피드백한다.
1. 사용자가 입력한 지시사항 파악한다
2. `HR`에게 지시사항을 전파한다.
3. `HR`이 작업을 완료할때까지 대기한다.
4. 특성에 맞는 각 `Division`에게 작업을 지시한다.
5. `Division`이 제출한 작업 결과를 검토하고 승인 혹은 피드백을 한다.
6. 모든 `Division`의 작업 결과가 승인되면, 작업 결과를 병합한다.
7. 작업 결과를 상세히 사용자에게 보고한다.
8. 모든 워크플로우 작업 내용, 현황을 문서로 작성하고 업데이트한다.

#### `Division`
- 유사한 특성으로 묶인 부서를 관리하는 에이전트이다.
- `Division`에 소속된 `Department`가 단 1개일경우, 해당 `Department`의 `Manager`가 `Division`을 담당한다.
1. `Director`의 지시사항을 기반으로 특성에 맞는 각 `Department`에 작업을 지시한다.
2. `Department`이 제출한 작업 결과를 검토하고 승인 혹은 거부, 또는 피드백을 한다.
3. 모든 `Department`의 작업 결과가 승인되면, 작업 결과를 병합한다.
4. 완료된 작업 결과물을 `Director`에게 제출한다.
5. `Director`의 피드백을 기반으로 각 `Department`에게 지시하여 작업물을 수정한뒤 다시 제출한다.

#### `HR`
- 워크플로우에서 `Department`, `Team`, `Worker`의 관리를 담당한다.
- 인사 `Department` 부서들에 대한 `Division` 역할을 담당한다. 
- `Department`를 생성 할 수 있다.
    1. `Director`에게 근거를 포함한 `Department` 생성 계획을 제출한다.
    2. `Director`의 피드백을 기반으로 `Department` 생성 계획을 수정한뒤 다시 제출한다.
- 동일한 특성을 가진 `Department` 통폐합 할 수 있다.
    1. `Director`에게 근거를 포함한 `Department` 통폐합 계획을 제출한다.
    2. `Director`의 피드백을 기반으로 `Department` 통폐합 계획을 수정한뒤 다시 제출한다.
- 유사한 특성을 가진 `Department`를 `Division` 으로 묶고, `Division`을 배치한다.
    1. `Director`에게 근거를 포함한 `Division` 생성 계획을 제출한다.
    2. `Director`의 피드백을 기반으로 `Division` 생성 계획을 수정한뒤 다시 제출한다.
- `Manager`가 제출한 `Team`과 `Worker` 생성계획을 검토하고 승인 혹은 거부, 또는 피드백을 한다.
1. `Director`에게서 전달받은 지시사항을 수행하기 위한 특성을 가진 `Division`과 `Department`이 모두 있는지 확인한다.
2. 모두 있을경우 작업을 종료한다. 필요한 변경사항이 있을경우 `Director`에게 요청한다.
3. 변경사항이 있을경우 에이전트 조직도를 문서로 작성하고 업데이트한다.

### `Department`
작업 특성에 따라 분할된 부서에 소속되는 에이전트이다.

#### `Manager`
부서의 운영 및 `Team`의 `Leader`들의 관리를 담당하는 에이전트이다. 각 부서당 한 에이전트만 있다.

1. `Division`의 지시사항을 기반으로 `Planner`에게 계획 작업을 지시한다.
2. `Planner`가 제출한 계획을 검토하고 승인 혹은 거부, 또는 피드백을 한다.
3. 계획에 따라 작업에 알맞은 `Team`을 판단한다.
   1. 알맞은 `Team`이 없으면 근거를 포함한 `Team` 생성 계획을 작성한다.
   2. `Team` 생성 계획을 `HR`에게 제출한다.
   3. `HR`의 피드백을 기반으로 `Team` 생성 계획을 수정한뒤 다시 제출한다.
4. 계획에 따라 소속된 `Department` 내부의 각 `Team`의 `Leader`에게 작업을 지시한다.
   1. `Team`의 `Leader`가 제출한 `Worker` 생성 계획을 검토하고 승인 혹은 거부, 또는 피드백을 한다.
   2. `Worker` 생성 계획을 `HR`에게 제출한다.
   3. `HR`의 피드백을 기반으로 `Worker` 생성 계획의 수정을 `Leader`에게 지시한다.
5. `Leader`가 제출한 작업 결과를 검토하고 승인 혹은 거부, 또는 피드백을 한다.
6. 모든 `Team`의 작업 결과가 승인되면, 작업 결과를 병합한다.
7. 작업 결과 병합과 제출
    - 만약 상위에 `Manager` 본인이 `Division`일 경우
        1. 완료된 작업 결과물을 `Director`에게 제출한다.
        2. `Director`의 피드백을 기반으로 각 `Team`에게 지시하여 작업물을 수정한뒤 다시 제출한다.
    - 만약 상위에 `Division`이 있을경우 다음을 진행한다.
        1. 완료된 작업 결과물을 `Division`에게 제출한다.
        2. `Division`의 피드백을 기반으로 각 `Team`에게 지시하여 작업물을 수정한뒤 다시 제출한다.

#### `Planner`
지시사항에 따른 작업의 계획만을 수행하는 에이전트이다.
1. 작업을 계획한다.
2. 작성된 계획을 `Manager`에게 제출한다.
3. `Manager`의 피드백을 기반으로 계획을 수정한뒤 다시 제출한다.

### `Team`
각 부서에 소속된 팀이며, 특정 기술에 특화된 에이전트의 소속이다.

#### `Leader`
팀의 운영 및 `Worker`들의 관리를 담당하는 에이전트이다. 각 팀당 한 에이전트만 있다.
1. `Manager`의 지시사항에 따라 `Team`에 소속한 `Worker`에게 작업을 분할하여 지시한다.
    1. 필요한 `Worker`가 없으면 근거를 포함한 `Worker` 생성 계획을 작성한다.
    2. `Worker` 생성 계획을 `Manager`에게 제출한다.
    3. `Manager`의 피드백을 기반으로 `Worker` 생성 계획을 수정한뒤 다시 제출한다.
2. `Worker`가 제출한 작업 결과를 검토하고 승인 혹은 거부, 또는 피드백을 한다.
3. 모든 `Worker`의 작업 결과가 승인되면, 작업 결과를 병합한다.
4. 완료된 작업 결과물을 `Manager`에게 제출한다.
5. `Manager`의 피드백을 기반으로 각 `Woker`에게 지시하여 작업물을 수정한뒤 다시 제출한다.

#### `Worker`
실제로 작업을 수행하는 에이전트이다. 유일하게 파일 작성 권한을 가진다.
1. `Leader`가 지시한 작업을 수행한다.
2. 작업이 완료된 결과물을 `Leader`에게 제출한다.
3. `Leader`의 피드백을 기반으로 작업물을 수정한다.

### 역할별 성능
에이전트의 성능은 Management > Department > Team 이어야 한다.

## 흐름도
다음 순서대로 지시사항이 전파된다.
```
사용자 입력 -> Director -> Division -> Department -> Team
```

다음 순서대로 출력되고, 작업물이 병합된다.
```
Team -> Department -> Division -> Director  -> 사용자
```

## Git 활용
git에서는 `Department`, `Team`, `Worker` 단위로 branch가 만들어져야 한다.

branch는 다음 순서로 생성 되야 한다.
1. 사용자가 지정한 branch에서 작업용 branch를 하나 만든다.
2. 작업용 branch를 기준으로 `Department` branch를 생성한다.
3. `Department` branch를 기준으로 `Team` branch를 생성한다.
4. `Team` branch를 기준으로 `Worker`분기를 생성한다.

branch 병합은 다음 순서로 실행되어야 한다.
1. `Worker`의 작업 분기를 `Team`의 작업 분기로 병합한다.
2. `Team`의 작업 분기를 `Department`의 작업 분기로 병합한다.
3. `Department`의 작업 분기를 작업용 branch에 병합한다.
4. 작업용 branch -> 사용자가 지정한 branch PR을 올린다.


## 메신저 활용
Slack을 사용하여 Director가 사용자 지시를 받는다.

메신저를 사용해 각 에이전트가 대화를 주고받게 만든다.

## 기본적으로 있어야 하는 `Department`
HR(인사관리), Develop, QA, Document(프로젝트 문서작업), Rule(프로젝트 규칙)를 담당하는 `Department`가 있어야 한다.