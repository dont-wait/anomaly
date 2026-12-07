# Anomaly Service

Kafka publisher chấm điểm rủi ro: nhận trigger `TransferCreated`, đọc event gốc +
lịch sử từ EventStoreDB, chạy inference bằng bundle mô hình local, publish kết quả
và ghi dữ liệu phục vụ retrain. Mô hình đang dùng là **Hist Gradient Boosting** trong bundle
`paysim-tabular`, được huấn luyện và chọn ngay trong service này (xem bên dưới).

## Nguồn request và history

Relay giữ nguyên payload banking khi publish Kafka, bao gồm account/device ID và
`ClientIP`. Kafka được dùng làm trigger; `anomaly-service` đọc `Record.Event` và
lịch sử trước thời điểm request trực tiếp từ EventStoreDB stream `banking`.
Cách này dùng cùng source of truth cho cả request và history. Server hiện chưa có
HTTP history API cho Python; reader có thể thay thế nếu API đó được bổ sung.
Bundle mặc định cho demo là `models/paysim-tabular-v1`, huấn luyện bằng `trainer/` trên PaySim.

## Luồng

```text
TransferCreated
  → relay publish Kafka (giữ nguyên payload banking)
  → anomaly-service consume TransferCreated
  → đọc raw request + toàn bộ transfer event trước occurredAt từ EventStoreDB
  → predictor của bundle local (paysim-tabular; bundle GATv2 cũ vẫn nạp được)
  → ký HMAC, publish assessment vào anomaly.bank.risk-decisions.v1
  → ghi JSONL + publish anomaly.model.training.v1
  → commit Kafka offset

Server consume cùng topic
  → xác minh schema + HMAC
  → lưu model assessment vào risk_decisions
  → commit offset sau khi lưu/park thành công
```

Chỉ commit offset sau khi publish risk **và** ghi training record thành công.
Nếu inference, publish risk hoặc ghi training lỗi, worker dừng trước khi đọc
message tiếp theo và giữ offset để xử lý lại sau restart (at-least-once).
Input không phải trigger được commit; trigger sai định dạng JSON/envelope được
log và bỏ qua có chủ đích. Lỗi model/history, identity không tương thích và lỗi
output không được coi là input có thể bỏ qua.

Output dùng đúng schema `ModelResponse` của server và `consumer-mock`:
`schema_version`, `event_id`, `transaction_id`, `occurred_at`, `scored_at`,
`risk_score`, `predicted_label`, `threshold`, `model_version`, `feature_version`,
`signature`, cộng `top_factors` (tùy chọn, xem bên dưới). Label đã được kiểm tra bằng `int(risk_score >= threshold)` theo
threshold của bundle. Worker không quyết định ALLOW/BLOCK: server suy ra quyết định
từ `risk_score` (`DecisionForScore`). Không sinh kết quả thay thế khi inference lỗi:
worker giữ offset và dừng để retry.

Server lưu assessment vào `risk_decisions`. `ALLOW` vẫn yêu cầu OTP hợp lệ để hoàn
tất giao dịch; `BLOCK` được xử lý theo luồng fail transfer hiện tại. Prediction gốc
vẫn được giữ trong training record.

**Thay mock:** dừng process `consumer-mock` trước khi tạo giao dịch mới để test
worker thật. Hai consumer group khác nhau đều nhận cùng event; server giữ terminal
decision nhận đầu tiên, nên không chạy mock và model thật cùng lúc. Các decision
cũ do mock tạo không được worker ghi đè; dùng giao dịch mới để verify.

## Model bundle

`MODEL_BUNDLE_PATH` trỏ tới thư mục bundle; service chọn predictor theo `family` trong `bundle.json`.
**Hãy đặt rõ** `MODEL_BUNDLE_PATH=./models/paysim-tabular-v1`. Nếu bỏ trống, service vẫn quay về bundle
`models/gatv2-1m-baseline-v1` đi kèm (giữ để tương thích). Đường dẫn tương đối tính từ thư mục chạy lệnh.

### Bundle PaySim (tabular)

Bundle `paysim-tabular` chỉ cần numpy, không cần torch. Bundle đi kèm: `models/paysim-tabular-v1`.

```env
MODEL_BUNDLE_PATH=./models/paysim-tabular-v1
```

- Mô hình: Hist Gradient Boosting (200 cây), huấn luyện bằng `trainer/` trên PaySim, chia 70/15/15 theo step, **không dùng số dư**.
  Thắng các ứng viên khác theo F1 validation (HGB 0,529; Random Forest 0,420; Logistic Regression 0,416; Isolation Forest 0,293); F1 test 55,4%, Precision 83,3%, Recall 41,5%, AP 0,648. Chi tiết trong `selection.json`. Số dư không có trong lịch sử `banking`, nên bundle dùng số dư sẽ bị từ chối khi nạp.
- Đặc trưng dựng từ `TransferCreated` và các request trước tới cùng tài khoản đích: số tiền, giờ trong ngày (UTC+7), số giao dịch
  nhận trong 1/24/168 giờ, tổng và trung bình số tiền, khoảng cách giờ tới giao dịch trước. Cửa sổ tính theo giờ và chỉ thấy các giờ
  trước giờ của request, đúng như lúc huấn luyện.
