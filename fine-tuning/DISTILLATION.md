# P2 — BGE教師による小型Cross-Encoder蒸留

P1は実験完了・採用なし。BGE FP32の既知30問 MRR .254786、nDCG@5 .296821、Recall@5 13/30、p95 2407.531ms（ORT）。最終INT8はp95 1331.912ms・品質低下あり。Student v1はp95 451.718msだが実検索品質不足。P2は教師信号を改善する限定実験であり、弱いクエリ分布、候補取得不足、モデル容量など他の原因を否定しない。

## 設計と境界

- Teacher: 既存の実測済みBGE ONNX FP32（INT8不使用）、固定ソースとハッシュをStage B receiptで照合。
- Student: distilbert/distilbert-base-multilingual-cased @ 45c032ab32cc946ad88a166f7cb282f58c753c2e。v1の学習済み重みは使わない。ローカル実体のハッシュを記録、取得revisionはOwnerの取得手順に依存。
- 固定Nexus commitから新規seed43で抽出。旧30問の根拠パスと600候補パス、旧v1 testのquery/candidate pathを除外。既知クエリと正規化コードの完全一致・包含を除外。train/devのquery/code/path/group分離。新規生成testは破棄し教師採点しない。意味的独立性は未証明。
- 10候補/group、train最大200 groups、dev最大60 groups（最低20/10）。弱ラベルと生の教師logitを保持。TeacherはCPUでbatch1、256 tokens。評価30問を教師採点しない。
- 学習はgroup内の教師softmax分布に対するKL（温度2、T²補正）90% + 弱正例へのlistwise CE 10%。Studentの2-logit差を順位スコアとし既存2ラベル契約を維持。2 epochs、seed42、AdamW 2e-5、1 group/step、勾配clip1。固定最終epoch、devで教師一致と弱ラベル指標を記録、未採用。
- 同じ30問は学習除外済みの既知pilotに限る。P5の独立holdout、未知リポジトリ、並列負荷、製品採用は別判断。

## 1. ローカル教師データ作成（実行済み・再現用）

既存venvと既存モデルのみを用いる。旧v1 test原本を指定（記録済みSHA必須）。Nexus専用worktreeは固定HEAD/clean。ホスト負荷を考慮し、期限内に終了しなければ停止。最低グループ数未達なら除外条件を緩めず停止。

```bash
cd ~/program/private/benchmark/fine-tuning
source .venv/bin/activate
export NEXUS_BENCH_ROOT="$HOME/program/private/nexus-reranker-bench"
timeout 2100s python -m distill_prepare \
  --repo "$NEXUS_BENCH_ROOT" \
  --capture runs/nexus-real-capture.json \
  --old-test data/nexus-v1/test.jsonl \
  --stage-b runs/bge-onnx-tune.json \
  --teacher artifacts/bge-reranker-v2-m3 \
  --fp32 artifacts/bge-onnx-fp32 \
  --threads 16 --seconds 1800 \
  --output data/nexus-distill-v2

jq '{status,counts,eligible_symbols,excluded_paths_count,sha256}' data/nexus-distill-v2/distillation-manifest.json
```

成功時のみ新規出力に3ファイルを作成。データ本文や秘密情報をGit/チャットに貼らない。まずmanifestの上記抜粋をOwner checkpointにする。以降のColab転送・GPU割当・学習は別の明示承認が必要。

## 2. Colab（実行済み・再現用）

P2-Bは完了済み（[実績](results/nexus-distill-dataset-20261129.md)）。再生成不要。既存の3ファイルを固定hash検証して梱包:

```bash
python -m distill_bundle --data data/nexus-distill-v2 --output data/nexus-distill-v2.zip
```

表示されたZIP SHA-256を [蒸留専用Notebook](colab/nexus-distillation-training.ipynb) の設定セルへ入力。L4選択前に利用権・転送許可・CU予算確認。各セルの承認フラグを明示変更して順に実行。コードはP2-A a85aaa2cdbbafbf88e8cdb2ffb41766949ed3e0f に固定。モデル回収ZIPは `model/` と `receipt.json` のみ。自宅で取得SHAを確認し、ランタイムを削除。下記CLIはNotebookを使わない場合の代替手順。

固定したbenchmark commitのコードをColabへ取得し、requirements-ml.txtを利用。既存 google-colab-cli または notebook を使う。転送対象は **train.jsonl, dev.jsonl, distillation-manifest.json のみ**。旧test、capture、Teacher weights、元リポジトリ、認証情報を送らない。利用権・秘密情報をOwnerが確認。GPU/CU予算と60分の実行上限を決め、失敗時も停止・割当解除する。固定ベースのライセンスとrevisionを確認し、未学習snapshotを明示取得。

```bash
python prepare_model.py info \
  --model distilbert/distilbert-base-multilingual-cased \
  --revision 45c032ab32cc946ad88a166f7cb282f58c753c2e

python prepare_model.py download \
  --model distilbert/distilbert-base-multilingual-cased \
  --revision 45c032ab32cc946ad88a166f7cb282f58c753c2e \
  --output /content/base-distilbert-v2

timeout 1800s python -u -m distill_train \
  --data /content/nexus-distill-v2 \
  --base /content/base-distilbert-v2 \
  --revision 45c032ab32cc946ad88a166f7cb282f58c753c2e \
  --output /content/nexus-student-v2 \
  --approve-training
```

モデルディレクトリのみ回収（manifestとモデル・Tokenizer、SHA256照合）。元データは返却ZIPへ入れない。学習失敗・OOM時に設定を自動調整しない。ランタイム削除を確認。

## 3. 固定モデルのCPU pilot（実行済み・再現用）

```bash
timeout 600s python -m distill_pilot \
  --repo "$NEXUS_BENCH_ROOT" \
  --capture runs/nexus-real-capture.json \
  --stage-a runs/bge-cpu-tune.json \
  --model artifacts/nexus-student-v2 \
  --output runs/nexus-distill-v2-pilot.json \
  --approve-pilot
```

16:1 / 256 / 30問600候補、追加p95 500ms以下、MRR/nDCG/RecallがBGE FP32基準以上を暫定目標にする。既知pilotは採用条件ではない。追加最適化・再学習・Nexus統合を自動開始しない。P2実装後の次の判断はデータ生成結果、実GPU学習、独立評価の順に限定する。

## 4. P2最終結果（2026-11-30 JST）

[P2最終実験記録](results/nexus-distill-v2-20261130.md)。固定教師データ生成・Colab L4学習・ローカル回収・CPU既知pilot完了。Dev Teacher Top1一致率81.67%、CPU p95 426.538ms（目標500ms以下達成）、MRR 0.082867、nDCG@5 0.085980、Recall@5 5/30（品質目標未達）。採用なし。既存成果物の再生成・再学習・再測定は不要。P3 Retrieval改善は別のOwner判断。独立評価とTokenizer警告の影響は未検証。
