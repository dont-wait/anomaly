# Model Feature Enrichment

## Mục tiêu

Producer/relay cần gửi thêm các feature phục vụ model trong **cùng event** và
cùng Kafka topic hiện tại:

```text
anomaly.bank.events.v1
```

Các feature cần gửi:

- `avg_amount_7d`: số tiền giao dịch trung bình trong 7 ngày
- `tx_count_1h`: số giao dịch trong 1 giờ gần nhất
- `tx_count_24h`: số giao dịch trong 24 giờ gần nhất
- `last_tx_at`: timestamp của giao dịch trước đó
- `new_receiver`: người nhận có phải người nhận mới không
- `new_device`: thiết bị có phải thiết bị mới không

Ngoài `model_features`, model input có `ip_address` là IP nguồn do API quan sát
lúc tạo giao dịch. Consumer mock dùng `UNKNOWN` khi thiếu IP. `anomaly-service`
giữ IP có thật trong training request (`payload.ip_address`); dữ liệu cũ thiếu IP
không được bổ sung giá trị giả. Bundle hiện tại (`paysim-tabular`, cũng như bundle GATv2 cũ) chưa có feature IP nên không
đưa field này vào inference input.

`last_tx_at` dùng timestamp RFC3339, thống nhất với `occurred_at` trong event
envelope. Nếu chưa có giao dịch trước đó thì giá trị là `null`.

## Vấn đề cần tránh

Không nên xử lý mỗi giao dịch bằng cách query toàn bộ lịch sử rồi tính lại:

```text
query toàn bộ lịch sử
→ tính average 7 ngày
→ đếm giao dịch 1 giờ/24 giờ
→ tìm giao dịch gần nhất
```

Cách này làm độ trễ và chi phí tăng theo số lượng lịch sử của tài khoản.

## Ý tưởng chính

Dùng **incremental materialized feature view**. Producer duy trì một bản tóm
tắt trạng thái theo từng tài khoản nguồn. Mỗi giao dịch chỉ cần đọc một state,
tính feature từ state đó, publish event rồi cập nhật state.

```text
EventStoreDB
    ↓
Relay + Feature Enricher
    ↓
Kafka: anomaly.bank.events.v1
    ↓
Model consumer
```

Feature phải được tính từ trạng thái **trước giao dịch hiện tại**. Sau khi
Kafka xác nhận publish thành công, giao dịch hiện tại mới được đưa vào state.
Điều này tránh việc dữ liệu của giao dịch hiện tại làm sai feature đầu vào cho
chính nó.

## Storage

MongoDB là lựa chọn phù hợp vì hệ thống đã sử dụng MongoDB cho projection và
checkpoint. Không tạo Kafka topic mới cho feature state.

### Collection `model_feature_states`

Mỗi tài khoản nguồn có một document summary:

```json
{
  "_id": "source-account-id",
  "last_tx_at": "2026-10-19T10:15:00Z",
  "amount_sum_7d": 120000000,
  "tx_count_7d": 18,
  "rolling_buckets": [
    {
      "start_at": "2026-10-19T10:00:00Z",
      "amount_sum": 25000000,
      "tx_count": 2
    }
  ],
  "state_version": 42,
  "updated_at": "2026-10-19T10:30:00Z"
}
```

`rolling_buckets` dùng để loại bỏ dữ liệu đã quá 7 ngày mà không cần quét
transaction history. Mỗi bucket giữ thêm các sample timestamp trong rolling
window để xử lý chính xác cutoff theo giây và bỏ qua hoạt động xảy ra sau một
event historical đang được replay. State vẫn bị giới hạn theo rolling window,
không phải toàn bộ transaction history.

### Receiver và device history

Không nên lưu danh sách receiver/device không giới hạn trong một document. Có
thể dùng hai collection có compound unique index:

```text
model_known_receivers(account_id, receiver_account_id)
model_known_devices(account_id, device_id)
```

Producer kiểm tra sự tồn tại tại thời điểm `occurred_at` trước khi cập nhật:

- Không tồn tại receiver → `new_receiver: true`
- Không tồn tại device → `new_device: true`
- Sau khi publish thành công, thêm receiver/device vào history

