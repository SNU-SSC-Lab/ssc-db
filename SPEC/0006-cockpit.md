# SPEC-0006 · 컨트롤 모듈의 상태·고장·제어 요청·적용 승인 (CP-1, CP-4, CP-6)

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md), [SPEC-0001](./0001-club-record-db.md), [SPEC-0002](./0002-machine-reservations.md)
- Owner: 저장소 책임자

## 범위와 제외 범위

- 범위(CP-1): 기계별 프로그램 최신 상태, 배포 커밋, 고장 집계와 알림 피드(`migrations/0009_cockpit.sql`, `functions/cockpit.sql`). 역할 `ssc_control` 1개, 표 2개, 역할별 `SECURITY DEFINER` 함수 5개.
- 범위(CP-4): 프로그램별 허용 동작(`actions`)과 superadmin의 제어 요청·수령·완료(`migrations/0010_cockpit_requests.sql`, `functions/cockpit.sql`). 표 1개와 함수 3개(`op_control_request`, `control_take`, `control_finish`)를 더한다.
- 범위(CP-6): 기계가 보인 계획(`plan`)을 superadmin이 패스키로 승인한 기록, 기계의 수령, 적용의 상태(`run`)(`migrations/0012_cockpit_applies.sql`, `functions/cockpit.sql`). 표 1개와 함수 2개(`op_apply_request`, `control_apply_take`)를 더한다.
- 기존 예약 표(`ssc.machines`)와 예약 함수는 한 줄도 바꾸지 않는다.
- 제외: 기록(로그) 보기, 커밋 대조 화면(CP-5), 계획을 만들고 서명을 확인하고 설치하는 기계의 프로그램(`ssc-look`, `ssc-apply`), 사이트 오류 보고 함수(부를 곳이 생길 때 봇과 같은 모양으로 추가), 기계 담당 프로그램과 화면 구현.

## 표 (4개)

네 표 모두 RLS를 켜고 정책을 두지 않으며, 어떤 역할에도 표·시퀀스 권한을 주지 않는다.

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
   - `revision bigint not null default nextval('ssc.incident_revision_seq')` (고장이 열리거나 횟수나 이유가 바뀌거나 닫힐 때마다 단조 증가)
   - `source text not null check (source in ('machine', 'bot'))`
   - `machine_id text references ssc.cockpit_machines(id)` (`source = 'machine'`일 때만 not null)
   - `kind text not null check (kind in ('program', 'machine_silent', 'apply', 'module_error'))` (`source = 'machine'`이면 `program`/`machine_silent`/`apply`, `'bot'`이면 `module_error`)
   - `subject text not null` (`^[a-z0-9][a-z0-9._@:/-]{0,63}$`, 프로그램 `name` · 기계 `id` · 적용은 `apply` · 봇 오류 키)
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
4. **`ssc.cockpit_applies`** (CP-6 적용 승인. 누가 언제 무엇을 승인했는지의 기록이며 지우지 않는다)
   - `id bigint generated always as identity primary key`
   - `machine_id text not null references ssc.cockpit_machines(id)`
   - `plan_id text not null unique` (`^[0-9a-f]{32}$`, 계획의 `id`). 계획 하나에 승인은 하나다.
   - `plan text not null` (서명한 글 그대로, 2 KB 이하), `assertion jsonb not null` (브라우저가 준 서명)
   - `requested_by bigint not null references ssc.members(id)`, `requested_at timestamptz not null default now()`
   - `taken_at timestamptz`, `finished_at timestamptz`
   - `state text not null default 'pending' check (state in ('pending', 'taken', 'done', 'failed', 'refused', 'expired', 'unanswered'))`
   - `step text`, `message text` (`^[a-z][a-z0-9-]{0,31}$`, nullable, 기계가 `run`으로 말한 마지막 낱말)
   - 부분 고유 인덱스: `(machine_id) where finished_at is null` — 기계마다 열린 적용은 하나다.

## 역할과 함수 계약 (10개)

`ssc_db/contract.py`에 `"control_": {"ssc_control"}`을 둔다. `ssc_control`은 `NOLOGIN`이며 PostgREST(`ssc_rest`)는 멤버가 아니다. 기계마다 개별 `LOGIN INHERIT` 역할(Git 밖에서 생성)이 `ssc_control`에 속한다.

