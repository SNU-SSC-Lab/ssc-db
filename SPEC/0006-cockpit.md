# SPEC-0006 · 조종석 상태·고장·제어 요청 (CP-1, CP-4)

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md), [SPEC-0001](./0001-club-record-db.md), [SPEC-0002](./0002-machine-reservations.md)
- Owner: 저장소 책임자

## 범위와 제외 범위

- 범위(CP-1): 기계별 프로그램 최신 상태, 배포 커밋, 고장 집계와 알림 피드(`migrations/0009_cockpit.sql`, `functions/cockpit.sql`). 역할 `ssc_control` 1개, 표 2개, 역할별 `SECURITY DEFINER` 함수 5개.
- 범위(CP-4): 프로그램별 허용 동작(`actions`)과 superadmin의 제어 요청·수령·완료(`migrations/0010_cockpit_requests.sql`, `functions/cockpit.sql`). 표 1개와 함수 3개(`op_control_request`, `control_take`, `control_finish`)를 더한다.
- 기존 예약 표(`ssc.machines`)와 예약 함수는 한 줄도 바꾸지 않는다.
- 제외: 기록(로그) 보기, 커밋 대조 화면(CP-5), 미리 보기·적용(CP-6), 사이트 오류 보고 함수(부를 곳이 생길 때 봇과 같은 모양으로 추가), 기계 담당 프로그램과 화면 구현.

## 표 (3개)

세 표 모두 RLS를 켜고 정책을 두지 않으며, 어떤 역할에도 표·시퀀스 권한을 주지 않는다.

1. **`ssc.cockpit_machines`** (기계별 최신 상태와 커밋, 이력 미저장)
   - `id text primary key` (`^[a-z][a-z0-9_-]{0,63}$`)
   - `name text not null` (1~200자)
   - `login text not null unique` (`^[a-z][a-z0-9_]{0,62}$`, 기계마다 다른 PostgreSQL 로그인 역할 이름)
   - `seen_at timestamptz` (`control_sync`가 마지막으로 성공한 DB `now()`. 최초 보고 전에는 `null`)
   - `commits jsonb not null default '{}'` (모듈별 커밋 객체)
   - `programs jsonb not null default '[]'` (1분마다 통째로 덮어쓰는 프로그램 목록. 빠진 프로그램은 즉시 사라짐)
   - `sort_order int not null default 100`
   - `config jsonb` (nullable. 기계가 적어 둔 커밋과 자기를 견준 결과. 견주지 않는 기계는 `null`)
   - `0009`는 처음 세 줄(`db`, `pc`, `laptop`)을, `0011`은 `worker`를 넣는다. `seen_at`은 `null`로 시작한다.
2. **`ssc.incidents`** (고장 하나 = 한 줄, 봇 알림 커서 겸용)
   - `id bigint generated always as identity primary key`
   - `revision bigint not null default nextval('ssc.incident_revision_seq')` (고장이 열리거나 횟수가 오르거나 닫힐 때마다 단조 증가)
   - `source text not null check (source in ('machine', 'bot'))`
   - `machine_id text references ssc.cockpit_machines(id)` (`source = 'machine'`일 때만 not null)
   - `kind text not null check (kind in ('program', 'machine_silent', 'module_error'))` (`source = 'machine'`이면 `program`/`machine_silent`, `'bot'`이면 `module_error`)
   - `subject text not null` (`^[a-z0-9][a-z0-9._@:/-]{0,63}$`, 프로그램 `name` · 기계 `id` · 봇 오류 키)
   - `label text not null` (1~80자), `reason text` (160자 이하 한 줄, nullable)
   - `opened_at`, `last_seen_at`, `last_event_at` (`timestamptz`), `occurrences int not null default 1`, `resolved_at timestamptz`
   - 부분 고유 인덱스: `(source, coalesce(machine_id, ''), kind, subject) where resolved_at is null` — 같은 열린 고장은 절대 두 줄이 되지 않는다.
   - 고유 인덱스 `incidents_revision_idx (revision)`, 부분 인덱스 `incidents_resolved_at_idx (resolved_at) where resolved_at is not null`.
