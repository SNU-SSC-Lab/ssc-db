# SPEC-0003 · 요청 기록과 부원별 하루 한도

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md), [SPEC-0001](./0001-club-record-db.md)
- Owner: 저장소 책임자

## 사용자 시나리오·범위·제외 범위

- AX 서버는 부원의 AI가 부른 도구를 실행하기 전에 `ax_begin_request`를 불러 부원 활성 여부·권한·하루 한도를 검사하고 요청을 기록한 뒤, 실행이 끝나면 `ax_finish_request`로 결과를 남긴다.
- 범위: 표 세 개(`request_limits`, `tools`, `requests`. `migrations/0004_requests_and_limits.sql`), 함수 두 개(`ax_begin_request`, `ax_finish_request`. `functions/requests.sql`).
- 제외: 도구의 구현, Slack 질문 봇의 한도, 별도 정리 타이머, `op_*` 한도 관리 함수(필요하면 `functions/`에 더한다).

## 규칙

1. **한도는 묶음 단위다.** `request_limits`가 묶음별 하루 한도를 갖고, `tools`가 각 도구를 묶음에 연결한다.
   - 묶음은 `mcp`(하루 100회) 하나다. `notion_search`, `slack_search`, `records_search`, `record_read` 네 도구가 부원 한 명의 하루 100회를 함께 쓴다.
   - 예약과 기계의 상태는 PC의 명령이, GitHub는 부원 자신의 로그인이 맡는다. Slack 질문 봇은 자기 한도를 스스로 센다. 그래서 그 도구들은 `0007_tools_in_use.sql`이 지웠다.
   - **owner 이상은 세기만 하고 막지 않는다.** `used`가 `limit`을 넘을 수 있다. 묶음을 끄면 owner도 쓰지 못한다.
   - 별도 `enabled` 열은 두지 않는다. 묶음을 끄려면 `daily_limit`을 `0`으로 둔다.
2. **하루의 경계는 한국 시각(`Asia/Seoul`) 자정**이다. 쓴 횟수는 별도 카운터 표를 두지 않고 `ssc.requests`의 당일 행을 센다.
3. **활성 여부는 매 요청마다 DB에서 직접 본다.** 캐시를 쓰지 않는다.
4. **동시 요청 직렬화:** `ax_begin_request`는 해당 부원의 `ssc.members` 행을 `FOR UPDATE`로 먼저 잠근 뒤 집계하고 삽입한다. 99회를 쓴 부원이 동시에 20건을 보내도 1건만 `ok`이고 19건은 `rate_limited`다.
5. **멱등성 (`repeat`):** 같은 `p_id`가 같은 `(member_id, channel, tool)`로 다시 오면 **`outcome`이 `running`일 때도 `repeat`를 돌려준다.** 부르는 쪽은 `repeat`이면 언제나 도구를 다시 실행하지 않는다. 답을 받기 전에 죽은 요청을 다시 시도하려면 새 UUID `p_id`로 보낸다. 다른 부원·채널·도구가 이미 쓴 `p_id`에는 `id_taken`을 돌려준다.
6. **90일 보관:** 별도 정리 함수·타이머를 두지 않고 `ax_begin_request`가 호출될 때마다 90일이 지난 `requests` 행을 한 번에 최대 100건씩(`FOR UPDATE SKIP LOCKED`) 지운다.
7. **프라이버시:** `ssc.requests`에는 질문 내용이나 인자 원문을 저장하지 않는다.

## 데이터·권한 계약

- 세 표(`request_limits`, `tools`, `requests`)는 스키마 `ssc`에 두고 RLS를 켠다(정책 0개). 어떤 역할에도 표 권한을 주지 않는다.
- `channel`은 `'slack'`과 `'mcp'`만 허용한다(웹 사이트는 DB 함수를 직접 호출하며 이 기록을 지나지 않는다).
- `ax_begin_request`와 `ax_finish_request`는 `ssc_ax`만 실행할 수 있다. `ssc_web`(PostgREST), `ssc_tcad`, `PUBLIC`은 실행할 수 없다(`42501`).

## 함수 계약

| 함수 | 인자 | `result`와 부가 필드 |
| --- | --- | --- |
| `ax_begin_request` | `(p_id uuid, p_channel text, p_tool text, p_slack_user_id text default null, p_linux_account text default null)` | `p_slack_user_id`와 `p_linux_account` 중 정확히 하나만 받는다. 반환: `ok`(`member_id`, `limit_group`, `used`, `limit`, `resets_at`), `repeat`(`outcome`, `finished_at`. `running`이어도 다시 실행하지 않는다), `id_taken`, `rate_limited`(`limit_group`, `used`, `limit`, `resets_at`, 미삽입), `not_found`, `inactive`, `unknown_tool`, `forbidden`(owner 전용 도구), `bad_request`. |
| `ax_finish_request` | `(p_id uuid, p_outcome text)` | `p_outcome`은 `'ok'`, `'error'`, `'timeout'`. 반환: `ok`(`outcome`, `finished_at`), `unchanged`(`outcome`, `finished_at`, 이미 끝난 요청), `not_found`, `bad_request`. |

## 수락 기준

07의 증거는 `tests/test_contract.py`, 나머지의 증거는 `tests/test_requests.py`다. `test_requests.py`에는 이 번호가 테스트 옆에 있다.

| ID | Given / When | Then |
| --- | --- | --- |
| 01 | 부원과 owner가 도구 네 개에 모두 100번 요청하고 한 번 더 요청한다 | 부원의 101번째는 `rate_limited`다. owner의 101번째는 `ok`이고 기록은 101줄이다 |
| 02 | 한국 시각 23:59:59까지 100번 요청한 부원이 다음 날 00:00:00에 요청한다 | `ok`(`used`가 1) |
| 03 | `daily_limit`이 0인 묶음의 도구를 요청한다 | 첫 요청부터 `rate_limited`이고 행이 생기지 않는다 |
| 04 | 같은 `p_id`를 도는 중에, 끝난 뒤에, 한도에 닿은 뒤에 다시 보낸다. 다른 부원, 채널, 도구로도 보낸다 | 같은 요청은 언제나 `repeat`이고 다른 요청은 `id_taken`이다 |
| 05 | 99번 쓴 부원의 요청 20건이 같은 순간에 온다. 세 번 되풀이한다 | 한 건만 `ok`이고 19건은 `rate_limited`다. 잠금을 뺀 복사본에서는 여럿이 `ok`다 |
| 06 | 91일 지난 행 150건과 89일 지난 행 5건이 있을 때 두 번 요청한다 | 처음에 100건, 다음에 50건이 지워지고 5건은 남는다 |
| 07 | `ssc_web`과 `ssc_tcad`의 토큰으로 함수를 부르고 세 표를 읽는다 | 모두 403, code `42501` |
| 08 | 행 1,000건이 있는 DB에서 두 함수를 50번씩 부른다 | DB 안의 실행 시간 p95가 20 ms 이하다 |
