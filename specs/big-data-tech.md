# Spec: Công nghệ Big Data cho đồ án "Phát hiện giao dịch tài chính bất thường"

## 1. Mục tiêu

Đề bài môn Big Data (đề số 7) yêu cầu: dữ liệu giao dịch ẩn danh, lưu trữ bằng HDFS, làm sạch và xử lý dữ liệu mất cân bằng bằng Spark, áp dụng Isolation Forest / Random Forest / Logistic Regression, đánh giá bằng Precision, Recall, F1 và trực quan hóa giao dịch nghi vấn.

Dữ liệu là **PaySim** (Kaggle, `PS_20174392719_1491204439457_log.csv`, 6.362.620 giao dịch mô phỏng trong 743 giờ). Nhánh Big Data đọc trực tiếp file CSV này, không dùng bộ dữ liệu tự sinh/hiệu chỉnh trước đây.

```
PaySim CSV ──► HDFS (Parquet) ──► Spark: kiểm tra, chia 70/15/15 theo step, đặc trưng ──► Parquet
                                                                                          │
                                                 ┌────────────────────────────────────────┤
                                                 ▼                                        ▼
                                      Spark MLlib: LR, RF                  scikit-learn: IF, LR, RF
                                                 └───────────────────┬────────────────────┘
                                                                     ▼
                                          chọn ngưỡng trên validation, đánh giá test
                                          → report.md/json + hình, so với GATv2 trên PaySim
```

Không nằm trong phạm vi: thay đổi huấn luyện GATv2, Kafka/Spark Streaming, cluster nhiều node.

## 2. Đặc điểm của PaySim ảnh hưởng thiết kế

| Đặc điểm | Hệ quả |
|---|---|
| Cột: `step, type, amount, nameOrig, oldbalanceOrg, newbalanceOrig, nameDest, oldbalanceDest, newbalanceDest, isFraud, isFlaggedFraud` | Không có id giao dịch: `transaction_id` là số thứ tự dòng (0-based) trong file |
| `step` = 1 giờ mô phỏng (1..743), không có timestamp trong step | Mọi cửa sổ tính theo step và kết thúc ở step−1; các dòng cùng step thấy cùng lịch sử |
| Gian lận 8.213 / 6.362.620 (0,13%), chỉ ở `TRANSFER` (4.097) và `CASH_OUT` (4.116) | Mất cân bằng nặng hơn nhiều so với bộ cũ (2%); dùng trọng số lớp, AP và F1 |
| 6.353.307 `nameOrig` phân biệt trên 6.362.620 dòng (6.344.009 tài khoản, tức 99,85%, chỉ xuất hiện một lần) | Lịch sử tài khoản nguồn gần như rỗng; lịch sử dựng ở phía nhận (`nameDest`, 2.722.362 giá trị) |
| `nameDest` bắt đầu bằng `M` là merchant | Đặc trưng `dest_is_merchant` |
| 16 dòng có `amount = 0` (đều là gian lận), `isFlaggedFraud` chỉ có 16 dòng | Giữ `amount ≥ 0`; không dùng `isFlaggedFraud` làm đặc trưng |
| Không có kênh, thiết bị, nền tảng | Không có đặc trưng `new_device`, `channel_*` |
| Không có dòng trùng (`duplicated()` = 0) và không có giá trị thiếu | Không dedupe: hai giao dịch giống hệt nhau vẫn là hai giao dịch |

## 3. Vị trí code

Triển khai trong repo `GATv2` (cùng cấp `anomaly`), thư mục `bigdata/`, nhánh `feat/bigdata-pipeline`.