- Mọi giao dịch của app là TRANSFER nên các đặc trưng loại giao dịch cố định; số tiền VND được đưa thẳng vào mô hình
  (PaySim không nêu đơn vị tiền). Đây là mô hình minh họa trên dữ liệu mô phỏng, không phải mô hình đã hiệu chỉnh cho ngân hàng thật.
- Điểm được **neo vào ngưỡng của server**: server chặn khi `risk_score > 0.7`, còn ngưỡng tối ưu của mô hình (F1 validation) nằm ở điểm thô 0,989.
  Bundle ghi `calibration` (`raw_threshold`) và service xuất điểm đã ánh xạ đơn điệu, sao cho điểm thô ≥ ngưỡng thô đúng khi điểm xuất ≥ 0,7
  (và > 0,7 khi server quyết định BLOCK). Thứ hạng giao dịch không đổi; `predicted_label` luôn khớp quyết định của server. Không có hiệu chỉnh
  này, ngưỡng 0,7 sẽ chặn nhầm gấp nhiều lần (Precision 22% thay vì 82% trên tập test PaySim).
- Điểm là điểm có trọng số lớp, chưa phải xác suất gian lận đã hiệu chỉnh.
- `top_factors` và `scenarios` (trace-only, không ký) do `app/paysim_explain.py` sinh từ chính đầu vào của mô hình: số tiền, giờ trong ngày và lịch sử
  của tài khoản nhận. Kịch bản: `RECEIVER_BURST`, `AMOUNT_SPIKE_VS_RECEIVER`, `LARGE_TO_NEW_RECEIVER`, `LARGE_AT_NIGHT`. Ngưỡng của luật là điểm khởi đầu,
  chưa tinh chỉnh trên nhãn gian lận; lý do viết bằng tiếng Việt và trích số thật từ đầu vào của mô hình.

### Bundle GATv2 (cũ, tùy chọn)

Service vẫn nạp được bundle do repo GATv2 export (`bundle.json`, `model.pt`, `manifest.json`,
`preprocessing.json`, `node_preprocessing.json`, `nodes.json`, `selection.json`) qua `ReplayPredictor`. Cần torch,
numpy và source `GATv2/src`:

```env
MODEL_BUNDLE_PATH=./models/gatv2-1m-baseline-v1
GATV2_SRC_PATH=../../GATv2/src
MODEL_DEVICE=cpu
```

Nếu `fraud_pipeline` đã được cài trong environment, có thể bỏ `GATV2_SRC_PATH`. Các mục "Verify model thật", test weights và
benchmark bên dưới nói về bundle GATv2 cũ này. Đề tài không còn dùng GATv2 làm mô hình chính.

### Nạp tài khoản demo bất thường

`make -C server seed-paysim-demo` (cần stack Compose đang chạy) sinh và nhập 3 tài khoản: `demo.sender` (người chuyển, 500 triệu), `demo.regular` (người nhận quen, 8 giao dịch nhận trong 4 ngày qua) và `demo.newreceiver` (người nhận mới). Mật khẩu `DemoLocal@123`, CCCD `079300000001`–`079300000003`; số tài khoản được in ra khi nhập. Chuyển vài triệu tới `demo.regular` cho điểm thấp (ALLOW); chuyển số lớn tới `demo.newreceiver` cho điểm cao (BLOCK). Lịch sử kết thúc 1 giờ trước lúc nhập nên cần demo ngay sau khi nạp. Mã sinh fixture: `tools/test-data/generate_paysim_demo.py`.

### Đã chạy end-to-end (30/11/2026)

Stack `server/docker-compose.yml --profile app` + `anomaly-service` chạy trên host với `MODEL_BUNDLE_PATH=./models/paysim-tabular-v1`
(không chạy `consumer-mock`). Seed bằng `go run ./cmd/seed` (`APP_ENV=development SEED_DEMO_ENABLED=true`); đăng nhập bằng `cccdNumber`.

| Giao dịch (demo.customer chuyển) | Điểm | Kết quả |
|---|---:|---|
| 5 triệu tới `admin.staff` (đã có lịch sử nhận) | 0,0024 | ALLOW, `success` |
| 20–100 triệu tới `admin.staff` | 0,0009 | ALLOW |
| 10 triệu tới tài khoản mới chưa có lịch sử | 0,700001 | BLOCK, `failed`; alert có `topFactors` và `LARGE_TO_NEW_RECEIVER` |

`GET /api/admin/risk-assessments/transactions/{id}` trả đủ `riskScore`, `decisionReason`, `topFactors`, `scenarios` và `modelVersion = paysim-v1`; số alert chưa xử lý là 1.
Nhận xét: mô hình coi người nhận **chưa có lịch sử** là tín hiệu mạnh (ban ngày, người nhận chưa từng nhận tiền đã chạm ngưỡng), còn người nhận đã có lịch sử
thì điểm rất thấp kể cả số tiền lớn, vì PaySim không có gian lận kiểu đó ở các tài khoản đã hoạt động. Số tiền trong lý do có thể lệch 1 đơn vị do float32.

## Huấn luyện trong anomaly-service

Toàn bộ huấn luyện nằm trong gói `trainer/` của service này (không cần Spark, repo GATv2 hay kafka-learning):

