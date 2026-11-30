# Nexus Student v2 — P2最終実験記録（2026-11-30 JST）

## 判定

**P2 COMPLETED / TARGET_PARTIALLY_MET / NOT_ADOPTED**。固定既知pilotで追加推論p95 500ms以下を達成したが、BGE FP32と同等以上の品質という暫定目標は未達。再学習・追加測定・製品統合は行わずP2を終了する。次の候補はP3 Retrieval改善（別途Owner承認）。

証拠はOwnerの端末出力およびReceipt/Manifestの提示内容。原本ZIP、データセット、モデル、測定JSONを独立取得・検証したものではない。原本はローカル保持。実行時のローカルmasterは先行2コミット・未追跡ファイルありと報告され、CPU pilotの厳密な実行コードHEADは未取得。GPU学習コードidentityはReceiptによる。リモートの記録更新はローカル変更に触れない。

## 1. 教師データと学習

- 教師データ: [P2-B記録](nexus-distill-dataset-20261129.md)。train 1940 pairs / 194 groups、dev 600 pairs / 60 groups、101パス除外、249 symbols、7m23s。旧30問・旧v1 testの隔離契約あり。意味的独立性は未証明。
- Teacher: BGE ORT FP32。Student: distilbert/distilbert-base-multilingual-cased @ 45c032ab32cc946ad88a166f7cb282f58c753c2e。
- 学習コード: a85aaa2cdbbafbf88e8cdb2ffb41766949ed3e0f。固定設定は2 epochs、seed42、温度2、KL 90% / 弱正例listwise CE 10%、AdamW 2e-5、max length256。実行時の全引数は未提示。
- GPU NVIDIA L4、Python 3.13.16、学習処理58.166952364秒（manifest値、環境準備や転送・GPU割当時間を含む総時間ではない）。CU消費量 null。ランタイム解放状態は未確認。

| Dev指標 | 学習前 | 学習後 |
|---|---:|---:|
| Weak MRR | 0.309239417989418 | 0.9180555555555556 |
| Weak nDCG@5 | 0.3081750252963048 | 0.9391197472178933 |
| Weak Recall@5 | 0.5166666666666667 | 1.0 |
| Teacher Top1 Agreement | 0.13333333333333333 | 0.8166666666666667 |
| Teacher Top5 Overlap | 0.39333333333333337 | 0.65 |
| Loss | 3.681624666849772 | 0.7064562913030386 |

Teacher順位との一致はDev上で改善した。弱ラベルDevは自然言語実検索の品質を保証しない。v1とv2はDev集合が異なるためDev指標の直接比較は行わない。

## 2. Artifact identity / 回収

| 対象 | SHA-256 |
|---|---|
| 学習入力ZIP | 1c8bf40ed06445311f028b24ab28b4ff4a09540110fafc9fe4ade182933fcb66 |
| データセットmanifest | 37b56dd0f17c87de08027a23a0bc7e10b6d3e85eebb0318f3caaf3b5d0dcb311 |
| 学習済みモデルZIP（自宅PC） | c6cd1efc5392fdfc5b5e52783985dc94695f1c65f49fa11f55d4eacdef8f5439 |
| モデルmanifest | b1d444470abce3fd96e2cd14488b23f0d87a0c2bd2a81fc9439b56b76802c6eb |
| model.safetensors | edece69d01fa4ea6e6f929dfd67f7a67a7b3c7af64bc13fdc01eedb3f80f4339 |
| tokenizer.json | d171a15df0bf95ecfb8dc022de30d68e5c911bd6b87a2a8d88df90e3a8180ede |
| config.json | 7d3b72d5ecdd40ad9075bed8046735aaa94f92da90f4b5d5c499a7682d3a7d9d |
| special_tokens_map.json | b6d346be366a7d1d48332dbc9fdf3bf8960b5d879522b7799ddba59e76237ee3 |
| tokenizer_config.json | 91955163d30880d1ef0928cfdd729baaf413401dc4456f3ab1a48b3eec2ec624 |
| vocab.txt | fe0fda7c425b48c516fc8f160d594c8022a0808447475c1a7c6d6479763f310c |