```
GATv2/
├── docker-compose.bigdata.yml      # HDFS 1 namenode + 1 datanode
├── requirements-bigdata.txt        # pyspark, scikit-learn, pandas, pyarrow, numpy, matplotlib, pytest
├── bigdata/
│   ├── env.sh                      # JDK 21 + thư viện native cho pip wheel trên NixOS
│   ├── config.py                   # đọc configs/bigdata.json, URI file:// hoặc hdfs://
│   ├── session.py                  # SparkSession (local[*], bộ nhớ, Arrow, PYSPARK_PYTHON)
│   ├── ingest.py                   # CSV -> Parquet, transaction_id = thứ tự dòng, SHA256 nguồn
│   ├── clean_split.py              # kiểm tra, chia train/val/test theo step
│   ├── features.py                 # đặc trưng nhân quả bằng Window
│   ├── parity.py                   # đối chiếu với bản tính tay (NumPy) trên mẫu 3.000 dòng
│   ├── models_spark.py             # MLlib LogisticRegression, RandomForest
│   ├── models_sklearn.py           # IsolationForest, LogisticRegression, RandomForest
│   ├── evaluate.py                 # threshold trên validation, metric, hình, báo cáo
│   └── run.py                      # CLI: ingest | prepare | features | parity | train | evaluate | all [--hdfs]
├── configs/bigdata.json            # PaySim, có số dư trước giao dịch
├── configs/bigdata-no-balance.json # PaySim, không dùng số dư (so sánh công bằng với GATv2)
├── data/raw/paysim/PS_20174392719_1491204439457_log.csv   # tải từ Kaggle (đã gitignore)
└── tests/bigdata/                  # CSV nhỏ tổng hợp, Spark local
```

Makefile: `bigdata-setup`, `bigdata-up`, `bigdata-down`, `bigdata-ingest`, `bigdata-prepare`, `bigdata-features`, `bigdata-parity`, `bigdata-train`, `bigdata-evaluate`, `bigdata-all`, `bigdata-all-hdfs`, `bigdata-all-nobalance`, `bigdata-test`.

## 4. Môi trường

| Thành phần | Phiên bản / cách cài |
|---|---|
| Python | 3.13 (PySpark chưa hỗ trợ 3.14); `session.py` đặt `PYSPARK_PYTHON` theo driver để worker cùng phiên bản |
| JDK | 21 (`nix shell nixpkgs#jdk21`, được bọc trong `bigdata/env.sh`) |
| PySpark | 4.3.0 từ pip (đã kèm Spark), `local[*]`, driver 5g |
| scikit-learn, pandas (<3), pyarrow, matplotlib | Isolation Forest, đọc/ghi Parquet, hình |
| HDFS | Docker `apache/hadoop:3`, 1 namenode + 1 datanode, `hdfs://localhost:9000`, UI `:9870` |
| venv | `.venv-bigdata/` (đã gitignore), tạo bằng `make bigdata-setup`; hỏng khi Python trong nix store bị dọn thì xóa và tạo lại |

Đường dẫn lưu trữ cấu hình bằng URI, nên đổi giữa `file://` và `hdfs://` không cần đổi code.

## 5. Luồng xử lý

### 5.1 Ingest (`ingest.py`)

- Đầu vào: file CSV 493.534.783 byte, SHA256 `16910f90…eea6b` (kiểm tra theo `source.sha256` trong config, sai thì dừng).
- Đọc với schema cố định, chế độ `PERMISSIVE` và cột `_corrupt` để bắt dòng hỏng. Gán `transaction_id` bằng `zipWithIndex` (giữ thứ tự file).
- Ghi Parquet snappy vào `<root>/raw/transactions/`; ghi `ingest_manifest.json` (số dòng, SHA256). Số dòng Parquet phải bằng số dòng CSV trừ header.

### 5.2 Kiểm tra và chia tập (`clean_split.py`)

1. Bản ghi sai vào `prepared/rejected` kèm lý do: `malformed_row`, `bad_step` (<1), `missing_source`, `missing_destination`, `bad_amount` (null hoặc <0), `bad_type` (ngoài 5 loại), `bad_balance` (null hoặc <0), `bad_label` (ngoài 0/1).
2. Mất cân bằng (0,13%): **không** SMOTE; dùng trọng số lớp từ train (`w₊ = neg/pos`, khoảng 1.051).
3. Chia **70/15/15 theo step**: train `1..floor(743×0,70)=520`, validation `521..floor(743×0,85)=631`, test `632..743`. Cả step thuộc về một tập duy nhất nên không có rò rỉ theo thời gian.