| 함수 | 역할 | 인자 | `result` / 권한 |
| --- | --- | --- | --- |
| `control_sync` | `ssc_control` | `p_payload jsonb` | `ok`(`now`). `session_user`와 `cockpit_machines.login`이 일치하는 기계만 갱신. 미등록 로그인은 `42501`. 기계 ID 인자 없음 |
| `control_take` | `ssc_control` | 없음 | `ok`(`request`: `{"id","program","action"}` 또는 `null`). `session_user`의 기계 요청만 오래된 순 1건 수령. 5분 지난 `pending`은 `expired`로 닫고 주지 않음 |
| `control_finish` | `ssc_control` | `p_id bigint`, `p_ok boolean`, `p_message text` | `ok` / `not_found`. 자기 기계가 `taken`한 요청을 `done` 또는 `failed`로 닫음. 같은 답을 다시 보내면 변경 없이 `ok` |
| `control_apply_take` | `ssc_control` | 없음 | `ok`(`approval`: `{"plan","assertion"}` 또는 `null`). `session_user`의 기계에 온 승인만 한 번 준다. 5분 지난 `pending`은 `expired`로 닫고 주지 않음 |
| `op_cockpit` | `ssc_web` | `p_token_hash bytea` | `ok`(`now`, `machines`, `open_incidents`, `recent_resolved`, `recent_requests`). **superadmin 전용**(`member`/`owner`/`admin`/만료 세션 모두 `42501`) |
| `op_control_request` | `ssc_web` | `p_token_hash bytea`, `p_machine text`, `p_program text`, `p_action text`, `p_reason text` | `ok`(`request`) / `busy`(`request`) / `not_allowed` / `reason_required` / `silent`. **superadmin 전용**(`42501`) |
| `op_apply_request` | `ssc_web` | `p_token_hash bytea`, `p_machine text`, `p_plan text`, `p_assertion jsonb` | `ok`(`apply`) / `busy`(`apply`) / `silent` / `changed` / `db_first`. **superadmin 전용**(`42501`) |
| `ax_incidents` | `ssc_ax` | `p_after bigint`, `p_limit int` | `ok`(`incidents`). `p_limit` 1~500(밖이면 `22023`). `revision > p_after`인 고장을 `revision` 순으로 반환 |
| `ax_report_incident` | `ssc_ax` | `p_subject text`, `p_label text`, `p_reason text` | `opened` / `repeated` (`id`, `revision`, `occurrences`). `source = 'bot'` 고정 |
| `ax_resolve_incident` | `ssc_ax` | `p_subject text` | `resolved` (`id`, `revision`) / `unchanged`. `source = 'bot'` 고정 |

- **`control_sync` 입력 `p_payload`**: `taken_at`은 받지 않는다(`seen_at`은 언제나 DB `now()`).
  - `commits`(선택 object): 키 `^[a-z0-9_-]{1,32}$`, 값 `^[0-9a-f]{7,40}$`.
  - `programs`(필수 배열, 최대 100개, `name` 중복 금지): 각 원소는 `name`(`^[a-z0-9][a-z0-9._@-]{0,63}$`), `label`(정제 후 1~80자), `kind`(`'service' | 'timer'`), `status`(`'ok' | 'stopped' | 'failed' | 'unknown'`), 선택 `since`/`last_ok_at`/`next_at`(시간대가 있는 시각 문자열, 표시용이며 판단에 쓰지 않음), 선택 `reason`(정제 후 160자 이하), 선택 `actions`(`restart`/`start`/`stop`/`run`의 중복 없는 부분집합 배열, 생략·`null`이면 `[]`), 선택 `numbers`(1~4개. 키 `^[a-z][a-z0-9_]{0,31}$`, 값 0~10^12의 정수. 보이기만 하고 고장을 열지 않는다). 형식 오류는 `22023`이며 아무것도 저장하지 않는다.
  - `config`(선택 object, 16 KB 이하): `looked_at`(적어 둔 커밋을 마지막으로 읽은 시각), `recorded`(`commits`와 같은 형식), `changes`(최대 10개, `module` 중복 금지). `changes`의 각 원소는 `module`, `count`(0~100000의 정수. 셀 수 없으면 `null`), `subjects`(최대 5개, 정제 후 120자로 자름), `notes`(최대 8개, `^[a-z][a-z0-9-]{0,31}$`)다. 모르는 키는 버린다. 같은지 다른지는 DB가 정하지 않는다. 화면이 `commits`와 `recorded`를 견준다.
    - 선택 `plan`(문자열, 인쇄할 수 있는 ASCII, 2048자 이하): 서명할 글이다. JSON 객체이고 `v`는 1, `id`는 `^[0-9a-f]{32}$`, `machine`은 기계 ID, `infra`와 `db`는 40자리 커밋, `made_at`은 시간대가 있는 시각, `from`과 `to`는 `commits`와 같은 형식이다. **글 그대로 저장하고 그대로 돌려준다.** 다시 쓰면 서명이 맞지 않는다.
    - 선택 `run`(object): 기계가 마지막 적용에 대해 하는 말이다. `id`(계획의 `id`), `state`(`'running' | 'done' | 'failed' | 'refused'`), `step`(`^[a-z][a-z0-9-]{0,31}$`), `message`(`step`과 같은 형식 또는 `null`), `at`(시간대가 있는 시각).
    - 기계가 보내지 않은 `plan`과 `run`은 저장한 `config`에도 없다.
