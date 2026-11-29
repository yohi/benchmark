# BGE CPU最適化 — P1（Stage A）

目的: 既存 BAAI/bge-reranker-v2-m3 の固定600候補に対するCPU追加p95を、順位品質を維持して短縮できるか調べる。既存Nexus/Custom v1の再測定、追加学習、再インデックス、外部送信は行わない。

既存の `runs/nexus-real-capture.json`、`artifacts/bge-reranker-v2-m3`、固定Nexus専用worktreeを使用。元の3方式実験のBGEはMRR 0.2547863、nDCG@5 0.2968212、Recall@5 13/30、追加p95 2753.66ms (16 threads / batch 1)。新しいbaselineは同じ16:1を再測定するが、warmupを候補20件に変更しているため時間の厳密な同一条件ではない。

## 実行

```bash
cd ~/program/private/benchmark/fine-tuning
source .venv/bin/activate
export NEXUS_BENCH_ROOT="$HOME/program/private/nexus-reranker-bench"

python -m real_search.cpu_tune \
  --repo "$NEXUS_BENCH_ROOT" \
  --capture runs/nexus-real-capture.json \
  --model artifacts/bge-reranker-v2-m3 \
  --configs 16:1,6:4,8:8,12:4,12:8,16:8,12:20,16:20 \
  --timeout 300 \
  --output runs/bge-cpu-tune.json

jq '{status,target_met,failures,baseline:.baseline.summary,recommended:(.recommended | {threads,batch_size,summary,peak_rss_bytes}),results:[.results[] | {threads,batch_size,summary,peak_rss_bytes}]}' runs/bge-cpu-tune.json
```

CPU affinity 16以上が必要。各設定別プロセス、全30問、1問の20候補をwarmup、逐次1周、max length 256固定。トークン化・順位付けを含む追加p95（検索時間、モデル起動時間は除外）。既存モデルのみ、ネットワークによる追加取得を無効化。候補本文はローカルworkerのstdinに渡し、報告には含めない。失敗は設定単位、baseline失敗時は推薦なし。原本を上書きしない。

## 判断・停止

再測定baselineに対してMRR/nDCG/Recallが低下しない設定のうちp95最小を推薦候補とする。500msは暫定目安。比較は既知の30問による調整であり独立採用評価ではない。baselineが過去の品質と異なる場合は原因を確認してから判断する。p95の再現性、並行負荷、実環境での採用判断は別途。

目標達成ならONNX/INT8を省略可能。未達ならStage B（ONNX Runtime / INT8、同一モデル・候補・品質基準）を検討する。Stage A実測は [結果](../results/bge-cpu-stage-a-20261129.md) に記録。Owner承認済みStage Bの実行手順は [ONNX_TUNING.md](ONNX_TUNING.md)。実機変換・比較は未実施。自動統合、蒸留、GPU学習は行わない。

## P1最終結果

Stage B-3の実機量子化（146/146）およびINT8単独測定完了。p95 1331.912ms、品質低下ゼロと500ms目標は未達、採用なし。P1実験終了。詳細は [最終実験記録](../results/bge-onnx-stage-b-20261129.md)。再測定不要。