Kết quả phải khớp pipeline độc lập trong `kafka-learning` (cùng ranh giới step): train 6.082.007 / 5.781 gian lận, validation 191.147 / 1.180, test 89.466 / 1.252 (`split_reference` trong config, `reference_match = true`). Tập test nhỏ vì các step cuối ít giao dịch; tỷ lệ gian lận test là 1,40%, cao hơn train (0,10%).

### 5.3 Đặc trưng (`features.py`)

Chỉ dùng thông tin **trước** step hiện tại: `Window.partitionBy(dst_acc).orderBy(step).rangeBetween(-W, -1)`, cận trên −1 loại mọi dòng cùng step. Không đọc nhãn, `newbalance*` hay `isFlaggedFraud`.

| Nhóm | Đặc trưng | Ghi chú |
|---|---|---|
| Giá trị, thời gian | `log_amount`, `hour_sin/cos` (giờ trong ngày = (step−1) mod 24), `dest_is_merchant` | 4 |
| Số dư trước giao dịch (`use_balances`) | `log_old_balance_orig`, `orig_balance_zero`, `log_amount_to_orig_balance` (tỷ lệ, chặn ở 100), `drains_account` (`amount ≥ oldbalanceOrg > 0`), `log_old_balance_dest`, `dest_balance_zero` | 6; chỉ `oldbalance*`, là giá trị biết trước khi giao dịch xảy ra |
| Lịch sử người nhận | `log_dst_count_{1,24,168}h`, `log_dst_history_count`, `has_dst_history`, `log_steps_since_dst_previous`, `log_dst_prior_amount_sum`, `log_dst_prior_mean_amount`, `log_amount_to_dst_mean`, `dst_mean_reference_reliable` (≥5 quan sát) | 10 |
| Phân loại | one-hot `type_*` (5 + unknown) | 6 |

Tổng 26 đặc trưng (20 khi `use_balances = false`). Chuẩn hóa z-score (`mean`, `std` population) fit **chỉ trên train** cho các cột `log_*`; ghi `preprocessing.json` (kèm `class_weight_positive`). Pipeline từ chối chạy nếu còn giá trị null trong đặc trưng.

Lý do có hai cấu hình: pipeline GATv2 trên PaySim loại toàn bộ cột số dư vì chúng là dấu vết của bộ mô phỏng (tài khoản gian lận bị rút sạch), nên so sánh công bằng phải chạy `bigdata-no-balance`. Cấu hình có số dư cho thấy kết quả khi dùng thông tin đó.

#### Parity (`parity.py`)

Chọn 3.000 giao dịch train, tính lại 10 đặc trưng lịch sử người nhận bằng NumPy (lọc `step < step hiện tại` trên toàn lịch sử của `nameDest`, không dùng cửa sổ Spark) và so với giá trị Spark sau khi đưa về thang gốc, dung sai `1e-6`. Lệch thì `status = mismatch` và ghi `parity_report.json`.

### 5.4 Mô hình

Cùng đặc trưng, cùng trọng số lớp, cùng seed `42`.

| Mô hình | Thư viện | Ghi chú |
|---|---|---|
| Logistic Regression | Spark MLlib | `weightCol`, `maxIter=100`, `regParam=1e-4` |
| Random Forest | Spark MLlib | `numTrees=100`, `maxDepth=8`, `subsamplingRate=0,3`, `weightCol` |
| Logistic Regression | scikit-learn | `class_weight='balanced'`, `max_iter=500` |
| Random Forest | scikit-learn | 100 cây, `max_depth=12`, `min_samples_leaf=5`, `max_samples=0,2`, `class_weight='balanced_subsample'` |
| Isolation Forest | scikit-learn | không dùng nhãn khi fit; 200 cây; điểm = `-score_samples`, chuẩn hóa min–max trên mẫu 500.000 dòng train |

Spark MLlib không có Isolation Forest nên các mô hình scikit-learn chạy trên bảng đặc trưng ép về `float32` rồi `toPandas()` qua Arrow (≈6,4 triệu dòng), sắp theo `transaction_id`. Điểm validation/test lưu vào `scores/*.parquet`; mô hình không lưu. `subsamplingRate` và `max_samples` giảm thời gian và bộ nhớ trên máy 15 GB.

### 5.5 Đánh giá (`evaluate.py`)