- **`op_cockpit` 출력**:
  - `machines`: `sort_order, id` 순. 각 항목은 `id`, `name`, `seen_at`, `silent`(bool), `silent_seconds`(정수 또는 `null`), `commits`, `config`, `apply`, `programs`.
    - `apply`는 그 기계의 가장 새 적용 또는 `null`이다. `id`, `plan_id`, `plan`, `state`, `step`, `message`, `requested_at`, `taken_at`, `finished_at`, `requested_by`(이름)가 있다. `assertion`은 돌려주지 않는다. `op_apply_request`의 `apply`도 같은 모양이다.
    - `programs`의 각 항목은 기존 키를 그대로 유지하고 `actions`(배열)와 `request`(`null` 또는 `{"id","action","state","reason","message","requested_at","finished_at","requested_by"}`)를 더한다. `numbers`는 기계가 보냈을 때만 있다.
  - `open_incidents`: `resolved_at is null` 전체(`opened_at desc, id desc`). 각 항목에 `machine_name` 포함.
  - `recent_resolved`: 최근 7일 내 끝난 고장 최대 50건(`resolved_at desc, id desc`).
  - `recent_requests`: 최근 제어 요청 최대 50건(`requested_at desc, id desc`). 각 항목은 `request`와 같은 8개 키에 `machine_id`, `machine_name`, `program`, `label`을 더한다.
- **`ax_incidents` 출력**: 각 항목은 `id`, `revision`, `source`, `machine_id`, `machine_name`, `kind`, `subject`, `label`, `reason`, `opened_at`, `last_seen_at`, `occurrences`, `resolved_at`. 봇은 `revision`을 커서로 두고 `id`별로 Slack 글 하나를 갱신한다(`resolved_at is not null`이면 "복구"). 새 `id`는 새 글이라서 소리가 나고, 같은 `id`의 새 `revision`은 글을 고칠 뿐이라서 소리가 나지 않는다.

## 고장·무응답·제어 요청·보관·정제 규칙

1. **프로그램 고장 집계**: `status = 'failed'`이면 `(machine, machine_id, program, name)` 고장을 열거나 갱신한다. 이미 열린 고장에서는 `since`가 비어 있지 않고 기존 `last_event_at`과 달라졌거나, 바로 앞 보고에서 이 프로그램이 `ok`였을 때 다시 난 것으로 보고 `occurrences + 1`과 새 `revision`을 부여한다. 둘 다 아니면 1분 폴링 중복이다. 이유가 바뀌었으면 새 `revision`과 함께 이유를 고치고, 같으면 `last_seen_at`만 갱신한다.
   - **`ok`가 와도 마지막 실패 보고에서 10분이 지나야 고장을 닫는다.** 원인이 남은 프로그램도 다시 켜지면 몇 분은 돈다. 그사이의 실패는 같은 고장이고 새 글을 만들지 않는다. 첫 글은 늦어지지 않는다. `resolved_at`에는 닫은 때가 아니라 마지막으로 실패가 보고된 때(`last_seen_at`)를 적는다. 봇의 고장(`module_error`), 무응답, 적용의 고장은 전과 같이 바로 닫힌다.
   - **디스크는 나빠질 때만 다시 알린다.** 이유가 `disk-full:<퍼센트>%:<가장 찬 자리>(<자리의 수>)`인 고장은 퍼센트의 십의 자리가 오르거나(81% → 90% → 100%), 십의 자리가 같으면서 찬 자리가 늘거나, 하나뿐이던 자리가 다른 자리로 바뀌면 새 고장이다. 앞의 고장은 이유를 `새 고장으로 이어짐: 81%:/data`처럼 고치고 닫는다. 그 밖의 숫자는 1분마다 오르내리므로 `revision`을 올리지 않고 이유도 두지 않는다. 그래서 디스크 고장의 이유는 지금 값이 아니라 마지막으로 알린 값이다. 지금 값은 `programs`에 있다.
   - `unknown`은 조회할 수 없는 상태다. 기계의 최근 보고 시각과 프로그램 목록은 갱신한다. 이 프로그램의 고장을 열거나 닫지 않으며 기존 고장의 횟수, 시각, 사유와 `revision`도 유지한다.