3. **`ssc.cockpit_requests`** (CP-4 제어 요청 감사 기록과 1회 실행 큐)
   - `id bigint generated always as identity primary key`
   - `machine_id text not null references ssc.cockpit_machines(id)`
   - `program text not null` (`^[a-z0-9][a-z0-9._@-]{0,63}$`), `label text not null` (요청 당시 프로그램 표시 이름, 1~80자)
   - `action text not null check (action in ('restart', 'start', 'stop', 'run'))`
   - `reason text` (160자 이하 한 줄, nullable; `stop`은 필수)
   - `requested_by bigint not null references ssc.members(id)`, `requested_at timestamptz not null default now()`
   - `taken_at timestamptz`, `finished_at timestamptz`
   - `state text not null default 'pending' check (state in ('pending', 'taken', 'done', 'failed', 'expired', 'unanswered'))`
   - `message text` (160자 이하 한 줄, nullable)
   - 부분 고유 인덱스: `(machine_id, program) where finished_at is null` — 같은 기계·프로그램에 끝나지 않은 요청은 동시 클릭에서도 한 줄만 열린다.

## 역할과 함수 계약 (8개)

`ssc_db/contract.py`에 `"control_": {"ssc_control"}`을 둔다. `ssc_control`은 `NOLOGIN`이며 PostgREST(`ssc_rest`)는 멤버가 아니다. 기계마다 개별 `LOGIN INHERIT` 역할(Git 밖에서 생성)이 `ssc_control`에 속한다.

| 함수 | 역할 | 인자 | `result` / 권한 |
| --- | --- | --- | --- |
| `control_sync` | `ssc_control` | `p_payload jsonb` | `ok`(`now`). `session_user`와 `cockpit_machines.login`이 일치하는 기계만 갱신. 미등록 로그인은 `42501`. 기계 ID 인자 없음 |
| `control_take` | `ssc_control` | 없음 | `ok`(`request`: `{"id","program","action"}` 또는 `null`). `session_user`의 기계 요청만 오래된 순 1건 수령. 5분 지난 `pending`은 `expired`로 닫고 주지 않음 |
| `control_finish` | `ssc_control` | `p_id bigint`, `p_ok boolean`, `p_message text` | `ok` / `not_found`. 자기 기계가 `taken`한 요청을 `done` 또는 `failed`로 닫음. 같은 답을 다시 보내면 변경 없이 `ok` |
| `op_cockpit` | `ssc_web` | `p_token_hash bytea` | `ok`(`now`, `machines`, `open_incidents`, `recent_resolved`, `recent_requests`). **superadmin 전용**(`member`/`owner`/`admin`/만료 세션 모두 `42501`) |
| `op_control_request` | `ssc_web` | `p_token_hash bytea`, `p_machine text`, `p_program text`, `p_action text`, `p_reason text` | `ok`(`request`) / `busy`(`request`) / `not_allowed` / `reason_required` / `silent`. **superadmin 전용**(`42501`) |
| `ax_incidents` | `ssc_ax` | `p_after bigint`, `p_limit int` | `ok`(`incidents`). `p_limit` 1~500(밖이면 `22023`). `revision > p_after`인 고장을 `revision` 순으로 반환 |
| `ax_report_incident` | `ssc_ax` | `p_subject text`, `p_label text`, `p_reason text` | `opened` / `repeated` (`id`, `revision`, `occurrences`). `source = 'bot'` 고정 |
| `ax_resolve_incident` | `ssc_ax` | `p_subject text` | `resolved` (`id`, `revision`) / `unchanged`. `source = 'bot'` 고정 |

