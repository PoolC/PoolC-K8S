# 동아리방 Wi-Fi 연결 수 수집기

ipTIME AX2004BCM, 펌웨어 **14.16.6**에서 확인한 관리 화면의 무선 연결 목록을
60초마다 조회한다. PKS 내부에서 실행되며 공유기의 원격 관리나 포트 포워딩은 필요 없다.
별도 Python 패키지나 이미지 빌드 없이 Python 표준 라이브러리를 사용한다.

## 인증과 세션

공유기의 `Advanced Setup → System → Admin Setup → Configure Login Method`를
**HTTP Basic**으로 설정한다. 이 설정은 실제 공유기에 적용하고 새 클라이언트로 검증했다.
기존 설정은 Session / 미사용 만료 10분 / CAPTCHA Manual / 실패 3회였으며,
기본 계정에서는 CAPTCHA가 강제되는 안내가 있었다.

HTTP Basic에서는 각 요청에 인증 정보를 보내므로 세션 쿠키, 세션 갱신, CAPTCHA
자동 입력이 필요 없다. 쿠키를 재사용하지 않으며 리다이렉트를 따라가지 않는다.
펌웨어는 동일 출처의 `Referer`가 없으면 502를 반환하므로 함께 보낸다.

실제 기기 행이 있는 조회 경로:

```text
/cgi-bin/timepro.cgi?tmenu=iframe&smenu=macauth_pcinfo_status&bssidx=0
/cgi-bin/timepro.cgi?tmenu=iframe&smenu=macauth_pcinfo_status&bssidx=65536
```

각각 기본 2.4GHz와 5GHz SSID다. `macauth_pcinfo`는 빈 폼과 하위 iframe만
반환하므로 직접 집계하면 안 된다. 게스트 SSID/추가 AP를 사용할 경우 별도 BSS 조회가 필요하다.
공유기를 업데이트하거나 SSID 구성을 바꾸면 조회 경로와 파싱을 다시 검증한다.

관리자 비밀번호는 `wifi-occupancy-router` Secret의 `password`, 계정은 `username`이다.
Git에는 해당 클러스터·네임스페이스·Secret 이름에 귀속된 SealedSecret만 저장한다.
관리자 암호를 변경하면 SealedSecret도 갱신하고 Pod를 재시작해 새 계정을 읽게 한다.
HTTP Basic 인증 정보는 HTTP 구간에서 암호화되지 않으므로 공유기 관리는 내부망으로 한정한다.

## GitOps 배포

`bootstrap/manifests/first-party/wifi-occupancy/application.yaml`이 기존 root Application에
발견되면 `poolc-system`에 자동 동기화한다. 평문 Secret이나 Deployment를 직접 적용하지 않는다.
수집기 코드는 Kustomize ConfigMap 해시가 바뀌면 새 Pod로 교체된다.

Argo CD root의 현재 소스는 `PoolC/PoolC-K8S`, `main`, `bootstrap/manifests`다.
**로컬 변경만으로는 배포되지 않는다. main에 반영되고 Argo CD가 동기화해야 한다.**

암호 교체 시 `kubeseal --scope strict`와 PKS 컨트롤러의 공개 인증서로 암호화한다.
평문 비밀번호를 명령행 인자나 Git 파일에 넣지 않는다. 컨트롤러가 교체되어 복호화 키를
잃었다면 PKS 공개 인증서로 다시 봉인한다.

## 내부 API

```text
http://wifi-occupancy.poolc-system.svc.cluster.local:8080/occupancy
```

```json
{
  "status": "ok",
  "observedAt": "2026-12-18T06:00:00+00:00",
  "connectedDevices": 15,
  "excludedDevices": 0,
  "countedDevices": 15,
  "bands": {"2.4GHz": 1, "5GHz": 14},
  "error": null
}
```

두 대역의 MAC 중복을 제거한다. 기기 이름, IP, MAC은 응답이나 로그에 남기지 않는다.
상시 연결 기기는 `EXCLUDED_MACS`에 쉼표로 구분해 제외할 수 있다. 현재는 제외 설정이 없다.
기기 수는 사람 수가 아니며, 실제 인원과 비교해 혼잡도 임계값을 별도로 정해야 한다.
개발 중인 홈페이지 메인 배너 아래의 ‘동아리방 현황’은 연결 기기 수와 갱신 시각을 표시한다.
여유/혼잡 단계는 실제 인원과 비교해 기준을 정하기 전까지 표시하지 않는다.

