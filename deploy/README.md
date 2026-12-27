# DB 기계에 설치하기

`deploy/install.sh`는 DB 기계 한 대에 PostgreSQL 16과 PostgREST를 설치하고, 이 체크아웃의 migration을 적용한다. Rocky Linux 9와 10에서 시험한다.

## 설치한다

이 저장소의 클론에서 실행한다. `<ssh host>`는 DB 기계에 들어가는 SSH 이름이고, 그 계정은 암호 없이 sudo를 쓸 수 있어야 한다.

```bash
bash deploy/push.sh <ssh host>            # HEAD를 보낸다
bash deploy/push.sh <ssh host> <commit>   # 다른 커밋을 보낸다
```

`push.sh`는 그 커밋의 파일을 기계에 다 받은 뒤에 `/opt/ssc-db`와 바꾼다. 전송이 끊기면 예전 파일이 그대로 남는다. 그다음 기계에서 `sudo bash /opt/ssc-db/deploy/install.sh`를 실행한다. 설치와 확인이 끝나면 커밋 ID를 `/opt/ssc-db/DEPLOYED_COMMIT`에 적는다. 기계에는 git이 없어도 된다.

끝에 확인 여섯 줄이 `ok`로 찍히고 `installed:`로 시작하는 줄이 나온다.

같은 명령을 다시 실행해도 된다. 이미 맞는 것은 건드리지 않고 서비스를 다시 시작하지 않는다. 새 migration이 있으면 적용하고, PostgREST가 스키마를 다시 읽게 한다.

설치가 중간에 끊겼으면 같은 명령을 다시 실행한다. PostgREST의 실행 파일, 서비스 정의, 비밀키 가운데 하나가 바뀌었는데 재시작하지 못하고 끝났다면 다음 실행이 재시작한다.

## 확인한다

```bash
# 설치된 PostgREST에 읽기 요청 여섯 개를 보낸다
sudo /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/verify.py

# 이 기계의 PostgreSQL과 PostgREST로 전체 테스트를 돌린다
sudo bash /opt/ssc-db/deploy/selftest.sh
```

`selftest.sh`는 임시 DB `ssc_test`와 포트 3999의 두 번째 PostgREST를 쓰고, 끝나면 지운다. 동아리 DB는 읽거나 쓰지 않는다.

## 설치 뒤의 상태

| 무엇 | 어디에 어떻게 |
| --- | --- |
| PostgreSQL 16 | 배포판 패키지. 클러스터는 `/var/lib/pgsql/data`, 인코딩은 UTF8, 로케일은 `C.UTF-8` |
| DB `ssc` | migration은 `postgres` 시스템 사용자가 Unix 소켓으로 적용한다 |
| PostgREST | `/usr/local/bin/postgrest`, 서비스 `ssc-postgrest`, `127.0.0.1:3000` |
| 로그인 역할 `ssc_rest` | 같은 이름의 시스템 사용자가 Unix 소켓으로 접속한다. `ssc_web`과 `web_anon`만 될 수 있다 |
| JWT 비밀키 | `/etc/ssc-db/postgrest.env`. root만 읽는다. 실행할 때마다 권한을 다시 맞춘다. 이 기계에서 만들고 화면에 찍지 않는다 |
| uv | `/usr/local/bin/uv`. 가상환경 `.venv`는 체크아웃 안에 생긴다 |
| 로컬 백업 | `/var/backups/ssc-db/local` (`0700 postgres:postgres`). 매일 03:00(`ssc-db-backup.timer`)에 덤프·행 수·권한 복구 대조 후 최근 14개 유지 |

PostgREST와 uv의 버전과 체크섬은 `install.sh` 맨 위에 있다. `tests/test_deploy_pins.py`가 개발 스택(`dev/run.sh`)과 같은 버전인지 확인한다.

- DB 비밀번호가 없다. 접속은 모두 Unix 소켓의 peer 인증이다.
- 5432와 3000은 기계 밖에서 닿지 않는다.
- PostgREST는 `ssc_ax`가 될 수 없다. ax-server는 PostgreSQL 연결로 자기 함수를 부른다 ([ADR-0001](../ADR/0001-sql-functions-are-the-contract.md)).

## 백업과 복구

`ssc-db-backup.timer`가 매일 03:00(+ 최대 10분 무작위 지연)에 `ssc-db-backup.service`를 실행한다. 서비스는 `postgres` 사용자로 `deploy/backup.sh`를 돌려 `pg_export_snapshot()`과 `pg_dump --format=custom --snapshot=...`으로 한 시점의 `.dump`, 표별 행 수·migration 목록(`.counts`), 체크섬(`.sha256`)을 `/var/backups/ssc-db/local/`에 원자적으로 기록한다. 이어서 `deploy/restore-check.sh`가 임시 DB에 복구해 행 수·migration·RLS·함수 권한·`ALTER DEFAULT PRIVILEGES`를 대조하고, 통과했을 때만 오래된 덤프를 정리해 최근 14개를 남긴다.

```bash
# 즉시 1회 백업과 복구 대조 실행
sudo systemctl start ssc-db-backup.service

# 특정 덤프 파일만 수동 복구 대조
sudo -u postgres bash /opt/ssc-db/deploy/restore-check.sh /var/backups/ssc-db/local/ssc-db-YYYYMMDDTHHMMSSZ.dump
```

### 재해 복구

새 DB 기계에서 `restore.sh`는 DB 역할을 따로 정의하지 않는다. 먼저 `deploy/install.sh`로 PostgreSQL, PostgREST, 역할(`ssc_web`, `ssc_ax`, `web_anon`, `ssc_rest`)을 세운 뒤 `restore.sh --replace`를 실행한다.

```bash
sudo bash /opt/ssc-db/deploy/install.sh
sudo bash /opt/ssc-db/deploy/restore.sh /path/to/ssc-db-YYYYMMDDTHHMMSSZ.dump --replace
```

덤프에는 DB 스키마와 데이터만 들어 있고 `/etc/ssc-db/postgrest.env`의 JWT 비밀키는 들어 있지 않다. 새 기계에서는 `install.sh`가 JWT 비밀키를 새로 만들므로 복구 뒤 사이트 쪽의 JWT 비밀키 설정도 새 값으로 맞춰야 한다.

## 이 스크립트가 하지 않는 것

- 가상머신 밖 보관처로의 암호화 반출은 아직 포함하지 않는다.
- 사이트가 PostgREST에 닿는 길을 열지 않는다. 방화벽과 SSH 설정을 바꾸지 않는다.
- JWT 비밀키를 사이트로 옮기지 않는다.

## 설치 스크립트를 시험한다

Docker가 필요하다.

```bash
bash deploy/test.sh                                    # Rocky 10
bash deploy/test.sh rockylinux/rockylinux:9-ubi-init   # Rocky 9
```

systemd가 도는 컨테이너에서 설치, 두 번째 실행, `selftest.sh`, 재시작 전에 끊긴 설치, `push.sh`(설치 스크립트가 없는 커밋, 끊긴 전송, 정상 전송), 재부팅, 다른 기계에서의 포트 확인을 차례로 한다. 컨테이너 안에서는 SELinux가 꺼져 있다. 그래서 실제 기계에서는 위의 두 확인을 따로 돌린다.