- **`control_sync` 입력 `p_payload`**: `taken_at`은 받지 않는다(`seen_at`은 언제나 DB `now()`).
  - `commits`(선택 object): 키 `^[a-z0-9_-]{1,32}$`, 값 `^[0-9a-f]{7,40}$`.
  - `programs`(필수 배열, 최대 100개, `name` 중복 금지): 각 원소는 `name`(`^[a-z0-9][a-z0-9._@-]{0,63}$`), `label`(정제 후 1~80자), `kind`(`'service' | 'timer'`), `status`(`'ok' | 'stopped' | 'failed' | 'unknown'`), 선택 `since`/`last_ok_at`/`next_at`(시간대가 있는 시각 문자열, 표시용이며 판단에 쓰지 않음), 선택 `reason`(정제 후 160자 이하), 선택 `actions`(`restart`/`start`/`stop`/`run`의 중복 없는 부분집합 배열, 생략·`null`이면 `[]`), 선택 `numbers`(1~4개. 키 `^[a-z][a-z0-9_]{0,31}$`, 값 0~10^12의 정수. 보이기만 하고 고장을 열지 않는다). 형식 오류는 `22023`이며 아무것도 저장하지 않는다.
  - `config`(선택 object, 16 KB 이하): `looked_at`(적어 둔 커밋을 마지막으로 읽은 시각), `recorded`(`commits`와 같은 형식), `changes`(최대 10개, `module` 중복 금지). `changes`의 각 원소는 `module`, `count`(0~100000의 정수. 셀 수 없으면 `null`), `subjects`(최대 5개, 정제 후 120자로 자름), `notes`(최대 8개, `^[a-z][a-z0-9-]{0,31}$`)다. 모르는 키는 버린다. 같은지 다른지는 DB가 정하지 않는다. 화면이 `commits`와 `recorded`를 견준다.
- **`op_cockpit` 출력**:
  - `machines`: `sort_order, id` 순. 각 항목은 `id`, `name`, `seen_at`, `silent`(bool), `silent_seconds`(정수 또는 `null`), `commits`, `config`, `programs`.
    - `programs`의 각 항목은 기존 키를 그대로 유지하고 `actions`(배열)와 `request`(`null` 또는 `{"id","action","state","reason","message","requested_at","finished_at","requested_by"}`)를 더한다. `numbers`는 기계가 보냈을 때만 있다.
  - `open_incidents`: `resolved_at is null` 전체(`opened_at desc, id desc`). 각 항목에 `machine_name` 포함.
  - `recent_resolved`: 최근 7일 내 끝난 고장 최대 50건(`resolved_at desc, id desc`).
  - `recent_requests`: 최근 제어 요청 최대 50건(`requested_at desc, id desc`). 각 항목은 `request`와 같은 8개 키에 `machine_id`, `machine_name`, `program`, `label`을 더한다.
- **`ax_incidents` 출력**: 각 항목은 `id`, `revision`, `source`, `machine_id`, `machine_name`, `kind`, `subject`, `label`, `reason`, `opened_at`, `last_seen_at`, `occurrences`, `resolved_at`. 봇은 `revision`을 커서로 두고 `id`별로 Slack 글 하나를 갱신한다(`resolved_at is not null`이면 "복구").

## 고장·무응답·제어 요청·보관·정제 규칙

1. **프로그램 고장 집계**: `status = 'failed'`이면 `(machine, machine_id, program, name)` 고장을 열거나 갱신한다. 이미 열린 고장에서는 `since`가 비어 있지 않고 기존 `last_event_at`과 달라졌을 때만 `occurrences + 1`과 새 `revision`을 부여한다. `since`가 없거나 같으면 1분 폴링 중복으로 보아 `last_seen_at`만 갱신한다.
   - `unknown`은 조회할 수 없는 상태다. 기계의 최근 보고 시각과 프로그램 목록은 갱신한다. 이 프로그램의 고장을 열거나 닫지 않으며 기존 고장의 횟수, 시각, 사유와 `revision`도 유지한다.
