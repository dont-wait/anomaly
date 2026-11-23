# Spec: Công nghệ Big Data cho đồ án "Phát hiện giao dịch tài chính bất thường"

## 1. Mục tiêu

Đề bài môn Big Data (đề số 7) yêu cầu: dữ liệu giao dịch ẩn danh, lưu trữ bằng HDFS, làm sạch và xử lý dữ liệu mất cân bằng bằng Spark, áp dụng Isolation Forest / Random Forest / Logistic Regression, đánh giá bằng Precision, Recall, F1 và trực quan hóa giao dịch nghi vấn.

Nhánh Big Data này chạy **song song** với pipeline GATv2, không thay thế nó:

```
raw JSONL ──► HDFS (Parquet) ──► Spark: làm sạch, chia tập, đặc trưng ──► Parquet
                                                                           │
                                          ┌────────────────────────────────┤
                                          ▼                                ▼
                               Spark MLlib: LR, RF           scikit-learn: IF, LR, RF
                                          └──────────────┬─────────────────┘
                                                         ▼
                                  chọn ngưỡng trên validation, đánh giá test
                                  → report.md/json + hình, so với GATv2
```

Không nằm trong phạm vi: thay đổi huấn luyện GATv2, đặc trưng đồ thị, Kafka/Spark Streaming, cluster nhiều node.

## 2. Vị trí code

Triển khai trong repo `GATv2` (cùng cấp `anomaly`), thư mục `bigdata/`. Repo này sở hữu raw dataset, split và báo cáo đánh giá nên so sánh công bằng với GATv2 không cần copy dữ liệu.

```
GATv2/
├── docker-compose.bigdata.yml      # HDFS 1 namenode + 1 datanode
├── requirements-bigdata.txt        # pyspark, scikit-learn, pandas, pyarrow, numpy, matplotlib, pytest
├── bigdata/
│   ├── env.sh                      # JDK 21 + thư viện native cho pip wheel trên NixOS
│   ├── config.py                   # đọc configs/bigdata.json, URI file:// hoặc hdfs://
│   ├── session.py                  # SparkSession (local[*], bộ nhớ, Arrow)
│   ├── ingest.py                   # JSONL -> Parquet
│   ├── clean_split.py              # làm sạch, join nhãn, chia train/val/test
│   ├── features.py                 # đặc trưng nhân quả bằng Window
│   ├── parity.py                   # đối chiếu với tensor NumPy của GATv2
│   ├── models_spark.py             # MLlib LogisticRegression, RandomForest
│   ├── models_sklearn.py           # IsolationForest, LogisticRegression, RandomForest
│   ├── evaluate.py                 # threshold trên validation, metric, hình, báo cáo
│   └── run.py                      # CLI: ingest | prepare | features | parity | train | evaluate | all [--hdfs]
├── configs/bigdata.json
└── tests/bigdata/                  # fixture nhỏ, Spark local
```

Makefile: `bigdata-setup`, `bigdata-up`, `bigdata-down`, `bigdata-ingest`, `bigdata-prepare`, `bigdata-features`, `bigdata-parity`, `bigdata-train`, `bigdata-evaluate`, `bigdata-all`, `bigdata-all-hdfs`, `bigdata-test`.

## 3. Môi trường

| Thành phần | Phiên bản / cách cài |
|---|---|
| Python | 3.13 (PySpark chưa hỗ trợ 3.14) |
| JDK | 21 (`nix shell nixpkgs#jdk21`, được bọc trong `bigdata/env.sh`) |
| PySpark | 4.3.0 từ pip (đã kèm Spark), `local[*]`, driver 4g |
| scikit-learn, pandas (<3), pyarrow, matplotlib | Isolation Forest, đọc/ghi Parquet, hình |
| HDFS | Docker `apache/hadoop:3`, 1 namenode + 1 datanode, `hdfs://localhost:9000`, UI `:9870` |
| venv | `.venv-bigdata/` (đã gitignore), tạo bằng `make bigdata-setup` |

Đường dẫn lưu trữ cấu hình bằng URI, nên đổi giữa `file://` và `hdfs://` không cần đổi code.

## 4. Luồng xử lý

### 4.1 Ingest (`ingest.py`)

