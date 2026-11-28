# 実データ実験とCPU自動選定

## CPU（学習済みモデルを再利用）
```sh
mkdir -p runs
python autotune.py --model artifacts/nexus-demo/model --dataset artifacts/nexus-demo/demo/dev.jsonl --threads 1,2,4,6,8,12,16,24 --batch-sizes 1,2,4,8 --warmup 5 --iterations 20 --output runs/nexus-demo-tune.json
```
出力は新規パスのみ。CPU affinityに合わせて候補を変更する。品質・制約を満たす最短p95 workloadを推奨。baselineは1 thread/1 batch。batch latencyと1件あたり償却時間は別物。候補ごとに別プロセスで起動し、タイムアウトは候補単位。RSSはLinuxプロセスピーク、CPU使用率はプロセスCPU時間/壁時計時間。実データのdevに近い長さ・件数で再測定する。testで設定を選ばない。

## データ生成（ローカル）
```sh
uv pip install -r requirements-data.txt
python -m dataset_generator.generate --repo /path/to/nexus --revision HEAD --include src --output data/nexus-v1 --candidates 10 --max-symbols-per-split 200
```
対象パスは実際の構成とデータ転送許可に合わせる。Git commitの追跡済み通常blobだけ読む。Python AST / TypeScript・JavaScript tree-sitter。出力は弱ラベルであり、正解やhard negativeの意味的妥当性は未確認。ファイル単位分割、完全一致正規化コード除外、クエリ重複除外。近似重複や意味的リークは残り得る。日本語クエリは識別子を含む定型文で自然な日本語質問とは異なる。Providerはローカル差し替え用Protocolのみ。LLM呼出は実装しない。公開・転送前に秘密情報、ライセンス、データ利用権、誤ラベルを確認。手動で承認したデータのみ学習に使う。
```sh
python lab.py validate data/nexus-v1/train.jsonl data/nexus-v1/dev.jsonl data/nexus-v1/test.jsonl
python -m unittest discover -s tests -v
```
生成されたデータをGitに追加しない。実Nexusの検索候補を固定した独立評価と既存Rerankerとの比較が採択には必要。今回の生成器だけでは実品質を証明しない。

## 字句ベースライン
```sh
python lexical_baseline.py --dataset data/nexus-v1/dev.jsonl
```
定型クエリは識別子一致だけでも高いスコアになる可能性がある。学習モデルがこの比較対象を超えられない場合は、クエリ生成と評価データを優先改善する。最終testは採択判断用に隔離。実際のNexusのランキングや既存Rerankerの代替ではない。デフォルト生成上限は各split 200シンボル×2言語×10候補=4,000行。少ない場合もある。
