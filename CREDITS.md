# CREDITS — 使わせていただいた公開モデル・実装

このキットのリスナー（listener.py）は私たちの環境で書いたものですが、耳と口の実体は公開されたモデルと実装です。出どころを明記します。各氏・各団体への感謝を込めて。

## 耳（音声認識）

- **Haas-ja** — Third Intelligence による日本語音声認識モデル（2026-12-18 公開）。GGUF 版と推論コード（Haas-ASR）を使わせていただいています。
  - https://huggingface.co/third-intelligence/Haas-ja-v1.5
  - https://github.com/third-intelligence/Haas-ASR
- **まめ_りんご（@memuringo7544）** — Haas-ja-v1.5 を紹介するポストが、この仕組みの耳が揃うきっかけになりました。

## 口（音声合成）

- **Irodori-TTS** — Aratako 氏による音声合成モデル。返事の声に使わせていただいています。
  - https://github.com/Aratako/Irodori-TTS
  - https://huggingface.co/Aratako/Irodori-TTS-v5-Small
- **PDD 蒸留モデル** — DeNA が Irodori-TTS v5-Small を蒸留した高速版。GGUF 版の配布と、speech.cpp 系の推論実装（irodori-cpu 等）の公開にも感謝します。
  - https://huggingface.co/sakasegawa/Irodori-TTS-v5-Small-PDD-4step-GGUF
  - https://github.com/nyosegawa/speech.cpp

## 断り書き

- 各モデル・実装のライセンスと利用条件は、それぞれの配布元に従ってください。このリポジトリの MIT ライセンスは、listener.py、run_listener.bat と付属ドキュメントにのみ適用されます。
- このキットは上記の公開物の「利用者」としての構成記録であり、各プロジェクトの公式な派生物ではありません。
- 誤記・取り違えに気づいた方は、Issue 等でご指摘いただけると助かります。確認のうえ訂正します。
