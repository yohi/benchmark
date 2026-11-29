# Nexus 実検索パイロット（Task 2）

実際の Nexus HTTP v1 の /api/search を使う。既存の quality-issue320-v1（安全性・LSP・worktree等の評価）を置き換えない。固定ソース cb8d613eecee3986e9c07c02221ad994de2614e4 の30問、14ファイル（同じファイルの複数問を含む）。日本語クエリと具体的な根拠行をソースに照合済み。学習コーパスと同一であり独立holdoutではない。正解は単一の根拠行による代理指標で、別実装の正解を網羅していない。

## 実行前

- 自宅PCの benchmark/fine-tuning で実行。元モデル・元データ・元測定JSONを維持する。
- NexusのHTTP v1モード（127.0.0.1:PORT）を、固定commitのcleanな専用チェックアウト・対応する最新インデックス・ローカルEmbedding（例 Ollama）で起動済みであることをOwnerが確認。既存本番サーバーの停止や設定変更はこのスクリプトでは行わない。HTTP v2にはこのRESTルートがない。異なるHEADなら自動checkoutしない。既存のインデックス作成・起動手順を使用する。root/revision/indexの同一性はHTTPレスポンスだけで証明できない。
- Nexus側に外部Embeddingを設定しない。ソース本文はローカルのcaptureにのみ保存。capture・モデル・データセット・測定結果はGitへ追加しない。
- コマンドは1段階ずつ。出力先は既存ファイルを上書きしない。エラーなら後続へ進まない。

## 1. 候補取得

```bash
mkdir -p runs
python -m real_search.benchmark capture \
  --repo ~/program/private/nexus \
  --port "$NEXUS_PORT" \
  --runtime-attestation 'Owner verified fixed clean root, current index, local embedding' \
  --output runs/nexus-real-capture.json
```

NEXUS_PORTは実際のHTTP v1ポートを事前設定。各問最大20候補。空結果を失敗と数える。取得候補は固定Git blob中に同じ本文があるか照合。連続一致しないTypeScript/JavaScriptのimport集約チャンクだけは、固定Git blobを入力に、既存の信頼済みNexusビルドの純正Chunkerで再生成し完全一致を検証する（maxChunkChars=1000固定、ファイル単位キャッシュ、capture/compare共通）。ビルドは固定commitから作成済みであることをOwnerが確認する。Nodeまたはビルドが利用できない、再生成に失敗する、あるいは一致しない場合は停止する。古い本文や任意の加工チャンクを許容するものではない。

## 2. 自前モデルの比較（追加ダウンロードなし）

```bash
python -m real_search.benchmark compare \
  --repo ~/program/private/nexus \
  --capture runs/nexus-real-capture.json \
  --custom-model artifacts/nexus-v1/model \
  --threads 16 --batch-size 1 --max-length 256 \
  --output runs/nexus-real-custom.json
jq '.summary' runs/nexus-real-custom.json
```

固定モデル重み・tokenizerとmanifest記載全ファイルのhash照合。モデルは常駐、各方式同じ候補・同じ入力・同じ最大長。MRR, nDCG@5, Recall@5は指定根拠行の最初の出現で計算し、見つからなければ0。anchor_hit_at_20は候補取得の上限でRerankerは改善できない。p50/p95は候補一式に対する追加時間（30問、ウォームアップ1件、逐次1周）。検索時間はcaptureで別記録。並行負荷は未測定。

## 3. 汎用モデル（必要時、ライセンス・ダウンロード承認後）

候補: https://huggingface.co/BAAI/bge-reranker-v2-m3
ローカルのSafetensorsモデルディレクトリを準備。CLIはモデルを自動ダウンロードしない。Hugging Faceから取得する場合はモデルのみ、コードや検索候補は送らない。BGEは単一logitでスコア化する。固定revisionの例 b9a8f459d786a86f171264d4b075572506495226（公式weightファイルがあるrevision）。必要なTokenizer一式を取得する。ライセンス・容量確認後、例えば:

```bash
python -c 'from huggingface_hub import snapshot_download; snapshot_download(repo_id="BAAI/bge-reranker-v2-m3", revision="b9a8f459d786a86f171264d4b075572506495226", local_dir="artifacts/bge-reranker-v2-m3", allow_patterns=["config.json","model.safetensors","tokenizer.json","tokenizer_config.json","special_tokens_map.json","sentencepiece.bpe.model","added_tokens.json","README.md"], token=False)'
```

上記compareに --generic-model artifacts/bge-reranker-v2-m3 を追加し、出力先を runs/nexus-real-three-arm.json に変更。同一captureを使う。2-wayの結果を見て評価クエリを変更しない。3-wayは実際に実行したときだけ成立。

## 判断

自前モデルの追加価値はMRR/nDCG改善、Recall悪化、追加p95時間、候補取得上限を併せて評価。汎用モデルとの比較が未実施なら区別する。暫定判断目安として、MRRとnDCGが改善、Recall@5が低下しない、追加p95が500ms以内なら限定的な統合候補。ただし30問・同一学習コーパス上の代理評価なので採用はHuman Owner判断。500msは暫定値でSLAではない。Tokenizerの警告は未解決。独立データによる一般化・安全性・並行性能は未証明。

実測していないものをPASSにしない。Nexus本体の変更、追加学習、サービス起動、マージはこのTaskの対象外。