```bash
pip install -e '.[train]'    # pandas, scikit-learn (torch chỉ cần nếu chạy ứng viên GATv2 tham khảo)
python -m trainer --csv /path/PS_20174392719_1491204439457_log.csv --out models/paysim-tabular-v1 --version paysim-v1
```

Luồng: đọc CSV (kiểm SHA256 và từng dòng) → chia 70/15/15 theo step → dựng đặc trưng nhân quả bằng numpy → huấn luyện
Logistic Regression, Random Forest, Hist Gradient Boosting và Isolation Forest (trainer còn chạy thêm một ứng viên GATv2 chỉ để tham khảo) → chọn mô hình
theo **F1 trên validation** (test không dùng để chọn) → xuất mô hình servable tốt nhất thành bundle numpy → kiểm tra
`app.paysim_model` tái tạo đúng điểm của scikit-learn trước khi giữ bundle. `selection.json` ghi chỉ số của mọi ứng viên.
Ứng viên nào chưa có định dạng bundle servable (như GATv2) thì `selection.json` ghi rõ và bundle vẫn là mô hình
servable tốt nhất.

## Cấu hình

Copy `.env.example` and change the values for the environment where the worker
runs. `KAFKA_BROKERS` and `EVENTSTORE_URI` must be reachable from the worker
container or process. The consumer group is shared by all worker replicas.

```env
KAFKA_BROKERS=localhost:9092
KAFKA_INPUT_TOPIC=anomaly.bank.events.v1
KAFKA_OUTPUT_TOPIC=anomaly.bank.risk-decisions.v1
KAFKA_TRAINING_TOPIC=anomaly.model.training.v1
KAFKA_CONSUMER_GROUP=ml-pipeline
KAFKA_AUTO_OFFSET_RESET=earliest
KAFKA_DELIVERY_TIMEOUT_SECONDS=30
KAFKA_RISK_DECISION_SIGNING_KEY=<shared-secret-generated-once>

MODEL_BUNDLE_PATH=./models/paysim-tabular-v1
# Chỉ cần cho bundle GATv2 cũ:
# GATV2_SRC_PATH=../../GATv2/src
MODEL_DEVICE=cpu

EVENTSTORE_URI=esdb://localhost:2113?tls=false
EVENTSTORE_STREAM=banking

TRAINING_DATA_PATH=./data/training/predictions.jsonl
TRAINING_DATA_FSYNC=true
METRICS_PORT=9100
TRAINING_DATA_MAX_BYTES=104857600
TRAINING_DATA_BACKUP_COUNT=5
```

Khi chạy trong Docker Compose của `server/`, dùng:

```env
KAFKA_BROKERS=kafka:29092
EVENTSTORE_URI=esdb://eventstore:2113?tls=false
```

### Chữ ký HMAC-SHA256

`KAFKA_RISK_DECISION_SIGNING_KEY` là shared secret HMAC, không phải chứng chỉ SSL.
Tạo một lần bằng OpenSSL:

```bash
export KAFKA_RISK_DECISION_SIGNING_KEY="$(openssl rand -hex 32)"
```

Lưu cùng giá trị này vào cấu hình riêng của model và server; không chạy lệnh tạo
key riêng cho từng bên. Trong file `.env`, đặt giá trị hex đã tạo, không đặt nguyên
chuỗi `openssl rand -hex 32` hoặc shell substitution (dotenv không chạy lệnh shell).
Không commit secret. Worker từ chối khởi động khi biến thiếu hoặc chỉ có khoảng trắng.
Key được dùng nguyên văn dưới dạng UTF-8, không decode hex, tương tự server Go.

Publisher thêm `signature` dạng hex chữ thường vào mỗi risk message:

```text
signature = HMAC-SHA256(secret_key_utf8, canonical_json_without_signature_utf8)
```

Canonical JSON theo đúng `riskassessment.CanonicalJSON` của server Go và mock:
mười field của `ModelResponse` với key sắp xếp theo alphabet, bỏ `signature` và
`top_factors` (trường tùy chọn chỉ để truy vết, không được ký).
JSON compact UTF-8, escape HTML (`<`, `>`, `&`) và U+2028/U+2029 như `encoding/json`;
số thực theo cách biểu diễn của Go (ví dụ `0.0 → 0`, `1e-07 → 1e-7`), thời gian UTC
RFC3339Nano bỏ zero thừa. Server xác minh HMAC
bằng constant-time comparison, kiểm tra metadata hợp lệ
trước khi lưu. Message unsigned, sai key, bị sửa hoặc sai schema được park vào
`risk_decision_rejections`; lỗi lưu DB không commit offset.

`tests/fixtures/model_responses.json` kiểm tra bytes canonical và chữ ký phía Python.
Training record/topic giữ prediction gốc, không có chữ ký.
HMAC không mã hóa payload và không tự chống replay; DB xử lý redelivery.

## Chạy

```bash
cd anomaly-service
cp .env.example .env
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
anomaly-ml-pipeline
```

`python -m app` và console script tự load `.env` trong thư mục hiện tại; biến môi
trường đã export sẽ được ưu tiên hơn file.

Hoặc:

```bash
python -m app
```