2. **`failed -> stopped` 처리**: 고장이던 프로그램이 `stopped`가 되면 고장을 닫는다. 운영자가 문제를 확인하고 일부러 끈 뒤에도 고장이 열려 있으면 가짜 경보가 남고, 의도치 않게 꺼진 서비스는 기계 담당이 `failed`로 올리거나 조종석의 "멈춤" 표시로 바로 드러난다. 목록에서 빠진 프로그램의 열린 고장도 닫는다.
3. **기계 3분 무응답 판단**: 단일 내부 함수 `_cockpit_settle_silence()`가 `seen_at is not null`이고 `seen_at < now() - interval '3 minutes'`인 기계에 `machine_silent` 고장을 연다(최초 보고 전에는 열지 않음). 봇의 `ax_incidents`, superadmin의 `op_cockpit`, 기계의 `control_sync` 시작 시 부른다. 그래서 아무도 보지 않을 때 끊겼다 돌아온 일도 이력에 남는다. 해당 기계의 다음 `control_sync`가 들어오면 즉시 닫힌다.
4. **잠금과 `revision` 순서**: 기계 갱신과 무응답 정산은 `cockpit_machines`를 `id` 순으로 잠근다. `incidents.revision`을 채번하는 모든 쓰기와 `ax_incidents` 읽기는 트랜잭션 권고 잠금(`pg_advisory_xact_lock`)으로 직렬화해 동시 쓰기 중 더 작은 `revision`이 빠지지 않게 한다.
5. **보내는 쪽의 약속과 `reason`/`message` 정제**: 기계 담당은 systemd 결과 낱말(`exit-code`, `timeout`, `oom-kill`과 종료 번호)로만 까닭을 만들고 로그 원문은 보내지 않는다. DB는 방어선으로 제어 문자(`U+0000`–`U+001F`, `U+007F`–`U+009F`, `U+2028`, `U+2029`)와 줄바꿈을 공백으로 바꾸고 연속 공백을 줄여 **160자**로 자른 뒤 끝 공백을 제거한다. 비면 `null`.
6. **끝난 고장 보관**: `resolved_at < now() - interval '1 year'`인 행을 `control_sync`와 `_cockpit_settle_silence`가 지운다(`machine_samples`의 30일 정리와 같은 방식). 제어 요청(`cockpit_requests`)은 누가 언제 왜 눌렀는지 감사 기록으로 남긴다.
7. **제어 요청 생명주기와 중복 방지(CP-4)**:
   - 기계가 `control_sync`로 알린 `actions` 안에 있는 동작만 허용한다. 기계가 없거나 프로그램·동작이 허용 목록에 없으면 `not_allowed`, 기계가 3분 넘게 무응답이거나 아직 보고 전이면 `silent`, `stop`에 정제된 이유가 없으면 `reason_required`. 같은 프로그램에 다른 동작의 요청이 열려 있으면 새로 만들지 않고 그 요청과 함께 `busy`.
   - 같은 `(machine_id, program)`에 끝나지 않은 요청이 있으면 새로 만들지 않고 기존 요청을 돌려준다(`cockpit_requests_open_idx` + `on conflict do nothing`).
   - `pending` 후 5분이 지나면 `expired`, `taken` 후 2분이 지나도록 `control_finish`가 없으면 읽는 쪽(`op_cockpit`, `op_control_request`)에서 `unanswered`로 표시한다. `control_take`는 5분 지난 `pending`을 `expired`로 닫고 건너뛰며, `for update skip locked`로 한 번 내준 요청은 다시 내주지 않는다. 새 요청을 넣을 때 이미 만료·무응답이 된 옛 요청은 먼저 닫아 영구 잠김을 막는다.
   - `control_finish`는 자기 기계가 `taken`한 요청만 `done`/`failed`로 닫으며, 이미 같은 상태와 문구로 닫힌 요청에 같은 답이 재전송되면 행을 바꾸지 않고 `ok`를 돌려준다.

