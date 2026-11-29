# BGE CPU最適化 — P1 Stage B

Stage Aでは8設定すべて品質一致・失敗0、16 threads/batch 1が測定範囲内の最速（p95 2835.826ms）。500ms未達のためONNX Runtimeと動的INT8を比較する。元モデル・capture・Stage A JSONは不変。Nexusの起動・再インデックス・学習は不要。

## 0. 準備（Linux、既存ML venv）

```bash
cd ~/program/private/benchmark/fine-tuning
source .venv/bin/activate
df -h artifacts
free -h
uv pip install -r requirements-onnx.txt
python -c 'import torch, transformers, onnx, onnxscript, onnxruntime; print(torch.__version__, transformers.__version__, onnx.__version__, onnxruntime.__version__)'
```

既存PyTorchをアップグレードしない。依存解決・importに失敗した場合は停止。ディスクは変換・一時ファイル用に少なくとも20GiBの余裕を推奨（実測ではない）。メモリ消費は変換時に推論より増える。変換の間は他のCPU/メモリ負荷を避ける。

## 1. ONNX FP32変換

```bash
python -m real_search.onnx_tune export \
  --model artifacts/bge-reranker-v2-m3 \
  --output artifacts/bge-onnx-fp32
```

PyTorch dynamo exporter、opset 18、動的batch/sequence、外部データ形式。2GiB超の重みを単一protobufへ埋め込まない。合成入力でbatch 1/2・可変長・256 truncationの形状、有限値、PyTorchとの数値一致（rtol/atol=1e-3）を確認。Ownerの既存BGE実機変換は成功済み（詳細は実験記録）。別環境ではexporter/runtime互換性問題の可能性がある。正常終了とconversion.jsonの生成を確認してから次へ。

## 2. 動的INT8

```bash
python -m real_search.onnx_tune quantize \
  --model artifacts/bge-reranker-v2-m3 \
  --fp32 artifacts/bge-onnx-fp32 \
  --output artifacts/bge-onnx-int8
```

U8 activation / S8 per-channel weight、定数重みのMatMul/Gemmを対象。全重みINT8ではない。2GiB制約回避のため事前最適化グラフの書き出しを行わない。量子化ノードの存在と合成入力で有限値・形状を確認。途中で失敗した変換先には完了receiptがないため利用しない。既存ディレクトリを削除/上書きせず、原因確認後に新しい出力先を選択する。

## 3. 同一captureで比較

```bash
export NEXUS_BENCH_ROOT="$HOME/program/private/nexus-reranker-bench"
python -m real_search.onnx_tune compare \
  --repo "$NEXUS_BENCH_ROOT" \
  --capture runs/nexus-real-capture.json \
  --stage-a runs/bge-cpu-tune.json \
  --model artifacts/bge-reranker-v2-m3 \
  --fp32 artifacts/bge-onnx-fp32 \
  --int8 artifacts/bge-onnx-int8 \
  --configs 16:1,16:4 \
  --timeout 300 \
  --output runs/bge-onnx-tune.json

jq '{status,target_met,baseline_ranks_match_stage_a,failures,recommended:(.recommended | if . then {backend,threads,batch_size,summary,peak_rss_bytes} else null end),results:[.results[] | {backend,threads,batch_size,summary,peak_rss_bytes}]}' runs/bge-onnx-tune.json
```

PyTorch 16:1を新規測定し、Stage Aと根拠順位が一致しない場合は停止。ORT FP32/INT8は16:1と16:4の2設定ずつ、各別プロセス、CPUExecutionProvider限定、max length 256、全30問、20候補warmup1問、逐次1周。トークン化・順位付けを含む追加p95。モデル起動、検索、ハッシュ検査の時間は除外。モデル・変換receipt・captureのハッシュと候補のソース照合を再確認。全方式成功した場合のみ推薦、MRR/nDCG/Recall低下なし・Anchor Hit@20維持の条件。失敗は方式単位で記録、比較未完了なら自動推薦なし。

既知30問による調整であって採用判定ではない。500ms未達ならOwner判断で蒸留等を検討し、追加タスクを自動起動しない。元のモデルや固定候補、出力JSON、ONNXデータはGitへ登録しない。