- Đầu vào: `raw/events.jsonl` (1.005.469 dòng, trong đó 1.000.000 sự kiện giao dịch), `raw/labels.jsonl` (500.000 dòng) của run `contextual-v5-device/seed-20261002`.
- Chỉ giữ `aggregate_type = 'transaction'`, làm phẳng payload thành các cột (`transaction_id`, `src_acc`, `dst_acc`, `amount`, `fee`, `channel`, `transaction_type`, `device_id`, `platform`, `occurred_at`, `event_type`, `sequence`).
- Ghi Parquet snappy vào `<root>/raw/events/` và `<root>/raw/labels/`; ghi `ingest_manifest.json` (số dòng, SHA256 nguồn). Số dòng Parquet phải bằng số dòng JSONL.

### 4.2 Làm sạch và chia tập (`clean_split.py`)

1. Loại trùng theo `event_id`.
2. Kiểm tra: `amount > 0`, `type` thuộc 5 loại, `channel` thuộc {mobile, web, desktop}, timestamp hợp lệ, có tài khoản nguồn và đích. Bản ghi sai vào `prepared/rejected` kèm lý do.
3. Anti-join request với labels: thiếu nhãn → loại (`missing_label`); nhãn mồ côi được đếm riêng.
4. Mất cân bằng (2%): **không** SMOTE; dùng trọng số lớp từ train (`w₊ = 246.479 / 5.002 ≈ 49,28`), giống `pos_weight` của GATv2.

Chia tập theo ngày nguyên 50/30/20 với mốc đọc từ `splits/manifest.json` của GATv2 (nếu thiếu, tính `floor(days*0.5)`, `floor(days*0.8)` tại 00:00 +07:00). Số dòng và số bất thường phải khớp: train 251.481 / 5.002, validation 148.653 / 2.991, test 99.866 / 2.007.

### 4.3 Đặc trưng (`features.py`)

Chỉ dùng thông tin **trước** thời điểm yêu cầu. Dùng `Window.partitionBy(src_acc).orderBy(ts_micros).rangeBetween(-W, -1)`: cận trên −1 µs loại chính dòng hiện tại và mọi dòng cùng timestamp, nên các yêu cầu cùng timestamp thấy cùng một lịch sử (dùng `rangeBetween`, không dùng `rowsBetween`).

| Nhóm | Đặc trưng |
|---|---|
| Giá trị | `log_amount` |
| Thời gian | `hour_sin/cos`, `weekday_sin/cos`, `weekend` (giờ +07:00) |
| Tần suất | `log_src_request_count_{120,300,3600,86400}s` |
| Hành vi | `log_src_history_count`, `log_seconds_since_previous`, `has_previous` |
| Tham chiếu số tiền | mean 7 ngày các giao dịch **hoàn tất** cùng `src_acc` và `type`: `log_src_type_completed_mean_amount`, `log_src_type_mean_count`, `has_type_mean_history`, `log_amount_to_type_mean`, `type_mean_reference_reliable` (≥5 quan sát) |
| Người nhận, thiết bị, thói quen | `new_receiver`, `new_device`, `channel_prior_fraction`, `hour_prior_fraction`, `cold_start` (<20 request) |
| Phân loại | one-hot `type_*` (5 + unknown), `channel_*` (3 + unknown) |

Tổng 33 đặc trưng, là tập con của 58 đặc trưng GATv2 (không có lân cận chuyển khoản 10 phút, median 30 ngày, đặc trưng nút, xác thực). Vì vậy so sánh với GATv2 chỉ mang tính tham khảo.

Chuẩn hóa z-score (`mean`, `std` population) fit **chỉ trên train** cho các cột `log_*`, `channel_prior_*`, `hour_prior_*`; ghi `preprocessing.json` (kèm `class_weight_positive`). Giả định kiểm chứng ở bước 4.2: sự kiện kết quả thành công mang đúng timestamp của yêu cầu (độ lệch lớn nhất 0 µs). Pipeline từ chối chạy nếu còn giá trị null trong đặc trưng (tổng trên cửa sổ rỗng phải `coalesce` về 0).

#### Parity với engine NumPy (`parity.py`)

Chọn 5.000 request train, đưa tensor `transaction_features.npy` của GATv2 về thang gốc (`x*scale+mean`) và so với giá trị Spark trên mọi cột chung, dung sai `1e-3`. NaN tính là lệch. Lệch thì `status = mismatch` và ghi `parity_report.json`. Nếu tensor không còn (đã `make clean-data`), bỏ qua và ghi lý do.