`METRICS_PORT` đã có trong config và các metric dưới đây đã được khai báo.
Entry point hiện chưa khởi động HTTP exporter; không dùng `/metrics` để verify
luồng decision này:

| Metric | Meaning |
| --- | --- |
| `ml_messages_total{result}` | Received messages classified as `predicted`, `ignored`, or `failed` |
| `ml_predictions_total` | Successfully published predictions |
| `ml_processing_seconds` | Message processing duration histogram |
| `ml_last_success_timestamp_seconds` | UTC Unix timestamp of the last committed message |

The Swarm autoscaler uses Kafka consumer lag as its primary signal. Prometheus
and the Kafka exporter collect that lag; CPU is not used as the scaling trigger.

Yêu cầu: Kafka, EventStoreDB và một bundle mô hình (mặc định `paysim-tabular-v1`). Không cần model HTTP
service.

Nếu chỉ chạy CPU và muốn tránh tải CUDA, cài torch từ CPU index trước:

```bash
pip install --index-url https://download.pytorch.org/whl/cpu torch
pip install -e '.[dev]'
```

## Docker image

The Dockerfile currently still copies the GATv2 source, so it expects this layout in the build context parent (only the legacy GATv2 bundle needs it at runtime):

```text
git/
├── anomaly/anomaly-service/
└── GATv2/src/fraud_pipeline/
```

Build from the `git/` directory so the image contains the matching GATv2
source. The image defaults to the legacy GATv2 bundle; set
`MODEL_BUNDLE_PATH=/app/models/paysim-tabular-v1` (for example in `ml-stack.yml`) to run the PaySim model, since the whole `models/` directory is copied. `network.host` is required in this environment because Docker's bridge
DNS cannot resolve PyPI:

```bash
cd deploy/swarm
make build-ml
```

The image installs the CPU PyTorch wheel and includes the local model bundle.
For GPU inference, use a CUDA base image and a separately tested dependency
set; do not change `MODEL_DEVICE` alone.

## Docker Swarm deployment

The ML service is deployed separately from the local API Compose stack. It does
not expose a prediction HTTP endpoint; Kafka is its input and output interface.
The stack contains:

- `ml-service`: Kafka consumer and model inference worker (PaySim tabular by default in docs; legacy GATv2 bundle if `MODEL_BUNDLE_PATH` is not overridden)
- `kafka-exporter`: exposes consumer-group lag
- `prometheus`: scrapes worker metrics and lag
- `ml-autoscaler`: calls the Docker API to change worker replicas

Build and deploy on a Swarm manager:

```bash
cd deploy/swarm
make build-ml
make build-autoscaler

export ML_KAFKA_BROKERS='<broker-ip>:9092'
export ML_KAFKA_EXPORTER_SERVER='<broker-ip>:9092'
export ML_EVENTSTORE_URI='esdb://<eventstore-ip>:2113?tls=false'
# Export KAFKA_RISK_DECISION_SIGNING_KEY using the existing shared secret first.
docker stack deploy -c ml-stack.yml ml
make services
```

The default autoscaling bounds are one to four replicas:

```bash
ML_MIN_REPLICAS=1
ML_MAX_REPLICAS=4
ML_SCALE_UP_LAG=1000
ML_SCALE_DOWN_LAG=100
AUTOSCALER_COOLDOWN_SECONDS=120
```

Set the input Kafka topic partitions to at least `ML_MAX_REPLICAS`. Kafka can
assign only one consumer in a group to each partition, so extra replicas remain
idle. The autoscaler mounts `/var/run/docker.sock` and must run on a manager
node; treat that socket as full Docker control access.

Manual scaling and logs:

```bash
make scale-up SCALE_UP_TO=3
make scale-down SCALE_DOWN_TO=1
make logs-autoscaler
```

## Verification

Chạy static/unit/contract tests từ root repo bằng Nix:

```bash
nix develop ./server
(cd anomaly-service && python -m pytest -q && ruff check app tests scripts)
(cd server && go test ./cmd/api ./internal/domain/riskassessment ./internal/infrastructure/kafka -count=1)
```

Test Go dùng payload ký bởi Python để xác minh canonical JSON/HMAC, kiểm tra
decision Python đi vào decision store, assessment chỉ ghi assessment store; unsigned/tampered
bị park và lỗi storage được trả về để không commit offset. Các test này chạy
không cần Kafka/Mongo, không chứng minh inference hoặc DB/network thật.

### Verify Kafka → server → Mongo bằng message tổng hợp

Cần API code mới đã restart/rebuild, Kafka/Mongo đang chạy, cùng signing key và
`KAFKA_OUTPUT_TOPIC` (worker) bằng `KAFKA_RISK_DECISION_TOPIC` (server). Topic mặc
định của cả hai là `anomaly.bank.risk-decisions.v1`. Khi chạy Compose, có thể
rebuild API bằng lệnh sau từ root repo (sẽ khởi động dependencies nếu cần):

```bash
docker compose --env-file server/.env -f server/docker-compose.yml --profile app up -d --build anomaly-server
```

Trong Nix shell, nạp key server hiện có (không tạo key mới riêng cho test):