## 홈페이지 연결 (dev 브랜치에서만 개발)

홈페이지 연동은 dev 브랜치에만 보관하며 운영 배포는 되돌렸다.
현재 매니페스트에는 `PUBLISH_URL`, 전송 키 마운트, 운영 전송 키 SealedSecret이 없으므로
수집기는 내부 API와 Prometheus만 제공한다. dev 브랜치도 Argo CD에 연결하지 않았다.

개발 환경에서 전송 기능을 검증할 때는 별도로 `PUBLISH_URL`과 `PUBLISH_API_KEY_FILE`을
지정한다. 대상은 개발 API의 `POST /kubernetes/occupancy`여야 하며 운영 API를 사용하지 않는다.
전송 필드는 `status`, `observedAt`, `countedDevices`뿐이다. 내부 오류와 기기 식별자는 보내지 않는다.
HTTP 리다이렉트는 따라가지 않고, 전송 실패는 다음 수집 때 재시도한다.
전송 실패가 내부 수집과 Prometheus 지표를 초기화하지 않는다.

인증은 개발 백엔드의 `KUBERNETES_API_KEY`와 일치하는 개발 전용 키를 사용해야 한다.
개발 환경의 키와 전송 설정은 아직 구성하지 않았다. 운영 SSM 키를 가져와 사용하지 않는다.
키는 마운트 파일에서 매 전송마다 읽으며 브라우저에 전달하지 않는다.

개발 중인 홈페이지는 설정된 개발 API의 `GET /poolc/occupancy`를 60초마다 조회한다.
백엔드의 단일 인스턴스 메모리에 마지막 집계만 저장하며 DB 변경은 없다.
수집 실패는 즉시 `unknown`, 전송 중단 또는 관측 시각이 3분을 넘으면 `unknown`과
`countedDevices: null`을 반환한다. 백엔드 재시작 후에도 다음 보고까지 `unknown`이다.
다중 백엔드 인스턴스로 확장할 때는 이 상태를 공용 저장소로 옮겨야 한다.

개발·검증 작업은 각 저장소의 dev 브랜치에서만 수행한다.
master/main 병합, 운영 배포, Argo CD 소스 변경은 별도 명시적 요청 없이 진행하지 않는다.

한 대역이라도 실패하거나 마지막 성공이 3분을 초과하면 HTTP 503과 `status: unknown`,
`connectedDevices: null`을 반환한다. `observedAt`은 마지막 성공 시각이며 현재 값이 아니다.
Pod의 `/healthz`는 프로세스 상태, `/readyz`는 최신 수집 성공 여부를 확인한다.
Service는 준비되지 않은 Pod에도 라우팅하여 실패 상태와 실패 지표를 계속 제공한다.

`/metrics`는 `poolc_wifi_collection_success`, `poolc_wifi_connected_devices`,
`poolc_wifi_counted_devices`, `poolc_wifi_band_devices`를 제공한다.
실패 시 기기 수 지표는 내보내지 않고 성공 여부만 0으로 표시한다.
기존 Prometheus의 selector와 일치하는 ServiceMonitor를 함께 배포한다.
수집 데이터는 메모리에만 두며 시계열 기록은 Prometheus의 기존 보존 정책을 따른다.

```sh
kubectl --context pks -n poolc-system get pods -l app.kubernetes.io/name=wifi-occupancy
kubectl --context pks -n poolc-system logs deploy/wifi-occupancy --tail=10
kubectl --context pks -n poolc-system port-forward svc/wifi-occupancy 18080:8080
curl -i http://localhost:18080/occupancy
```

현재 로컬 `pks` 토큰은 인증에 실패하지만 `ssh pks`의 서버 측 kubectl은 정상 동작한다.
필요하면 위 kubectl 명령을 SSH 서버에서 실행할 수 있다. 다른 로컬 context는 변경하지 않았다.

## 검증

```sh
python3 -B -m unittest discover -s services/wifi-occupancy/tests -v
kubectl kustomize services/wifi-occupancy/manifests
```

실제 공유기 검증은 `ROUTER_PASSWORD_FILE`에 로컬 비밀번호 파일 경로를 지정한 뒤
`python3 -B services/wifi-occupancy/manifests/collector.py --once`로 실행한다.
