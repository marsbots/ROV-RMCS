# EXTENSION_INSTALL_TOKEN 배포 경로 (에이전트 전용)

`EXTENSION_INSTALL_TOKEN` 은 RMCS 서버(§13 Face 2 다운로드 / Face 3 REST 푸시
인증)와 Pi 차량 에이전트가 **같은 값을 각자 설정으로 보유**하는 공유 비밀이기
때문에 양쪽 프로비저닝이 필요하다. 파일럿/GCS 에는 배포하지 않는다(에이전트
전용 시크릿). 회장님이 memorise 할 값도 아니다 — 값 자체는 이 문서와 보고서에
적지 않으며, 아래 "주입 지점"에만 존재한다.

## 서버 측 (주체: mars-rmcs)

- 주입 지점: `~/apps/rmcs/.env` ( `chmod 600`, gitignore `.env` 항목으로 보호).
  시작 스크립트 `~/.openclaw/scripts/rmcs-server-start.sh` 가 서버 기동 시
  이 파일을 소싱해 환경변수로 로드한다 (launchd plist 에 이미 있는 변수가
  있으면 그쪽이 우선).
- 생성: `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` 로
  임의 생성해 주입했다 (2026-12-12, 회장님 승인 2건 중 1건).
- 미설정 시: 에이전트 대상 엔드포인트는 `503`, 설정 시 토큰 불일치 `401`,
  일치 시 정상 (Face 2 다운로드 / Face 3 REST 푸시).

## 에이전트 측 (Pi, 에이전트 전용)

Pi 에이전트(`rovops_agent`)가 같은 값을 자기 설정으로 받아야 한다. 배포
경로는 서버 설정과 **파일로만** 연결한다 — 서버가 토큰을 에이전트에게
전송하는 프로토콜은 없다(§13 계약상 에이전트는 이미 같은 값을 보유한
것으로 가정).

1. **주입 지점(에이전트)**: Pi 에이전트 컨테이너/프로세스의 환경변수
   `EXTENSION_INSTALL_TOKEN` (`agent/.env.example` 참조 패턴과 동일하게
   `agent/.env` 또는 컨테이너 env 로 주입). 코드 기본값은 없음.
2. **프로비저닝 절차**: RMCS 서버 `.env` 의 값을 안전한 채널(SFTP/scp,
   chmod 600)로 Pi 에이전트 설정 파일에 복사한다. 서버 `.env` 원본을
   절대 커밋/공유하지 않는다.
3. **교체(로테이션)**: 서버 `.env` 값 변경 → 서버 재시작(launchd kickstart)
   → Pi 에이전트 설정 동기화 → 에이전트 재시작. 두 쪽이 어긋난 구간에는
   다운로드가 `401` 로 실패하므로, 동시 교체가 원칙이다.
4. **미주입 에이전트**: `EXTENSION_INSTALL_TOKEN` 이 없으면 에이전트는
   Face 2 다운로드를 시도하지 못하고(서버도 `503`/`401` 응답), 차량
   WebSocket(face 1/3) 릴레이는 디바이스 토큰 인증이라 계속 동작한다.