2. **`failed -> stopped` 처리**: 고장이던 프로그램이 `stopped`가 되면 고장을 바로 닫는다. 운영자가 문제를 확인하고 일부러 끈 뒤에도 고장이 열려 있으면 가짜 경보가 남고, 의도치 않게 꺼진 서비스는 기계 담당이 `failed`로 올리거나 컨트롤 모듈의 "멈춤" 표시로 바로 드러난다. 목록에서 빠진 프로그램의 열린 고장도 닫는다.
3. **기계 3분 무응답 판단**: 단일 내부 함수 `_cockpit_settle_silence()`가 `seen_at is not null`이고 `seen_at < now() - interval '3 minutes'`인 기계에 `machine_silent` 고장을 연다(최초 보고 전에는 열지 않음). 봇의 `ax_incidents`, superadmin의 `op_cockpit`, 기계의 `control_sync` 시작 시 부른다. 그래서 아무도 보지 않을 때 끊겼다 돌아온 일도 이력에 남는다. 해당 기계의 다음 `control_sync`가 들어오면 즉시 닫힌다.
4. **잠금과 `revision` 순서**: 기계 갱신과 무응답 정산은 `cockpit_machines`를 `id` 순으로 잠근다. `incidents.revision`을 채번하는 모든 쓰기와 `ax_incidents` 읽기는 트랜잭션 권고 잠금(`pg_advisory_xact_lock`)으로 직렬화해 동시 쓰기 중 더 작은 `revision`이 빠지지 않게 한다.
5. **보내는 쪽의 약속과 `reason`/`message` 정제**: 기계 담당은 systemd 결과 낱말(`exit-code`, `timeout`, `oom-kill`과 종료 번호)로만 까닭을 만들고 로그 원문은 보내지 않는다. DB는 방어선으로 제어 문자(`U+0000`–`U+001F`, `U+007F`–`U+009F`, `U+2028`, `U+2029`)와 줄바꿈을 공백으로 바꾸고 연속 공백을 줄여 **160자**로 자른 뒤 끝 공백을 제거한다. 비면 `null`.
6. **끝난 고장 보관**: `resolved_at < now() - interval '1 year'`인 행을 `control_sync`와 `_cockpit_settle_silence`가 지운다(`machine_samples`의 30일 정리와 같은 방식). 제어 요청(`cockpit_requests`)은 누가 언제 왜 눌렀는지 감사 기록으로 남긴다.
7. **제어 요청 생명주기와 중복 방지(CP-4)**:
   - 기계가 `control_sync`로 알린 `actions` 안에 있는 동작만 허용한다. 기계가 없거나 프로그램·동작이 허용 목록에 없으면 `not_allowed`, 기계가 3분 넘게 무응답이거나 아직 보고 전이면 `silent`, `stop`에 정제된 이유가 없으면 `reason_required`. 같은 프로그램에 다른 동작의 요청이 열려 있으면 새로 만들지 않고 그 요청과 함께 `busy`.
   - 같은 `(machine_id, program)`에 끝나지 않은 요청이 있으면 새로 만들지 않고 기존 요청을 돌려준다(`cockpit_requests_open_idx` + `on conflict do nothing`).
   - `pending` 후 5분이 지나면 `expired`, `taken` 후 2분이 지나도록 `control_finish`가 없으면 읽는 쪽(`op_cockpit`, `op_control_request`)에서 `unanswered`로 표시한다. `control_take`는 5분 지난 `pending`을 `expired`로 닫고 건너뛰며, `for update skip locked`로 한 번 내준 요청은 다시 내주지 않는다. 새 요청을 넣을 때 이미 만료·무응답이 된 옛 요청은 먼저 닫아 영구 잠김을 막는다.
   - `control_finish`는 자기 기계가 `taken`한 요청만 `done`/`failed`로 닫으며, 이미 같은 상태와 문구로 닫힌 요청에 같은 답이 재전송되면 행을 바꾸지 않고 `ok`를 돌려준다.