ZIPは481M（ls表示）、展開合計545239892 bytes / 8ファイル、重み541317368 bytes。Owner実機でZIP CRC、Dataset identity、Receipt identity、Artifact SHA-256すべてPASS、artifacts/nexus-student-v2へ新規展開成功。Colab側出力ZIP SHAの独立照合は未確認。学習manifest status DISTILLED_NOT_ADOPTED、receipt adoption NOT_APPROVED。

## 3. 固定CPU pilot

- Nexus commit cb8d613eecee3986e9c07c02221ad994de2614e4
- Capture SHA 01240724be82d827ac41cf87b9e5f03a7065cbdb5894c93b6e4818748f17e679
- Stage A SHA 43e4a87587aac80015480ef58cf8b0cca2b3304b7e666af54e095f404e304321
- 同一30問 / 600候補、16 threads / batch1 / max length256（CLI既定）、逐次1周。CPU host coreultra7-270k。Studentのみ新規測定、TeacherはStage A PyTorchの履歴値。CLI経過17秒（端末表示）。原本 runs/nexus-distill-v2-pilot.json、SHA未提示。
- status KNOWN_PILOT_NOT_ADOPTED、quality_target_met=false、latency_target_met=true。p50 351.87116637825966ms、p95 426.53792817145586ms、peak RSS 1034203136 bytes。全30問終了。

| モデル | MRR | nDCG@5 | Recall@5 | Anchor Hit@20 | 追加p95 ms |
|---|---:|---:|---:|---:|---:|
| Nexus単体 | 0.10954659375712007 | 0.06666666666666667 | 2/30 | 14/30 | — |
| Student v1 | 0.040388556804965475 | 0.012895093574484722 | 1/30 | 14/30 | 451.718 |
| Student v2 | 0.08286657443004192 | 0.08597962908169499 | 5/30 | 14/30 | 426.538 |
| BGE INT8（最終） | 0.24756410256410258 | 0.29073882444494914 | 13/30 | 14/30 | 1331.912 |
| BGE ORT FP32 | 0.2547863247863248 | 0.2968211789346847 | 13/30 | 14/30 | 2407.531 |
| BGE Stage A PyTorch FP32 | 0.2547863247863248 | 0.2968211789346847 | 13/30 | 14/30 | 2835.826 |

v1比でStudent v2のnDCG@5は約6.67倍、Top5根拠ヒット1→5。Nexus単体比ではnDCG/Recall改善・MRR悪化。BGE品質目標未達。歴史的測定は同時負荷条件でなく、蒸留単独の因果効果や速度差を証明しない。p95は追加rerank時間で、検索HTTP時間を含まない。

### 指定根拠が候補内の14問

| Query | Teacher | Student v2 |
|---|---:|---:|
| Q01 | 5 | 4 |
| Q02 | 1 | 7 |
| Q03 | 3 | 3 |
| Q07 | 1 | 2 |
| Q09 | 1 | 5 |
| Q12 | 13 | 13 |
| Q15 | 1 | 14 |
| Q19 | 3 | 18 |
| Q21 | 1 | 17 |
| Q22 | 3 | 20 |
| Q23 | 3 | 12 |
| Q26 | 2 | 19 |
| Q27 | 5 | 2 |
| Q28 | 3 | 9 |

Teacher比改善2、同順位2、悪化10。残り16問は双方null。Top5の理論上限はこの指定根拠・固定候補条件で14/30。BGEは14問中13問、Student v2は5問。未取得根拠はrerankで回復できないが、他の有効回答の有無は未評価。

## 4. 残余リスクと次の判断

- TokenizerのMistral regex警告をStudent v2でも観測。v1とtokenizer.json SHAは同一。警告の因果影響は未分離、無条件のfix_mistral_regex=True適用はしない。
- 弱い名前由来クエリと自然言語検索・候補分布の差は原因仮説。モデル容量・学習量・蒸留条件も未分離。
- 独立holdout・未知リポジトリ・同時負荷・本番統合未検証。
- P3候補: 指定根拠が候補外の16問を優先分析し、候補取得の改善余地を調べる。既知30問は診断専用、後続の独立評価を別途確保する。自然言語クエリと実検索hard negativesによる蒸留改善は別候補。追加学習、量子化、性能再測定、Nexus変更、P3実装は未承認。
- P2の実験は終了可能。PRマージはOwner判断。追加レビューや訂正を自動開始しない。
