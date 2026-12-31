# ssc-db 작업 규칙

- 토큰, 실제 채널·페이지 ID, 사람 이름, 이메일, 부원 원문, 내부 IP와 MAC을 Git에 넣지 않는다. 테스트는 합성 ID만 쓴다.
- 연결 주소와 비밀번호를 출력하지 않는다. 로그인 역할과 비밀번호는 Git 밖에서 만든다.
- `main`에 직접 push하지 않는다. PR로 올린다.
- 적용한 migration 파일은 고치지 않는다. 바꿀 것이 있으면 다음 번호의 새 파일을 더하고 `migrations.lock`에 한 줄을 더한다.
- 함수는 migration에 넣지 않고 `functions/`에서 고친다. 함수를 없애거나 인자의 모양을 바꾸면 `functions/removed.sql`이 옛 함수를 `drop function if exists`로 지운다. 답의 모양을 바꾸면 새 migration이 지운다. migration이 든 커밋은 책임자의 단추로 설치할 수 없다.
- 어떤 역할에도 표 권한을 주지 않는다. 새 읽기와 쓰기는 역할별 `SECURITY DEFINER` 함수로 연다.
- 계약을 바꾸면 같은 PR에서 `ssc_db/contract.py`와 `SPEC/`의 수락 기준을 함께 바꾼다.
- 이 저장소 안에 서브모듈을 넣지 않는다. 이 저장소의 커밋을 적어 두는 곳은 세 저장소를 묶는 저장소 하나다.
- Proposed ADR과 Draft SPEC을 승인된 것처럼 적지 않는다.
- 머지 전에 `bash dev/run.sh uv run --frozen python -m unittest discover -s tests`를 돌린다.