- Ngưỡng chọn theo F1 cao nhất trên **validation** (hòa thì chọn ngưỡng cao hơn), cố định trước khi chấm test.
- Chỉ số trên test: Precision, Recall, F1, AP, ROC-AUC, TP/FP/FN/TN.
- `report.md/json` có bảng so sánh các mô hình và một dòng tham chiếu GATv2 (`paysim-gatv2-window5-v1`: cùng ranh giới step, không dùng số dư).
- Hình (matplotlib, tiếng Việt): `pr_roc.png`, `confusion_best.png`, `rf_importance.png`, `isolation_forest_scores.png`, `top_suspicious.png` (+ `top_suspicious.csv`, 20 giao dịch điểm cao nhất của mô hình tốt nhất).

## 6. Cấu hình (`configs/bigdata.json`)

Các khóa: `storage.root`, `storage.hdfs_root`, `use_hdfs`, `source` (`csv`, `sha256`), `output`, `spark` (`master`, `driver_memory`, `shuffle_partitions`), `split` (`train=0,7`, `validation=0,15`), `split_reference`, `features` (`use_balances`, `windows_steps=[1,24,168]`, `min_history=5`), `models`, `reference`. Đường dẫn tương đối tính từ root repo GATv2. Cờ `--hdfs` bật `use_hdfs` và ghi báo cáo vào `<output>-hdfs`.

## 7. HDFS (`docker-compose.bigdata.yml`)

- `namenode` và `datanode` từ `apache/hadoop:3`, volume bền, cổng `9000` (RPC), `9870` (web UI), `replication = 1`.
- `make bigdata-up` khởi động và đợi namenode thoát safe mode; `make bigdata-down` dừng (giữ volume).
- Kiểm tra: `hdfs dfs -ls /anomaly-paysim` thấy `raw`, `prepared`, `features`.

## 8. Kiểm thử (`tests/bigdata/`)

Fixture: CSV PaySim nhỏ, 700 dòng ngẫu nhiên trên step 1..100 (chia ở 70 / 85), cộng các dòng viết tay cho người nhận `CX`, `CR`, `M999` (cùng step, đủ 5 quan sát, merchant, rút sạch số dư, số dư nguồn bằng 0) và các dòng sai (`amount < 0`, type lạ, step 0).

- Kiểm tra: ba dòng sai vào `rejected` đúng lý do; `amount = 0` được giữ; `transaction_id` bằng vị trí dòng trong file.
- Chia tập: ranh giới 70 / 85 theo step; các step không giao nhau; một step chỉ thuộc một tập.
- Đặc trưng nhân quả tính tay: lịch sử người nhận, hai dòng cùng step thấy cùng lịch sử, cửa sổ 1h/24h, mean, cờ reliable, `drains_account`, `dest_is_merchant`; cột `new_balance*` không có trong bảng đặc trưng.
- Không phụ thuộc nhãn và tương lai: lật toàn bộ nhãn và thêm dòng ở step cuối không làm đổi đặc trưng của các dòng cũ.
- Chuẩn hóa chỉ fit trên train; không có null; cấu hình `use_balances = false` bỏ đúng 6 cột.
- Parity với bản NumPy đạt trên mẫu 300 dòng.
- Cả 5 mô hình cho điểm trong [0,1]; ngưỡng chọn trên validation và không đổi khi đảo điểm test; hòa F1 chọn ngưỡng cao hơn.

Chạy: `make bigdata-test` (10 test, khoảng 1 phút).

## 9. Tiêu chí chấp nhận

1. `make bigdata-all` chạy hết từ CSV đến báo cáo trên máy 12 nhân / 15 GB.
2. Số dòng sau kiểm tra và từng tập khớp mục 5.2 (`reference_match = true`); không dòng nào bị loại.
3. Parity đặc trưng đạt.
4. `report.md` có P/R/F1/AP/ROC-AUC trên test cho 5 mô hình, dòng tham chiếu GATv2 và 5 hình ở mục 5.5; có cả hai cấu hình (có và không có số dư).
5. Chạy được với `use_hdfs=true`, Parquet nằm trên HDFS và đọc lại được.
6. `make bigdata-test` xanh.

