# P2-B 教師データ生成実績（2026-11-29 JST）

Owner実機ログに基づく記録。原本は未取得、Gitへ登録しない。実行コード a85aaa2cdbbafbf88e8cdb2ffb41766949ed3e0f、Nexus cb8d613eecee3986e9c07c02221ad994de2614e4、seed43、BGE ORT FP32、16 threads / batch1 / max length256。CLI 7m23s、除外101パス、対象249 symbols。Train 1940 pairs / 194 groups、Dev 600 pairs / 60 groups。全件教師スコア生成完了、status SCORED_NOT_APPROVED。生成契約・有限値・分割・入力identity検査を通過した旨のOwnerログ。

| split | SHA-256 |
|---|---|
| train | 5157c485f659f6547e8f7b91d81b8bbdedb5cd91a47216187f58d6fc0c6a133e |
| dev | ca802ad8eb439bed92d3af01a8bf093e0ec884ae5fad508ef10bfb07dbad478a |

Capture SHA 01240724be82d827ac41cf87b9e5f03a7065cbdb5894c93b6e4818748f17e679、旧test SHA cd83cd2bed72da25b9b479b60ba92d561a6aab967eb43fb41e12585024583a4c、Stage B SHA fb8868d4e0dd82a8c915b56fe6af86cbc14e3a2030d1ce957e4714f6adba2c17。教師重み SHA d9e3e081faff1eefb84019509b2f5558fd74c1a05a2c7db22f74174fcedb5286。ONNX 1.23.2 / ORT 1.32.0 / Transformers 4.57.6 / Torch 2.15.0（manifest表記）。Graph SHA model.onnx 43adb9a1f6e1b1434c490a2e519cf986031baa96cf97ec3f1744f5a2da3e61b7、model.onnx.data 87644bdf2a0cf90b131e12377c4da6a6372f6ab3cfc8777072e8488ccaa905fd。

P2-B COMPLETED。追加生成不要。意味的独立性は未証明。Colab用実装は承認済み、実転送・GPU起動・学習は未実施。固定train/dev以外のデータを転送しない。

## 後続実績（2026-11-30 JST）

固定データを用いたColab蒸留学習・モデル回収・既知CPU pilotは完了。再生成なし。詳細は [P2最終実験記録](nexus-distill-v2-20261130.md)。この記録の生成時点の未実施状態は歴史的記録として保持する。