8. **적용 승인(CP-6)**:
   - **DB는 서명을 판단하지 않는다.** `assertion`은 네 칸(`credential_id`, `client_data`, `authenticator_data`, `signature`)이 모두 있고 다른 칸이 없는지, 값이 패딩 없는 base64url인지, 값의 길이가 모두 합쳐 4096자 이하인지만 본다. 열쇠는 기계의 root만 알고, 서명과 계획은 기계의 `ssc-apply`가 처음부터 다시 확인한다. 그래서 DB의 `ok`는 승인을 전한다는 뜻이지 승인이 맞다는 뜻이 아니다.
   - `op_apply_request`는 아래 순서로 답한다. 형식이 틀렸거나 계획의 `machine`이 `p_machine`이 아니면 `22023`이다.
     1. `silent`: 기계가 3분 넘게 무응답이거나 아직 보고 전이다. 모르는 기계도 같다.
     2. `busy`: 그 기계에 끝나지 않은 적용이 있다. 같은 계획을 두 번 눌러도 `busy`이고, 열린 적용을 함께 돌려준다. 두 번째 서명은 저장하지 않는다.
     3. `changed`: 기계가 지금 보이는 글과 한 글자라도 다르다. 이미 승인했던 계획도 같다. 기계는 계획 하나를 한 번만 받으므로 새 계획이 필요하다.
     4. `db_first`: 기계가 `db`가 아니고, `db` 기계의 `commits.db`가 계획의 `db`와 다르다. `db` 기계가 말한 `config.recorded`와는 견주지 않는다.
   - 상태는 `pending → taken → done | failed | refused`로 간다. `pending` 후 5분이 지나면 `expired`, `taken` 후 30분이 지나도록 끝이 없으면 `unanswered`다. `op_cockpit`, `op_apply_request`, `control_apply_take`가 부를 때 닫는다.
   - `control_sync`의 `run`은 `id`가 그 기계의 계획인 행만 옮긴다. `running`은 `taken`인 행의 `step`과 `message`만 바꾼다. 끝(`done`, `failed`, `refused`)은 `taken`과 `unanswered`를 닫으며, 끝난 행은 다시 바뀌지 않는다. 기계가 같은 `run`을 1분마다 다시 보내도 결과가 같다.
   - 이 표를 바꾸는 함수는 먼저 그 기계의 행(`cockpit_machines`)을 잠근다. 두 번 누르기, 수령, 보고가 겹쳐도 한 번에 하나만 일한다.
9. **적용의 고장(CP-6)**: `run`의 `state = 'failed'`이면 `(machine, machine_id, apply, apply)` 고장(`label`은 `구성 맞추기`, `reason`은 `step: message`)을 열고, 다음 `done`이 닫는다. `at`이 달라졌을 때만 `occurrences`와 `revision`이 오른다. `refused`와 `running`은 열지도 닫지도 않는다. 고장은 표의 행이 아니라 `run`을 따른다. 기계에서 손으로 돌린 적용은 행이 없지만 고장을 내거나 고칠 수 있기 때문이다.

## 수락 기준 (CP-1, CP-4, CP-6)

1. 기계 A의 로그인(`session_user`)으로 `control_sync`를 부르면 기계 A만 갱신되고, 미등록 로그인은 `42501`이다.
2. `control_sync`는 `programs`를 통째로 교체하며, 빠진 프로그램과 그 열린 고장을 닫는다. `actions`를 생략해도 빈 배열로 받아 기존 기계 담당과 호환된다.
   - 처음부터 `unknown`이면 고장이 없어야 한다. `failed → unknown → unknown → ok`에서는 같은 고장이 마지막 보고에서만 닫혀야 한다. 그 `ok`는 마지막 실패에서 10분이 지난 뒤의 것이다.
3. 같은 고장이 반복돼도 `incidents`는 한 줄이다. `control_sync`에서는 `since`가 바뀌거나 앞 보고가 `ok`였을 때만 `occurrences`가 오른다. 닫힌 뒤 다시 실패하면 새 줄이 열린다.
   - 5분마다 잠깐 실패하는 프로그램은 한 시간 동안 봇의 글 하나이고, 마지막 실패에서 10분 뒤에 한 번 닫힌다.
   - 디스크가 81%와 82%를 오가면 아무 소식도 없고, 다른 자리가 95%가 되거나 100%가 되면 저마다 새 글이다. 89%와 91%를 오가도 글은 늘지 않는다.
