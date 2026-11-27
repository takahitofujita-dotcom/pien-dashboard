# 米国株 天井・底シグナル（自動更新）

YouTube動画で紹介された4つの相場モデル（有頂天・パニック・潮位・バブル判定）を、元データから毎日自動で計算するダッシュボード。
GitHub Actions が米国市場の引け後（火〜土 07:30 JST）に計算し、GitHub Pages のページが書き換わる。

## 構成
```
index.html                  ダッシュボード本体（data/dashboard.json を読んで描画）
scripts/update.py           材料値の取得 → 点数計算 → dashboard.json
config/thresholds.json      各材料のしきい値（推定値。ここを直せば点数の付け方が変わる）
manual/eps.csv              潮位モデルの「予想EPS修正ランプ」手入力（週, 点数）
manual/overrides.csv        CAPE・証拠金債務の手動上書き（取得失敗時用）
reference/*.csv             動画で読み上げられた値（答え合わせ用・Claudeのダッシュボードから移したもの）
```

## 材料と取得元
| モデル | 材料 | 取得元 |
|---|---|---|
| 有頂天（日次） | NDX 200日線乖離・RSI(2)、STLFSI4 | Yahoo Finance ^NDX、FRED STLFSI4（週次を日次に引き延ばし） |
| パニック（日次） | VIX÷VIX3M、VIX、NDX RSI(2) | Yahoo Finance ^VIX ^VIX3M ^NDX |
| 潮位（週次） | 予想EPS修正ランプ×2、米10年実質金利13週変化 | **手入力**、FRED DFII10 |
| バブル判定（月次） | シラーCAPE、証拠金債務前年比、月末200日線乖離 | multpl.com、FINRA Margin Statistics、^NDX |

## 点数のしきい値について
動画で「この値で何点」と読み上げられた組から境目を推定したもので、公式値ではない。
`config/thresholds.json` の `basis` に、動画で確認できた境目（observed）か仮置き（guess）かを書いてある。
ページ下部の「動画との答え合わせ」で、自前計算と動画の点数の一致率が見られるので、ずれる材料のしきい値を調整する。

## 週1回の手入力（潮位モデル）
`manual/eps.csv` に1行足す（GitHubのWeb画面からでも編集可）。
```
week,eps_pt,memo
2026-11-27,5,ランプ1つ
```
`week` はその週の金曜日。入力が古いままだと、カードに「○週前の入力を引き継いでいます」と出る。

## セットアップ
1. 新しいリポジトリに push
2. Settings → Actions → General → Workflow permissions を「Read and write」に
3. Actions → update-dashboard → Run workflow で初回実行
4. Settings → Pages で `main` / `(root)` を公開

## 止まったときは
Actions のログと、ページ最下部の「今回取得できなかったデータ」を見る。1つの取得元が失敗しても他は更新され、そのモデルのカードに「一部の材料が取得できず」と出る。

## 変更履歴
- 2026-11-27（Claude Code で初回の実データ確認）
  - FINRA：現行ファイルの年月が `2026-10` 形式になっていて読めなかったので、旧形式 `Oct-26` と両方読めるようにした
  - STLFSI4：付け日+7日（公表ラグ）から使うようにした。これで有頂天モデルの材料が動画と全件一致（42/48 → 48/48）。しきい値は変えていない
  - 証拠金債務：月 M の判定に FINRA の M-1 月分を使うようにした（公表ラグ）。動画の 2026-05=+53.3%・2026-10=+31.4% は FINRA の4月分・9月分と一致する
  - multpl.com に手元の回線から接続できなかった（接続拒否）。2026-05 と 2026-10 の CAPE を `manual/overrides.csv` に入れた。Actions から取れるかは未確認
- 2026-11-27：表示名を「ピエン4モデル」から「米国株 天井・底シグナル」に、「頂点モデル」を「有頂天モデル」に変更（ローカル版と同じ名前にそろえた）。リポジトリ名と URL は変えていない
- 2026-11-27：CAPE の取得元に shillerdata.com（Shiller教授の公式 ie_data.xls）を追加。順番は overrides.csv → multpl.com → shillerdata.com。公式値は原作カードと 0.1〜0.5 ずれる（2026-05：40.25 対 40.11、2026-10：40.12 対 40.60）。2026-05 と 2026-10 は overrides.csv の原作値を優先している