```bash
set -a
source server/.env
set +a
python anomaly-service/scripts/build_verify_messages.py --output-dir /tmp/anomaly-decision-verify
```

Script tạo hai transaction ID tổng hợp: `valid.json` (score 0.98, server quyết định BLOCK), `allow.json` (score 0.08, ALLOW),
và bốn message lỗi (`tampered`, `unsigned`, `wrong-key`, `missing-score`); không ghi secret ra file
hay stdout. Đây là test contract/transport với score tổng hợp, không chạy model
và không tạo giao dịch/chuyển tiền.

Publish BLOCK hợp lệ hai lần để kiểm tra idempotency, rồi publish ALLOW cho ID khác:

```bash
for attempt in 1 2; do
  docker compose --env-file server/.env -f server/docker-compose.yml exec -T kafka \
    /opt/kafka/bin/kafka-console-producer.sh \
    --bootstrap-server kafka:29092 \
    --topic "${KAFKA_RISK_DECISION_TOPIC:-anomaly.bank.risk-decisions.v1}" \
    < /tmp/anomaly-decision-verify/valid.json
done
docker compose --env-file server/.env -f server/docker-compose.yml exec -T kafka \
  /opt/kafka/bin/kafka-console-producer.sh \
  --bootstrap-server kafka:29092 \
  --topic "${KAFKA_RISK_DECISION_TOPIC:-anomaly.bank.risk-decisions.v1}" \
  < /tmp/anomaly-decision-verify/allow.json
```

Publish các trường hợp reject:

```bash
for variant in tampered unsigned wrong-key missing-score; do
  docker compose --env-file server/.env -f server/docker-compose.yml exec -T kafka \
    /opt/kafka/bin/kafka-console-producer.sh \
    --bootstrap-server kafka:29092 \
    --topic "${KAFKA_RISK_DECISION_TOPIC:-anomaly.bank.risk-decisions.v1}" \
    < "/tmp/anomaly-decision-verify/$variant.json"
done
docker compose --env-file server/.env -f server/docker-compose.yml logs --since 5m anomaly-server
```

Kỳ vọng message hợp lệ có log `model assessment stored`, bốn message lỗi có log
`invalid model response parked`.
Lấy hai transfer ID do script in ra, rồi chạy các truy vấn tương đương SELECT
trong Mongo shell (thay placeholder; các lệnh dưới chỉ đọc):

```javascript
use anomaly
db.risk_decisions.find({transaction_id: {$in: ["<block-transfer-id>", "<allow-transfer-id>"]}})
db.risk_decisions.countDocuments({transaction_id: "<block-transfer-id>"}) // 1 dù publish hai lần
db.risk_decision_rejections.find({created_at: {$gte: new Date(Date.now() - 5*60*1000)}}, {reason: 1, topic: 1, partition: 1, offset: 1})
```

### Verify model thật

Dừng `consumer-mock`. Chạy worker với bundle mô hình (`paysim-tabular-v1`, hoặc bundle GATv2 cũ cùng dependencies của nó),
đợi worker nhận partition rồi tạo transfer mới trên app. Kiểm tra log
`assessment published`, `model assessment stored`, và
JSONL `request.payload.ip_address` (khi server quan sát được IP). Bundle hiện tại
không có feature IP: IP được giữ cho training/audit, không đưa vào input bundle.
History đưa vào model cũng bỏ `riskAssessment` để tránh feedback/leakage.
Kiểm tra `risk_decisions` có ID giao dịch mới và đúng decision. Khi confirm, ALLOW
vẫn yêu cầu OTP; BLOCK phải fail giao dịch và không debit/credit. Nếu chưa có
decision do model đang lỗi hoặc chưa xử lý, server trả `RISK_CHECK_PENDING`.

Cần dùng source `GATv2/src` có capability `distinct-account-nodes-v1` và restart
worker (hoặc rebuild ML image vì Dockerfile copy source GATv2 lúc build). Source
mới giữ mỗi ObjectID account thành node riêng và hỗ trợ request chưa có history,
vẫn dùng bundle/scaler/threshold hiện tại. Source cũ thiếu capability sẽ tiếp tục
bị guard từ chối account ngoài catalog; không bỏ guard để gộp mọi account lạ vào
`__unknown__`. Test Kafka tổng hợp không phải bằng chứng model chạy trên dữ liệu thật.

### Test weights thật với account mới, không cần Kafka/DB

Từ root repo Anomaly, dùng Nix để chạy test opt-in (cần source GATv2 đã cập nhật):

```bash
nix develop --impure --expr 'let f = builtins.getFlake (toString ./server); p = f.inputs.nixpkgs.legacyPackages.x86_64-linux; in p.mkShell { packages = [ (p.python3.withPackages (ps: with ps; [ pytest numpy torch torch-geometric ])) ]; }' --command bash -c 'cd anomaly-service && PYTHONDONTWRITEBYTECODE=1 RUN_GATV2_BUNDLE_TEST=1 python -m pytest -q tests/test_real_bundle_accounts.py'
```

Test dùng bundle đi kèm, hai ObjectID tổng hợp và history rỗng; kiểm tra node nguồn/đích
khác nhau và khác unknown, inference trả score hữu hạn, IP vẫn giữ trong training
request. Không train lại, không publish Kafka, không ghi DB và không thay decision
của giao dịch thật. Đây là bằng chứng chạy inference, chưa phải đánh giá chất lượng
phát hiện gian lận hay bằng chứng Kafka E2E.