4. `seen_at`이 3분을 넘기면 `ax_incidents` 또는 `op_cockpit` 호출 시 `machine_silent` 고장이 한 줄 열리고, 다음 `control_sync`에서 닫힌다. 최초 보고 전(`seen_at is null`) 기계는 열리지 않는다.
5. `op_cockpit`과 `op_control_request`는 `superadmin`만 통과하고 `admin`/`owner`/`member`/만료 세션은 모두 `42501`이다.
6. `ax_incidents`는 `revision > p_after`인 고장을 `revision` 순으로 빠짐없이 주고, 동시 쓰기 중에도 더 작은 `revision`을 놓치지 않는다.
7. `ax_report_incident`/`ax_resolve_incident`는 `source = 'bot'` 고장을 열고 횟수를 올리고 닫으며, `control_sync`의 `reason`과 동일하게 제어 문자·줄바꿈 제거 및 160자 절단이 적용된다.
8. 1년 넘게 끝난 고장은 정리되고, 최근 끝난 고장은 `op_cockpit`의 `recent_resolved`에 남는다.
9. `op_control_request`는 허용되지 않은 동작(`not_allowed`), 이유 없는 `stop`(`reason_required`), 무응답 기계(`silent`)를 거절하고, 두 연결이 동시에 눌러도 `(machine_id, program)`당 한 줄만 만들고 같은 요청을 돌려준다.
10. `control_take`는 자기 기계의 가장 오래된 미만료 요청 하나만 1회 수령하고 5분 지난 요청은 `expired`로 닫는다. `control_finish`는 자기 기계가 가져간 요청만 `done`/`failed`로 닫고 동일 재전송에는 멱등 `ok`를 반환하며, 2분 초과 미완료 `taken`은 읽는 쪽에서 `unanswered`로 보인다.
11. `op_cockpit`은 기존 키를 유지하면서 프로그램마다 `actions`와 `request`를, 최상위에 `recent_requests`(최대 50건)를 돌려준다.
12. `control_sync`는 `plan`과 `run`이 없는 옛 기계 담당의 보고를 전과 같이 받고, 형식이 틀리면 `22023`이며 아무것도 저장하지 않는다. `plan`은 빈칸까지 그대로 `op_cockpit`과 `control_apply_take`로 나온다.
13. `op_apply_request`는 superadmin만 통과하고 `silent`, `busy`, `changed`, `db_first`를 위의 뜻으로 답한다. 두 연결이 동시에 눌러도 행은 하나이고, 그 행의 승인한 사람, 때, 글, 서명은 뒤의 클릭과 적용의 끝에도 그대로다.
14. `control_apply_take`는 자기 기계의 승인만 한 번 주고 5분 지난 승인은 `expired`로 닫는다. 동시에 불러도 한 곳만 받는다. 미등록 로그인은 `42501`이다.
15. 다른 기계가 보낸 `run`은 행을 바꾸지 않는다. `taken` 후 30분이 지나면 `unanswered`가 되어 다음 적용이 열리고, 그 뒤에 온 끝은 `unanswered`를 고친다.
16. 실패한 적용은 고장 한 줄이고 다음 `done`에서 닫힌다. 거절은 고장이 아니다. `op_cockpit`의 어디에도 `assertion`이 없다.
17. 기존 예약 표와 함수는 변하지 않으며, `ssc_control`/`ssc_web`/`ssc_ax`/`ssc_tcad`는 자기 계약 함수 외 호출·표 직접 조회 시 모두 `42501`이다(`tests/test_contract.py`, `deploy/verify.py`, `deploy/backup_lib.py`).

## rollout·rollback·관측

- rollout: [SPEC-0001](./0001-club-record-db.md)의 순서를 따른다. `0008`까지 적용한 DB에도 `0009`부터 `0012`까지가 안전하게 올라가고, `0012`는 있던 고장을 그대로 두고, `0002` 덤프 복구 대조도 통과한다.
- rollback: 새 migration과 함수 파일로 고친다. 급하면 적용 전 덤프로 복구한다.
- 관측: `ssc.cockpit_machines.seen_at`, `ssc.incidents`, `ssc.cockpit_requests`, `ssc.cockpit_applies`.