### 4.4 Mô hình

Cùng đặc trưng, cùng trọng số lớp, cùng seed `42`.

| Mô hình | Thư viện | Ghi chú |
|---|---|---|
| Logistic Regression | Spark MLlib | `weightCol`, `maxIter=100`, `regParam=1e-4` |
| Random Forest | Spark MLlib | `numTrees=100`, `maxDepth=8`, `weightCol` |
| Logistic Regression | scikit-learn | `class_weight='balanced'`, `max_iter=500` |
| Random Forest | scikit-learn | 200 cây, `max_depth=12`, `min_samples_leaf=5`, `class_weight='balanced_subsample'` |
| Isolation Forest | scikit-learn | không dùng nhãn khi fit; 200 cây, `contamination=0.02`; điểm = `-score_samples` chuẩn hóa min–max theo train |

Spark MLlib không có Isolation Forest nên các mô hình scikit-learn chạy trên bảng đặc trưng (≈500.000 dòng) được Spark chuyển sang pandas bằng `toPandas()` qua Arrow, sắp theo `transaction_id` để thứ tự dòng không phụ thuộc nơi lưu trữ. Điểm validation/test lưu vào `scores/*.parquet`; mô hình không lưu (mỗi mô hình train 3–20 giây).

### 4.5 Đánh giá (`evaluate.py`)

- Ngưỡng chọn theo F1 cao nhất trên **validation** (hòa thì chọn ngưỡng cao hơn), cố định trước khi chấm test.
- Chỉ số trên test: Precision, Recall, F1, AP, ROC-AUC, TP/FP/FN/TN.
- `report.md/json` có bảng so sánh các mô hình và một dòng tham chiếu GATv2 (số liệu review-v2 trong config).
- Hình (matplotlib, tiếng Việt): `pr_roc.png`, `confusion_best.png`, `rf_importance.png`, `isolation_forest_scores.png`, `top_suspicious.png` (+ `top_suspicious.csv`, 20 giao dịch điểm cao nhất của mô hình tốt nhất).

## 5. Cấu hình (`configs/bigdata.json`)

Các khóa: `storage.root`, `storage.hdfs_root`, `use_hdfs`, `source`, `split_manifest`, `feature_artifacts`, `output`, `spark` (`master`, `driver_memory`, `shuffle_partitions`), `timezone`, `split`, `features` (cửa sổ 120/300/3600/86400 s, `mean_window_seconds=604800`, `amount_min_history=5`, `cold_start_min_requests=20`), `models`, `reference_gatv2`. Đường dẫn tương đối tính từ root repo GATv2. Cờ `--hdfs` bật `use_hdfs` và ghi báo cáo vào `<output>-hdfs`.

## 6. HDFS (`docker-compose.bigdata.yml`)

- `namenode` và `datanode` từ `apache/hadoop:3`, volume bền, cổng `9000` (RPC), `9870` (web UI), `replication = 1`.
- `make bigdata-up` khởi động và đợi namenode thoát safe mode; `make bigdata-down` dừng (giữ volume).
- Kiểm tra: `hdfs dfs -ls /anomaly` thấy `raw`, `prepared`, `features`.

## 7. Kiểm thử (`tests/bigdata/`)

Fixture: 700 request ngẫu nhiên trên 20 ngày, 12 tài khoản, cộng các dòng viết tay cho tài khoản `X` (timestamp trùng nhau, request cùng timestamp, bản ghi sai, bản ghi trùng).

- Làm sạch: dedupe; `bad_amount` và `missing_label` vào `rejected`; không nhãn mồ côi; độ lệch kết quả 0 µs.
- Chia tập: không giao nhau theo ngày; request cùng timestamp cùng tập.
- Đặc trưng nhân quả tính tay: `new_receiver`, `new_device`, `cold_start`, số request 120 s, khoảng cách tới request trước, mean 7 ngày, cờ reliable; hai request cùng timestamp có cùng lịch sử.
- Không phụ thuộc nhãn và tương lai: lật toàn bộ nhãn và thêm request ở cuối ngày cuối không làm đổi đặc trưng của các request cũ.
- Chuẩn hóa chỉ fit trên train; không có null.
- Cả 5 mô hình cho điểm trong [0,1]; ngưỡng chọn trên validation và không đổi khi đảo điểm test; hòa F1 chọn ngưỡng cao hơn.