### Benchmark inference bundle

Từ root repo Anomaly, chạy benchmark trên bundle và request tổng hợp trong Nix
shell có dependencies GATv2:

```bash
nix develop --impure --expr 'let f = builtins.getFlake (toString ./server); p = f.inputs.nixpkgs.legacyPackages.x86_64-linux; libs = [ p.stdenv.cc.cc.lib p.zlib ]; in p.mkShell { packages = [ (p.python3.withPackages (ps: with ps; [ pytest numpy torch torch-geometric ])) ] ++ libs; shellHook = "export LD_LIBRARY_PATH=${p.lib.makeLibraryPath libs}:$LD_LIBRARY_PATH"; }' --command bash -c 'cd anomaly-service && python3 scripts/benchmark_inference.py --iterations 200 --warmup 20 --device cpu'
```

Có thể đổi `--iterations`, `--warmup`, `--device`, `--bundle` hoặc `--gatv2-src`.
Benchmark khởi tạo bundle một lần, warm up rồi đo `LocalBundlePredictor.predict`;
in ra mean, p50/p95/p99 latency và throughput. Đây là benchmark inference cục bộ
trên một request với history rỗng, không bao gồm Kafka/EventStoreDB và không đại
diện cho latency online hay chất lượng phát hiện trên dữ liệu thật.

## Output Kafka

Topic: `anomaly.bank.risk-decisions.v1` (cấu hình được).

```json
{
  "schema_version": 1,
  "event_id": "<TransferCreated-event-id-from-relay>",
  "transaction_id": "aaaaaaa1-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
  "occurred_at": "2026-10-19T10:30:00.123456789Z",
  "scored_at": "2026-10-19T10:30:01.123Z",
  "risk_score": 0.9821,
  "predicted_label": 1,
  "threshold": 0.9779161810874939,
  "model_version": "gatv2-1m-baseline-v1",
  "feature_version": "schema-3-bb68f6c99a1c",
  "signature": "<64-lowercase-hex-HMAC-SHA256-characters>"
}
```

`top_factors` (tùy chọn) liệt kê tối đa 6 đầu vào bất thường của request này, mỗi
phần tử là `{"feature", "z_score"}` (đặc trưng số, độ lệch chuẩn so với trung bình
train) hoặc `{"feature", "value"}` (cờ nhị phân như `new_receiver`, `new_device` khi
bật, hoặc tỷ lệ hiếm như `channel_prior_fraction`). Mỗi phần tử còn có `reason`: một câu tiếng Việt (tối đa 200 ký tự, sinh ở
`app/reasons.py`) mô tả điều bất thường, ví dụ "Số tiền chuyển lớn hơn bình thường
(+4.2 độ lệch chuẩn)", để BE/admin đọc được mà không cần biết tên feature. Đây là mức độ *bất thường của
đầu vào*, không phải đóng góp của đặc trưng vào điểm số. Vì không được ký nên server
coi đây là dữ liệu tham khảo chưa xác minh: có thể bị sửa mà chữ ký vẫn hợp lệ, không
được dùng để ra quyết định. Server từ chối (park) message có quá 8 phần tử, thiếu
hoặc thừa số, hoặc key lạ (decoder nghiêm ngặt, `DisallowUnknownFields`).

**Thứ tự triển khai:** phải nâng cấp server (consumer) lên bản nhận `top_factors`
trước khi chạy `anomaly-service` mới. Server cũ từ chối key lạ `top_factors` và park
message thay vì lưu assessment.

### Tình huống gian lận (`scenarios`)

`top_factors` chỉ nói *đầu vào nào lệch*. `scenarios` (tùy chọn, tối đa 6) nói *mẫu gian
lận nào có vẻ đang xảy ra*, do các luật viết tay trong `app/scenarios.py` nhận diện từ
nhiều tín hiệu cùng lúc. Mỗi phần tử:

```json
{"code": "ACCOUNT_TAKEOVER", "severity": "high", "title": "Nghi chiếm đoạt tài khoản",
 "reason": "Thiết bị mới + người nhận mới + số tiền gấp 9.0 lần mức trung vị 30 ngày ...",
 "evidence": ["new_device", "new_receiver", "log_amount_to_type_median"]}
```

`code` ổn định để BE lọc/nhóm, `reason` có số thật (đã đổi ngược z-score về số lượng bằng
`mean`/`scale` trong `preprocessing.json`, xem `app/signals.py`). Worker cũng log
`scored transaction=... scenarios=CODE1,CODE2` để trace bằng log.

