# 재현 가능한 인수 검사

[설치 방법](13-portable-launch.md) · [프로젝트별 리드 인수인계](27-project-coordination.md)

저장소 루트에서 다음 검사를 실행한다. Windows에서는 python을 py -3.13으로 대체할 수 있다.

~~~sh
cargo build --locked
cargo test --locked
python tools/project_flow.py --bin target/debug
python tools/beta_rehearsal.py --bin target/debug
~~~

프로젝트별 장부 분리, 리드 승계, 이전 리드의 쓰기 거부, 독립 검수, 한도 소진 시 중지, 통합 실패 후 복구를 확인한다. 모의 프로바이더 검사는 실제 구독과 원격 기기의 상태를 증명하지 않는다.

운영자는 별도로 실제 클라이언트의 작업 디렉터리, 등록 기기의 재연결, 대상 운영체제에서 빌드한 실행 파일의 동작과 복귀 절차를 확인한다. 실계정과 기기별 기록은 해당 운영 환경에 보관한다.