参考: [PyTorch ONNX export](https://docs.pytorch.org/docs/stable/onnx)、[ONNX Runtime quantization](https://onnxruntime.ai/docs/performance/model-optimizations/quantization.html)、[ONNX external data](https://onnx.ai/onnx/repo-docs/ExternalData.html)。

## 4. Stage B-3 — 定数Transposeの限定fold（Owner実機でB-2が2ノードのみと判明）

元のFP32とINT8を保持し、再exportはしない。FP32の192 MatMulは全てTranspose経由、2 Gemmだけが直接initializer。定数のrank-2 FLOAT重みのtransposeだけを事前計算し、動的Attentionのtransposeを残す。既存外部データをコピーして新しい転置重みsidecarを追加するため、中間FP32は元より大きくなる。元重みの未参照initializerを除くが元sidecarの未参照バイトは残る。単一protobufに重みを埋め込まない。

```bash
python -m real_search.onnx_tune fold \
  --model artifacts/bge-reranker-v2-m3 \
  --fp32 artifacts/bge-onnx-fp32 \
  --output artifacts/bge-onnx-fp32-folded

jq '.settings | {folded_transposes,constant_matrix_targets,dynamic_matrix_nodes,synthetic_parity,synthetic_max_abs_logit_diff}' artifacts/bge-onnx-fp32-folded/conversion.json

python -m real_search.onnx_tune quantize \
  --model artifacts/bge-reranker-v2-m3 \
  --fp32 artifacts/bge-onnx-fp32-folded \
  --output artifacts/bge-onnx-int8-folded

jq '.settings.coverage' artifacts/bge-onnx-int8-folded/conversion.json
```

fold前後の合成入力parity成功、量子化可能な定数行列演算の全出力について対応する一意なINT8重み付き行列演算を検証、動的行列演算の出力維持。1件でも不足なら完了receiptを発行せず停止。適用率は行列演算ノードの代理指標であり全モデルのパラメータ量子化率ではない。埋め込み等はFP32。Owner実機B-3変換は成功（144 fold、146/146 coverage、動的48維持、合成FP32 logit差0）。

```bash
export NEXUS_BENCH_ROOT="$HOME/program/private/nexus-reranker-bench"
python -m real_search.onnx_tune compare \
  --repo "$NEXUS_BENCH_ROOT" \
  --capture runs/nexus-real-capture.json \
  --stage-a runs/bge-cpu-tune.json \
  --model artifacts/bge-reranker-v2-m3 \
  --fp32 artifacts/bge-onnx-fp32-folded \
  --int8 artifacts/bge-onnx-int8-folded \
  --configs 16:1,16:4 \
  --timeout 300 \
  --output runs/bge-onnx-folded-tune.json

jq '{status,target_met,baseline_ranks_match_stage_a,failures,recommended:(.recommended | if . then {backend,threads,batch_size,summary,peak_rss_bytes} else null end),results:[.results[] | {backend,threads,batch_size,summary,peak_rss_bytes}]}' runs/bge-onnx-folded-tune.json
```

B-3は一度の限定実証。目標未達の場合はCPU最適化を終了し蒸留の要否をOwnerが判断する。追加設定探索・学習・統合を自動開始しない。

## 5. B-3最終測定 — INT8のみ（承認済み）

通常compareはPyTorch基準測定で300秒/600秒の2回タイムアウト。再実行せず、完了済みStage A/B JSONを使用する。旧FP32のグラフidentityはStage B receiptから照合し、folded FP32・INT8の実ファイルhash、receipt、グラフcoverage、固定capture/ソースを検証。旧FP32ファイルを再ロード・再測定しない。既存JSONを信頼するローカルOwner境界であり、外部署名はない。

```bash
export NEXUS_BENCH_ROOT="$HOME/program/private/nexus-reranker-bench"
python -m real_search.onnx_int8_only \
  --repo "$NEXUS_BENCH_ROOT" \
  --capture runs/nexus-real-capture.json \
  --stage-a runs/bge-cpu-tune.json \
  --stage-b runs/bge-onnx-tune.json \
  --model artifacts/bge-reranker-v2-m3 \
  --fp32 artifacts/bge-onnx-fp32-folded \
  --int8 artifacts/bge-onnx-int8-folded \
  --timeout 600 \
  --output runs/bge-int8-final.json

jq '{status,latency_target_met,quality_preserved,quality_against,target_met,failures,new_result:(.new_result | if . then {backend,threads,batch_size,summary,peak_rss_bytes} else null end),historical:[.historical_references | to_entries[] | {name:.key,summary:.value.summary}]}' runs/bge-int8-final.json
```

固定16:1、1回、同じ30問600候補、max_length256。INT8の追加p95と既存品質指標を別々に判定。target_metは両方成立時のみtrue、測定失敗ならnull（未判定）。過去速度は異なる負荷条件の参考値で、同時比較ではない。実行前後のloadavg/PSIは参考スナップショット。失敗でも再変換・再量子化・基準再測定を行わない。ここでP1を終了しOwnerが判断する。既存サービス停止、GPU、学習、Nexus変更なし。

## 6. P1最終結果（2026-11-29 JST）

最終INT8単独測定は正常終了、失敗0。p95 1331.912ms、MRR 0.24756410256410258、nDCG@5 0.29073882444494914、Recall@5 13/30、Anchor Hit@20 14/30。500ms・品質低下ゼロとも未達。P1実験は終了、採用なし。上記コマンドは再現用の参照であり、既存成果物を再生成する必要はない。[最終実験記録](../results/bge-onnx-stage-b-20261129.md)。追加探索・学習・統合はOwner判断待ち。