Đây vẫn là point lookup theo index, không phải scan lịch sử giao dịch.

## Kafka event contract

`payload` giữ nguyên toàn bộ field và giá trị trong event banking từ EventStoreDB,
bao gồm số tài khoản, account ID, device ID và IP nguồn. Relay không hash, xóa field hay
thay đổi giá trị; `model_features` được thêm riêng ở cấp envelope.
Payload có thể chứa dữ liệu nhạy cảm: giới hạn quyền truy cập Kafka/model.
Consumer mock không log raw payload.

```json
{
  "event_id": "event-123",
  "event_type": "TransferCreated",
  "stream": "banking",
  "stream_revision": 123,
  "occurred_at": "2026-10-19T10:30:00Z",
  "schema_version": 2,
  "payload": {
    "...": "banking event gốc"
  },
  "model_features": {
    "avg_amount_7d": 6666666,
    "tx_count_1h": 2,
    "tx_count_24h": 10,
    "last_tx_at": "2026-10-19T10:15:00Z",
    "new_receiver": true,
    "new_device": false
  }
}
```

`model_features` được enrich cho `TransferCreated`, trước khi giao dịch được OTP
confirm. `TransferCompleted` không được publish lại cho model; nó chỉ dùng để
commit rolling feature state sau khi debit/credit thành công.

## Quy trình xử lý

### Event mới

1. Relay nhận `TransferCreated` từ persistent subscription của EventStoreDB.
2. Relay decode transfer và xác định source account, receiver, device.
3. Đọc `model_feature_states` và kiểm tra receiver/device history.
4. Tính sáu feature từ state hiện tại.
5. Tạo envelope có `model_features`.
6. Publish envelope vào `anomaly.bank.events.v1`.
7. ACK `TransferCreated` sau khi Kafka xác nhận.
8. Model publish scoring response vào `anomaly.bank.risk-decisions.v1`.
9. API server lưu model assessment vào `risk_decisions`; Admin Dashboard đọc
   assessment này qua snapshot API và SSE.
10. `ALLOW` tạo `TransferCompleted`; `BLOCK` tạo `TransferFailed`.
11. Chỉ sau `TransferCompleted`, relay cập nhật rolling state và receiver/device
    history.

### Risk decision retention và recovery

- Model chỉ publish assessment `ModelResponse` (`schema_version`, `event_id`,
  `transaction_id`, `occurred_at`, `scored_at`, `risk_score`, `predicted_label`,
  `threshold`, `model_version`, `feature_version`, `signature`), không gửi ALLOW/BLOCK.
  Server suy ra quyết định từ `risk_score` (`DecisionForScore`).
- API chỉ sử dụng assessment chưa finalized và có `event_id` khớp `TransferCreated`.
- Assessment được lưu duy nhất theo `transaction_id`, `model_version`,
  `feature_version`. Redelivery cùng kết quả được bỏ qua; response mâu thuẫn được park,
  không ghi đè kết quả đã nhận.
- Finalize là idempotent.
  Confirm retry thử cleanup lại; banking projector cũng finalize khi project event
  terminal, cùng MongoDB transaction với checkpoint, để khôi phục khi API crash.
- Response JSON/validation/correlation lỗi được park trong MongoDB collection
  `risk_decision_rejections` (TTL 7 ngày), định danh bằng Kafka topic/partition/offset.
  Chỉ commit Kafka offset sau khi park thành công. Lỗi storage vẫn được retry;
  rejection chỉ giữ sample giới hạn và SHA-256 digest, raw payload không được log.
  Risk response phải có HMAC hợp lệ bằng `KAFKA_RISK_DECISION_SIGNING_KEY`.
  Collection này phục vụ điều tra/replay thủ công,
  không tự động replay response lỗi.

### Event không phải `TransferCreated` hoặc `TransferCompleted`

Các event khác không được publish vào Kafka. Relay chỉ cập nhật progress và ACK
EventStoreDB để tiếp tục xử lý stream.

## At-least-once và idempotency

Kafka relay hiện dùng at-least-once delivery. Có thể xảy ra trường hợp Kafka đã
nhận message nhưng relay crash trước khi ACK EventStoreDB. Vì vậy cần lưu thêm
decision theo `event_id`, ví dụ collection:

```text
model_feature_decisions
```

Document decision lưu:

```json
{
  "_id": "event-123",
  "stream_revision": 123,
  "features": {
    "avg_amount_7d": 6666666,
    "tx_count_1h": 2,
    "tx_count_24h": 10,
    "last_tx_at": "2026-10-19T10:15:00Z",
    "new_receiver": true,
    "new_device": false
  },
  "state_applied": false
}
```

Khi retry cùng `event_id`:

1. Dùng lại decision đã lưu, không tính feature lần nữa.
2. Publish lại đúng message feature trước đó.
3. Chỉ cập nhật state nếu `state_applied` chưa được đánh dấu.

State update dùng optimistic locking theo `state_version`, tránh hai relay
đồng thời ghi đè state của nhau. Decision vẫn là khóa idempotency theo
`event_id`, tránh cộng amount và counter hai lần khi retry.

## Cache và hiệu năng

MongoDB là nguồn state bền vững. Sau này có thể thêm memory cache trong relay:

```text
Memory cache → MongoDB khi cache miss/checkpoint
MongoDB      → nguồn khôi phục sau khi relay restart
```

Không nên chỉ lưu summary trong memory vì sẽ mất state khi relay restart.

Mỗi giao dịch mục tiêu là:

```text
1 point lookup state
1 point lookup decision (idempotency)
1-2 point lookup receiver/device
1 publish Kafka
1 state update
```

Không còn query và aggregate toàn bộ transaction history cho từng giao dịch.

## Các thay đổi đã triển khai

1. Mở rộng `kafka.EventEnvelope` với `ModelFeatures`.
2. Thêm MongoDB connection/config cho `cmd/relay`.
3. Tạo feature state repository và các collection/index cần thiết.
4. Tạo feature calculator dùng rolling buckets.
5. Tạo idempotency repository theo `event_id`.
6. Enrich event trong relay trước khi gọi `producer.Publish`.
7. Chỉ ACK sau khi publish và state update hoàn tất.
8. Sửa `consumer-mock` để đọc/log `model_features`, không tự query hoặc tính
   lại lịch sử.
9. Bổ sung unit test cho rolling window, receiver/device mới và retry.

## Bootstrap và recovery state

Feature state phải được xây dựng theo thứ tự `occurred_at` của completed event,
không chỉ theo thứ tự đọc của EventStoreDB. Điều này tránh event có timestamp
cũ đến sau làm mất dữ liệu cần cho cửa sổ 1 giờ/24 giờ/7 ngày. Relay lưu tiến
độ đã xử lý trong collection
`model_feature_progress`. Khi persistent-subscription checkpoint vượt quá tiến
độ MongoDB, relay tự reset và replay state-only đến đúng checkpoint; các event
được replay không publish lại Kafka.

Có thể chạy recovery thủ công khi cần:

```bash
./relay --bootstrap-model-features
```

Phải dừng relay chính trước khi chạy lệnh này. Lệnh sẽ xóa và dựng lại state,
decision, receiver/device history từ banking stream mà không ghi message mới
vào Kafka.

`model_feature_decisions` có cleanup định kỳ nhưng chỉ xóa decision khi đồng
thời thỏa hai điều kiện: đã quá 90 ngày và `stream_revision` đã nằm dưới
checkpoint ACK của persistent subscription. Vì vậy event đã apply nhưng chưa
ACK không bị xóa idempotency marker rồi tính lại lần hai.

State update cũng giữ lại các bucket mới hơn khi một event historical đến trễ;
chỉ prune theo mốc thời gian mới nhất của state. Với live event đến sai thứ tự
quá xa, bootstrap theo `occurred_at` vẫn là cách khôi phục chính xác nhất.

`X-Device-ID` vẫn là metadata do client cung cấp và chỉ được dùng như model
signal, không phải cơ chế xác thực hoặc security control. Muốn có trusted
device thực sự cần bổ sung device registration/attestation.

Thiết kế này vẫn giữ nguyên một Kafka topic, giữ nguyên event payload gốc và
đưa phần tính feature về đúng phía producer như yêu cầu.