## 10. Kết quả triển khai (chạy ngày 29/11/2026)

| Tiêu chí | Kết quả |
|---|---|
| 1 | Đạt: `bigdata-all` khoảng 10 phút (ingest 59 s, prepare 21 s, features 39 s, parity 10 s, train 456 s, evaluate 7 s) |
| 2 | Đạt: 6.362.620 dòng, 0 dòng bị loại, số dòng và số gian lận từng tập khớp `split_reference` |
| 3 | Đạt: 3.000 dòng, sai lệch lớn nhất 3,6e-15 (cả hai cấu hình) |
| 4 | Đạt |
| 5 | Đạt: toàn pipeline trên HDFS khoảng 12 phút (train 578 s vì đọc/ghi qua HDFS); kết quả trùng bản local ở mọi mô hình trừ Random Forest của Spark MLlib (F1 99,68% so với 99,44%) vì MLlib nhạy với thứ tự dòng trong partition |
| 6 | Đạt: 10 test |

Kết quả trên tập test (ngưỡng chọn trên validation). Test có 89.466 giao dịch, 1.252 gian lận.

**Không dùng số dư (20 đặc trưng): so sánh công bằng với GATv2**

| Mô hình | Precision | Recall | F1 | AP | ROC-AUC |
|---|---:|---:|---:|---:|---:|
| Hist Gradient Boosting (scikit-learn) | 83,31% | 41,45% | 55,36% | 0,6482 | 0,9670 |
| Random Forest (Spark MLlib) | 41,55% | 74,04% | 53,23% | 0,5116 | 0,9689 |
| Random Forest (scikit-learn) | 44,36% | 63,18% | 52,13% | 0,5213 | 0,9660 |
| Gradient Boosted Trees (Spark MLlib) | 69,01% | 40,02% | 50,66% | 0,5348 | 0,9674 |
| Logistic Regression (scikit-learn) | 60,06% | 32,91% | 42,52% | 0,3889 | 0,9275 |
| Logistic Regression (Spark MLlib) | 62,15% | 32,27% | 42,48% | 0,3922 | 0,9281 |
| Isolation Forest (scikit-learn) | 43,62% | 23,48% | 30,53% | 0,2330 | 0,8655 |
| GATv2 (anomaly-service, cửa sổ 5 step, 3 epoch) | 20,69% | 13,98% | 16,68% | 0,1271 | 0,8871 |

**Có số dư trước giao dịch (26 đặc trưng)**

| Mô hình | Precision | Recall | F1 | AP | ROC-AUC |
|---|---:|---:|---:|---:|---:|
| Random Forest (scikit-learn) | 100,00% | 99,92% | 99,96% | 1,0000 | 1,0000 |
| Random Forest (Spark MLlib) | 99,52% | 99,36% | 99,44% | 0,9957 | 0,9996 |
| Logistic Regression (scikit-learn) | 90,82% | 78,27% | 84,08% | 0,9273 | 0,9984 |
| Logistic Regression (Spark MLlib) | 92,36% | 75,32% | 82,97% | 0,9236 | 0,9982 |
| Isolation Forest (scikit-learn) | 12,34% | 27,00% | 16,93% | 0,0813 | 0,8656 |

Nhận xét:

- Hai bản cài đặt của cùng một thuật toán (Spark và scikit-learn) cho kết quả gần nhau, đó là phép kiểm tra chéo cho pipeline đặc trưng. Random Forest của hai thư viện lệch nhau vài điểm F1 vì thuật toán và siêu tham số khác nhau, nhưng cùng mức AP.
- Số dư là yếu tố quyết định: `log_amount_to_orig_balance`, `drains_account` và `log_old_balance_orig` chiếm hơn 60% độ quan trọng của Random Forest. Gian lận trong PaySim là rút sạch tài khoản (98,2% giao dịch gian lận có `amount ≥ oldbalanceOrg`, so với 64,2% giao dịch thường; tỷ lệ này ở giao dịch thường cao vì nhiều giao dịch có số dư nguồn bằng 0), nên F1 99,96% phản ánh quy luật của bộ mô phỏng, không chứng minh khả năng tổng quát hóa.
- Không dùng số dư, Random Forest đạt F1 khoảng 0,52–0,53, cao hơn GATv2 tham chiếu (0,196). Hai bên khác nhau cả về đặc trưng lẫn cách xây lịch sử, nên đây là so sánh giữa hai pipeline chứ không phải một ablation.
- Isolation Forest kém nhất khi không có nhãn; kém hơn khi thêm số dư (F1 16,93% so với 30,53%). Đây là kết quả hợp lệ, không chỉnh để "đẹp" hơn.