## 수락 기준 (CP-1, CP-4)

1. 기계 A의 로그인(`session_user`)으로 `control_sync`를 부르면 기계 A만 갱신되고, 미등록 로그인은 `42501`이다.
2. `control_sync`는 `programs`를 통째로 교체하며, 빠진 프로그램과 그 열린 고장을 닫는다. `actions`를 생략해도 빈 배열로 받아 기존 기계 담당과 호환된다.
   - 처음부터 `unknown`이면 고장이 없어야 한다. `failed → unknown → unknown → ok`에서는 같은 고장이 마지막 보고에서만 닫혀야 한다.
3. 같은 고장이 반복돼도 `incidents`는 한 줄이다. `control_sync`에서는 `since`가 바뀔 때만 `occurrences`와 `revision`이 오르고 `since`가 없거나 같으면 오르지 않는다. `failed -> ok`/`stopped`로 닫힌 뒤 다시 실패하면 새 줄이 열린다.
4. `seen_at`이 3분을 넘기면 `ax_incidents` 또는 `op_cockpit` 호출 시 `machine_silent` 고장이 한 줄 열리고, 다음 `control_sync`에서 닫힌다. 최초 보고 전(`seen_at is null`) 기계는 열리지 않는다.
5. `op_cockpit`과 `op_control_request`는 `superadmin`만 통과하고 `admin`/`owner`/`member`/만료 세션은 모두 `42501`이다.
6. `ax_incidents`는 `revision > p_after`인 고장을 `revision` 순으로 빠짐없이 주고, 동시 쓰기 중에도 더 작은 `revision`을 놓치지 않는다.
7. `ax_report_incident`/`ax_resolve_incident`는 `source = 'bot'` 고장을 열고 횟수를 올리고 닫으며, `control_sync`의 `reason`과 동일하게 제어 문자·줄바꿈 제거 및 160자 절단이 적용된다.
8. 1년 넘게 끝난 고장은 정리되고, 최근 끝난 고장은 `op_cockpit`의 `recent_resolved`에 남는다.
9. `op_control_request`는 허용되지 않은 동작(`not_allowed`), 이유 없는 `stop`(`reason_required`), 무응답 기계(`silent`)를 거절하고, 두 연결이 동시에 눌러도 `(machine_id, program)`당 한 줄만 만들고 같은 요청을 돌려준다.
10. `control_take`는 자기 기계의 가장 오래된 미만료 요청 하나만 1회 수령하고 5분 지난 요청은 `expired`로 닫는다. `control_finish`는 자기 기계가 가져간 요청만 `done`/`failed`로 닫고 동일 재전송에는 멱등 `ok`를 반환하며, 2분 초과 미완료 `taken`은 읽는 쪽에서 `unanswered`로 보인다.
11. `op_cockpit`은 기존 키를 유지하면서 프로그램마다 `actions`와 `request`를, 최상위에 `recent_requests`(최대 50건)를 돌려준다.
12. 기존 예약 표와 함수는 변하지 않으며, `ssc_control`/`ssc_web`/`ssc_ax`/`ssc_tcad`는 자기 계약 함수 외 호출·표 직접 조회 시 모두 `42501`이다(`tests/test_contract.py`, `deploy/verify.py`, `deploy/backup_lib.py`).

## rollout·rollback·관측

- rollout: [SPEC-0001](./0001-club-record-db.md)의 순서를 따른다. `0008`까지 적용한 DB에도 `0009`·`0010`이 안전하게 올라가고, `0002` 덤프 복구 대조도 통과한다.
- rollback: 새 migration과 함수 파일로 고친다. 급하면 적용 전 덤프로 복구한다.
- 관측: `ssc.cockpit_machines.seen_at`, `ssc.incidents`, `ssc.cockpit_requests`.