Chạy: `make bigdata-test` (7 test, khoảng 30 giây). Đã thử phá bằng cách cho cửa sổ gồm dòng hiện tại: test đặc trưng báo lỗi.

## 8. Tiêu chí chấp nhận

1. `make bigdata-all` chạy hết từ raw JSONL đến báo cáo trên máy 12 nhân / 15 GB.
2. Số dòng sau làm sạch và từng tập khớp mục 4.2; không có request thiếu nhãn.
3. Parity đặc trưng đạt (hoặc ghi rõ bị bỏ qua và lý do).
4. `report.md` có P/R/F1/AP/ROC-AUC trên test cho 5 mô hình, dòng tham chiếu GATv2 và 5 hình ở mục 4.5.
5. Chạy được với `use_hdfs=true`, Parquet nằm trên HDFS và đọc lại được.
6. `make bigdata-test` xanh.

## 9. Kết quả triển khai (chạy ngày 22/11/2026)

| Tiêu chí | Kết quả |
|---|---|
| 1 | Đạt: khoảng 3 phút (ingest 13–18 s, prepare 47–63 s, features 20–31 s, parity 5–18 s, train 66–80 s, evaluate 3–6 s) |
| 2 | Đạt: 1.000.000 sự kiện, 0 bản ghi bị loại, 0 nhãn mồ côi; số dòng từng tập khớp manifest GATv2; độ lệch kết quả 0 µs |
| 3 | Đạt: 33 cột, 5.000 request, sai lệch lớn nhất 1,1e-6 |
| 4 | Đạt |
| 5 | Đạt: toàn pipeline trên HDFS 2 phút 53 giây; kết quả trùng bản local ở mọi mô hình trừ Random Forest của Spark MLlib (F1 78,66% so với 78,99%) vì MLlib nhạy với thứ tự dòng trong partition |
| 6 | Đạt: 7 test |

Kết quả trên tập test (ngưỡng chọn trên validation):

| Mô hình | Precision | Recall | F1 | AP | ROC-AUC |
|---|---:|---:|---:|---:|---:|
| Random Forest (scikit-learn) | 82,98% | 75,54% | 79,08% | 0,8842 | 0,9953 |
| Random Forest (Spark MLlib) | 78,54% | 78,77% | 78,66% | 0,8833 | 0,9952 |
| Logistic Regression (scikit-learn) | 69,15% | 74,39% | 71,68% | 0,7693 | 0,9913 |
| Logistic Regression (Spark MLlib) | 69,26% | 74,64% | 71,85% | 0,7685 | 0,9913 |
| Isolation Forest (scikit-learn) | 74,69% | 30,14% | 42,95% | 0,4238 | 0,8978 |
| GATv2 review-v2 (tham chiếu) | 94,18% | 95,07% | 94,62% | 0,9729 | 0,9995 |

Hai bản cài đặt của cùng một thuật toán (Spark và scikit-learn) cho kết quả gần nhau, đó là phép kiểm tra chéo cho pipeline đặc trưng. GATv2 vượt các mô hình cổ điển nhưng không chỉ nhờ đồ thị: GATv2 dùng 58 đặc trưng, nhánh này chỉ 33, và MLP trên 35 đặc trưng GATv2 (không đồ thị) từng đạt F1 0,9635.

## 10. Rủi ro và quyết định

- **Bộ đặc trưng nhỏ hơn GATv2:** không coi là ablation; ghi rõ trong báo cáo.
- **Bộ nhớ:** máy 15 GB, thường còn trống khoảng 4 GB. Lọc sớm ở ingest, `shuffle_partitions` thấp, driver 4g; chỉ `toPandas()` bảng đặc trưng.
- **Ngưỡng và mất cân bằng:** dùng AP và F1 thay accuracy. Isolation Forest kém hơn là kết quả hợp lệ, không chỉnh để "đẹp" hơn.
- **Dữ liệu tổng hợp:** nhãn do bộ sinh tạo nên chỉ số cao không chứng minh tổng quát hóa.
- **Báo cáo docx:** `NguyenTanSang_PhanKhacDuyThuc_v3.docx` đã dùng công nghệ Big Data làm nội dung chính, GATv2 là phần mở rộng.