## 11. Huấn luyện và đóng gói trong anomaly-service

Nhánh Big Data (Spark, HDFS) dùng để phân tích và so sánh ở quy mô lớn; **mô hình phục vụ demo được huấn luyện trong `anomaly/anomaly-service`** (gói `trainer/`, `python -m trainer --csv <PaySim> --out models/paysim-tabular-v1`), không phụ thuộc repo `GATv2` hay `kafka-learning`.

- Pipeline: đọc CSV (kiểm SHA256) → chia 70/15/15 theo step → đặc trưng nhân quả bằng numpy (cùng định nghĩa 20 đặc trưng không số dư) → Logistic Regression, Random Forest, Hist Gradient Boosting, Isolation Forest, GATv2 (PyTorch, cửa sổ 5 step) → chọn theo **F1 validation** → xuất bundle numpy → kiểm tra `app.paysim_model` tái tạo điểm scikit-learn. Chạy đủ 6,36 triệu dòng khoảng 4,5 phút trên CPU.
- Kết quả chọn: Hist Gradient Boosting thắng (F1 validation 0,529; Random Forest 0,420; Logistic Regression 0,416; Isolation Forest 0,293; GATv2 0,102). Test: F1 55,4%, Precision 83,3%, Recall 41,5%, AP 0,648. GATv2 12 epoch chỉ đạt F1 validation 0,111.
- Số dư không có trong lịch sử `banking` nên bundle dùng cấu hình không số dư; bundle cần số dư bị từ chối khi nạp.
- Điểm xuất được neo vào ngưỡng chặn của server (`risk_score > 0.7`, ngưỡng thô tối ưu 0,989) bằng phép ánh xạ đơn điệu, để nhãn dự đoán khớp quyết định BLOCK; không neo thì Precision trên test chỉ 22% thay vì 82%.
- `top_factors` và `scenarios` (RECEIVER_BURST, AMOUNT_SPIKE_VS_RECEIVER, LARGE_TO_NEW_RECEIVER, LARGE_AT_NIGHT) sinh từ đầu vào của mô hình, tiếng Việt, trace-only.
- Kiểm chứng: 24 giao dịch PaySim thật khớp bảng đặc trưng Spark và điểm bước train; 25 sự kiện đã ký được mã Go của server chấp nhận và BLOCK khớp nhãn. Chưa chạy end-to-end với Kafka, EventStoreDB và server thật.
- Code và tài liệu: PR dont-wait/anomaly#238.

## 12. Rủi ro và quyết định

- **Số dư và rò rỉ:** chỉ dùng `oldbalance*` (biết trước giao dịch), không dùng `newbalance*`. Vẫn coi kết quả "có số dư" là phụ thuộc đặc tính bộ mô phỏng; báo cáo luôn kèm bản không dùng số dư.
- **Tập test nhỏ và lệch:** 89.466 dòng, 1,40% gian lận so với 0,10% ở train, vì PaySim dồn phần lớn giao dịch vào các step đầu. Chia 70/15/15 theo step chứ không theo số dòng để giữ trục thời gian; chỉ số có phương sai lớn.
- **Bộ nhớ:** máy 15 GB. `float32`, `subsamplingRate`/`max_samples`, driver 5g; `toPandas()` chỉ chạy trên bảng đặc trưng.
- **Ngưỡng và mất cân bằng:** dùng AP và F1 thay accuracy.
- **Dữ liệu mô phỏng:** nhãn do bộ sinh tạo nên chỉ số không chứng minh tổng quát hóa; một seed, một lần chạy.
- **Báo cáo docx:** `NguyenTanSang_PhanKhacDuyThuc_v6.docx` mô tả PaySim, kết quả mục 10 và việc đóng gói ở mục 11.