| Code | Mức | Điều kiện chính |
|---|---|---|
| `ACCOUNT_TAKEOVER` | high | thiết bị mới (đã có thiết bị cũ) + người nhận mới + số tiền lớn |
| `NEW_DEVICE_NEW_RECEIVER` | medium | thiết bị mới + người nhận mới, số tiền bình thường |
| `NEW_DEVICE_LARGE_AMOUNT` | medium | thiết bị mới + số tiền lớn, người nhận quen |
| `UNVERIFIED_LARGE_TRANSFER` | medium | số tiền lớn nhưng phiên chưa xác thực |
| `AMOUNT_SPIKE` | medium / high | số tiền ≥ 5 / ≥ 10 lần trung vị (hoặc trung bình) của tài khoản |
| `LARGE_AMOUNT_LOW_HISTORY` | medium | tài khoản < 20 yêu cầu, chưa có mốc so sánh, số tiền z ≥ 2 |
| `DORMANT_REACTIVATION` | medium | ≥ 30 ngày không hoạt động rồi chuyển số tiền lớn |
| `VELOCITY_BURST` | medium / high | yêu cầu trước đó: medium khi ≥ 2 trong 2 phút, ≥ 1 trong 2 phút kèm ≥ 3 trong 1 giờ, ≥ 3 trong 5 phút hoặc ≥ 8 trong 1 giờ; high khi ≥ 3 / ≥ 5 / ≥ 15 |
| `MULE_COLLECTOR` | medium / high | tài khoản nhận đã nhận từ ≥ 2 / ≥ 4 nguồn trong 10 phút |
| `PASS_THROUGH` | medium / high | số vừa nhận trong 10 phút ≥ 50% / ≥ 90% số đang chuyển |
| `MULE_RELAY` | high | nhận từ ≥ 2 nguồn rồi chuyển đi ≥ 50% số vừa nhận |
| `HABIT_DEVIATION` | low / medium | giờ ≤ 2% và kênh ≤ 5% lịch sử (không tính tài khoản mới); medium nếu người nhận mới |

"Số tiền lớn" = gấp ≥ 5 lần mốc của tài khoản khi có mốc đáng tin
(`type_amount_reference_reliable`), nếu không thì z ≥ 2 trên `log_amount`.

Lưu ý:
- Ngưỡng là giá trị khởi điểm chọn theo thang train, **chưa hiệu chỉnh trên dữ liệu gian lận
  có nhãn**. Chỉnh trong `app/scenarios.py` và cập nhật `tests/test_scenarios.py`.
- Đây là gợi ý điều tra, không phải giải thích điểm của model: một tình huống có thể khớp
  với giao dịch model chấm thấp, và ngược lại.
- Giống `top_factors`: không được ký, server chỉ kiểm hình dạng (mã `^[A-Z][A-Z0-9_]{2,47}$`,
  severity `low|medium|high`, title ≤ 80, reason ≤ 300, evidence ≤ 8 tên ≤ 64 ký tự, tối đa 8
  tình huống) và coi là dữ liệu tham khảo. Thêm tình huống mới không cần đổi server miễn
  đúng hình dạng. Server cũ vẫn từ chối key lạ `scenarios`, nên **nâng cấp server trước**.
- Cột số mã hóa "chưa có dữ liệu" bằng 0 kèm cờ (`has_previous`, ...). Cột đó bị bỏ qua khi cờ
  tắt để tài khoản mới không bị báo nhầm là "dồn dập" hay "kênh hiếm".

Server tự suy ra `decisionReason` từ `risk_score` (`DecisionReasonForScore`); bản
ghi cũ chưa có lý do được suy ra khi đọc nếu khớp với `decision` đã lưu. Admin
monitor trả `decisionReason`, `topFactors` và `scenarios` (camelCase: `zScore`, `value`, `reason`).

- Kafka key: `transaction_id:model_version:feature_version`, giống `consumer-mock`.
- `event_id` giữ nguyên ID trigger relay; `occurred_at` là thời gian của request gốc.
- `risk_score` là sigmoid của weighted-BCE logit, **không phải xác suất gian
  lận đã hiệu chỉnh**.
- `predicted_label` chỉ là kết quả đánh giá của model. Server quyết định ALLOW/BLOCK
  từ `risk_score` (`DecisionForScore`), không dùng label hay threshold của bundle.
- Server dedupe theo `transaction_id`, `model_version`, `feature_version`.

## Training data

Ghi JSONL tại `TRAINING_DATA_PATH` và publish cùng record lên
`KAFKA_TRAINING_TOPIC`.

```json
{
  "schema_version": 1,
  "recorded_at": "2026-10-19T10:30:01.123Z",
  "record_id": "sha256...",
  "event": {
    "event_id": "6d1f3f0e-5f4a-4d5f-9d1a-2b3c4d5e6f70",
    "event_type": "TransferCreated",
    "stream": "banking",
    "stream_revision": 123,
    "occurred_at": "2026-10-19T10:30:00.123456789Z",
    "schema_version": 2
  },
  "request": {
    "eventId": "6d1f3f0e-5f4a-4d5f-9d1a-2b3c4d5e6f70",
    "eventType": "TransferCreated",
    "occurredAt": "2026-10-19T10:30:00.123456789Z",
    "payload": {"...": "raw TransferCreated event from EventStoreDB"}
  },
  "response": {
    "transaction_id": "aaaaaaa1-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
    "risk_score": 0.9821,
    "predicted_label": 1,
    "threshold": 0.9517361521720886,
    "model_version": "gatv2-device-control-v1",
    "feature_version": "schema-3-0b9efd44d793"
  },
  "prediction_key": "aaaaaaa1-aaaa-4aaa-8aaa-aaaaaaaaaaa1:gatv2-device-control-v1:schema-3-0b9efd44d793"
}
```

