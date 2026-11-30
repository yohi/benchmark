# Fine-tuning Lab

Justice / Nexus / Chronos-Graph の独立したオフライン学習実験基盤。既存 ollama-systemone は変更しない。

## Quick start
Python 3.11+。このディレクトリで実行する。

```sh
python -m unittest discover -s tests -v
python lab.py validate fixtures/train.jsonl fixtures/dev.jsonl fixtures/test.jsonl
python lab.py evaluate fixtures/test.jsonl fixtures/predictions.jsonl
```

fixture は架空の動作確認用であり、モデル品質の証拠ではない。

## 実験手順
1. projects/ の契約を参考に対象を一つ選び、許可済みデータを Git 管理外の data/ に準備する。
2. train/dev/test をシナリオ・リポジトリ・時間等の group 単位で分離する。validate で ID、group、完全一致入力の重複を検査する。意味的重複は別途確認する。
3. dev でベースモデルと学習候補を比較する。test はモデル・閾値確定後の最終評価専用。
4. Colab 上で学習し、モデルと依存関係、入力ハッシュ、実行条件を回収する。CPU 上でも品質・速度を評価する。
5. Human Owner の採択後のみ各プロダクトに統合する。

## 範囲
データ契約・検証、分類/ランキング評価、学習・CPU測定・ONNX変換/INT8量子化、Colab手動学習を実装済み。GGUF export、自動GPU起動、製品統合は未実施。

公開リポジトリに秘密情報、業務コード、実セッションログ、未許可の教師出力、モデル重みを登録しない。既存 System One holdout を学習に流用しない。データの利用権・転送許可を確認する。自動配備・自動承認は禁止。

## ローカルCLIの信頼境界（Security Hardening）

CLIを起動するOwner（または承認されたAI Agent）が明示的に選んだ入力・モデル・リポジトリ・出力パスを対象とする。絶対パスと相対パスの指定を維持する。外部APIの利用者やLLMの出力に任意のCLI引数を直接渡す実行サービスではない。パス検査はOS権限やOwnerの承認を代替しない。

- 入力は実在する通常ファイル／ディレクトリに解決。モデル内のリンク・特殊ファイルは拒否するため、Hugging Faceキャッシュのリンク型snapshotではなく、実体のある local_dir へ取得したモデルを用いる。
- 新規出力は既存パス・ダングリングリンクを拒否し、排他的な作成・既存のno-overwrite公開を維持する。既存親ディレクトリを信頼する。悪意ある同時ファイルシステム変更を防ぐOSレベルsandboxではない。
- Gitのrevisionはoptionとして解釈させず、確定したcommit IDを使う。検索候補のパスはliteral pathspecと正確なtree entry名・通常blobモードを検証し、blob IDから読み取る。ワークツリー本文や外部ファイルにはフォールバックしない。
- 子プロセスは固定の実行形式と引数配列を使う。信頼済みPATH・Git設定・Nexusビルドを前提とする。未承認の入力でコマンドを起動しない。

Security Ratingの解消とは別に、CLI自身の入力境界を強化する。SonarCloudの個別指摘を全件特定できていないため、解析結果を確認するまで全Finding解消とは扱わない。学習済み成果物・固定評価セット・過去の測定結果は変更しない。

## Nexus P2 知識蒸留

[P2実験ガイド](DISTILLATION.md)。P1のCPU最適化結果を受け、既存FP32教師によるローカルラベル生成、固定小型Studentの蒸留学習、既知pilotを追加。教師データ生成・Colab L4蒸留学習・固定CPU pilotは完了。速度目標達成、品質目標未達、採用なし。[P2最終実験記録](results/nexus-distill-v2-20261130.md)。P3 Retrieval改善は次の候補（未承認）。
