# BGE ONNX Stage B-1/B-2 — 2026-11-29 JST

Owner実機ログ（原本独立取得なし）。Python 3.12、torch 2.15.0+cu132、transformers 4.57.6、ONNX 1.23.2、ORT 1.32.0、onnxscript 0.7.2。FP32 export成功、合成入力最大logit差 7.62939453125e-06、外部データ、opset18。FP32 2,276,875,837 bytes。初回INT8 2,273,753,740 bytes、2 MatMulInteger、合成有限値・形状チェック成功。

| Backend | Batch | p50 ms | p95 ms | RSS bytes |
|---|---:|---:|---:|---:|
| PyTorch |1|2217.989|2862.860|2578984960|
| ORT FP32 |1|1912.616|2407.531|3007754240|
| ORT FP32 |4|2697.672|3057.907|3100606464|
| ORT INT8 |1|1821.409|2437.899|3249336320|
| ORT INT8 |4|2719.423|3048.403|3341025280|

全5方式16 threads、MRR 0.2547863247863248、nDCG@5 0.2968211789346847、Recall@5 13/30、Anchor Hit@20 14/30。失敗0、Stage Aとfresh PyTorch順位一致。FP32が最速p95、500ms未達。初回INT8はサイズ0.137%減のみ。グラフ分析: FP32 MatMul 192（全B入力Transpose）、Gemm 2（direct initializer）、FLOAT 567755777、INT64 8194。INT8 MatMul 192、MatMulInteger 2、FLOAT 566707202、INT8 1050625、INT64 8194。Transpose 264のうち定数重みの対象数はB-3で追跡する。144候補はTransformer構造からの仮説で実測ではない。初回INT8の結果で全面的なINT8性能を否定しない。B-3承認済み、採用・蒸留は未承認。原本 runs/bge-onnx-tune.json と既存モデルは変更しない。

## B-3実機変換・比較中断

Ownerログ: fold 144、定数対象146、動的48、除去initializer144、合成FP32差0、folded FP32 3,484,310,448 bytes。INT8 146/146、coverage 1.0、missing 0、動的48維持、INT8 initializer 303,261,697、FLOAT 264,938,498、成果物1,367,946,017 bytes（元FP32比約39.92%削減）。合成有限値・形状確認済み。実検索品質/遅延は未測定。通常compareのPyTorch基準測定300秒・600秒の2回がTimeoutExpired、後続は未実行。失敗JSONは runs/bge-onnx-folded-tune.json / runs/bge-onnx-folded-tune-retry1.json に保持。21:14時点の参考ホスト状態: available 31GiB、Swap 36GiB、I/O PSI some/full avg10 15.16/13.95%、llama-server ps CPU 793%。タイムアウト原因は未特定。Owner承認済みのINT8単独測定でP1を終了予定。原本は独立取得なし。