- `record_id` ổn định theo event + request + response, dùng để dedupe khi retry.
- `event.occurred_at` lấy từ raw request `occurredAt`;
  timestamp Kafka do relay gán chỉ dùng để kiểm tra envelope đầu vào.
- JSONL dùng POSIX file lock khi repair/rotate/append. File mới và file đang mở
  được giới hạn quyền `0600`; thư mục training mới dùng `0700`. Với thư mục đã
  tồn tại, operator cần kiểm tra quyền thư mục và các backup cũ riêng.
- Nếu lần ghi trước bị ngắt, fragment JSON cuối file được truncate trước khi
  ghi tiếp; record JSON hoàn chỉnh thiếu newline được giữ nguyên và thêm newline.
- File active có giới hạn mặc định 100 MiB, giữ năm backup `.1` đến `.5`.
  Khi rotation, backup cũ nhất bị thay thế. Archive sang kho riêng nếu cần giữ
  training data lâu dài; thay đổi giới hạn bằng `TRAINING_DATA_MAX_BYTES` và
  `TRAINING_DATA_BACKUP_COUNT`. Record lớn hơn giới hạn làm worker dừng, không
  commit offset. Cần giám sát dung lượng đĩa; rotation không bảo đảm đĩa còn trống.
- Các writer dùng chung path phải dùng filesystem hỗ trợ POSIX `flock`.
  Khi chạy replica trên nhiều node với volume local, mỗi node có file training
  riêng; training topic cần retention và quyền truy cập được cấu hình riêng.
- `event` và `request` lấy từ `TransferCreated` trong EventStoreDB; request được
  bổ sung device/auth/IP từ snapshot `transfer` cùng event. `ip_address` chỉ có
  khi `ClientIP` có giá trị; không bịa IP cho dữ liệu cũ.
- Record **không phải label**. Muốn train supervised, cần join với outcome sau
  này (`TransferCompleted`, `TransferCancelled`, điều tra/chargeback...) theo
  `transaction_id`, và chỉ dùng thông tin có sau `occurred_at` làm label.
- Muốn tái tạo feature của mô hình, replay lịch sử EventStoreDB trước `occurred_at`;
  không dùng lại `response` làm feature (leakage).

## Giới hạn hiện tại

- Mỗi request đọc toàn bộ stream `banking` để lấy request + prefix. Đúng nhưng
  chưa tối ưu throughput; có thể thay bằng đọc incremental/cache sau.
- Chỉ score `TransferCreated`. Nếu muốn score lúc `TransferCompleted`, cần model
  và feature policy train theo thời điểm đó; không dùng lại model request-time.
- Kafka relay enrich `model_features` cho trigger; service này không dùng
  `model_features`, mô hình tự tính từ history.
- Chưa có DLQ. Trigger sai định dạng được log và commit; lỗi xử lý/model/history
  giữ offset và dừng worker, cần restart/giám sát. Lỗi xử lý vĩnh viễn cần được
  operator khắc phục trước khi retry, tránh restart loop.
- Output decision và HMAC bám theo consumer Go; cần cùng signing key/topic ở
  hai bên. Với bundle PaySim, Kafka E2E đã được chạy (xem mục "Đã chạy end-to-end"); bundle GATv2 cũ cần xác minh lại nếu dùng.
- Benchmark inference cục bộ dùng request tổng hợp; latency online và chất lượng
  trên dữ liệu thật chưa được kiểm chứng.
- `TRAINING_DATA_PATH` và topic training chứa account/device ID gốc (không bị
  pseudonymize) vì cần để dựng lịch sử theo tài khoản. Cần giới hạn quyền đọc, retention và mã
  hóa phù hợp; risk topic thì chỉ chứa transaction ID và kết quả model.
- Lần chạy đầu với `KAFKA_AUTO_OFFSET_RESET=earliest` sẽ replay toàn bộ topic
  input. Nếu topic đã có nhiều dữ liệu, nên đặt `latest` hoặc xóa consumer group
  trước khi chạy.
- **Account identity (bundle GATv2 cũ):** input model có `sourceAccountId`/`destinationAccountId`.
  Predictor GATv2 có capability `distinct-account-nodes-v1` dựng node account mới
  theo request + history đã validate, mỗi ID một node; không đổi ObjectID thành
  UUID training, không gộp account mới vào `__unknown__`. Bundle và scaler giữ
  nguyên. Catalog runtime không sửa `nodes.json`; graph/dynamic features vẫn dùng
  strict prior history và snapshot cutoff hiện tại. Account mới được giữ type
  account để score cold-start, không suy diễn ngày mở tài khoản từ request.
  Source cũ chưa có capability vẫn bị guard từ chối để tránh mất identity.
  Test compatibility/cold-start không chứng minh chất lượng hay calibration trên
  dữ liệu thật; vẫn cần đánh giá trước khi vận hành thực tế.
- Cấu hình local hiện dùng Kafka PLAINTEXT và EventStoreDB không TLS. Không dùng
  cấu hình này qua network không tin cậy; TLS/auth/ACL, mã hóa storage và retention
  training topic phải được chuẩn bị cho môi trường triển khai.
