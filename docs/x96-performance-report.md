# 性能比較レポート

[録画と性能の受入基準](x96-recording-acceptance.md)に従い、旧版と新版の測定値を、録画原本とは別に保存する。比較ツールは録画・機器・NASを開かない。試験条件と測定の出所は別の記録で確認する。

## 比較条件

比較前に、各機の局、試験素材、負荷、観測間隔、ビルド環境、並列数を記録し、条件記録のSHA-256を別保管する。比較したい版や設定以外の条件は揃える。各測定レポートのSHA-256も、そのファイルとは別に保管する。

## レポート形式

JSONの最上位は `schema`（整数1）、`release`（版名）、`scenario_sha256`、`build`、`units`。`units` に `unit1`、`unit2`、`unit3` をすべて入れる。未知のフィールドは使わない。

| 場所 | フィールド | 入れる値 |
|---|---|---|
| `build` | `cold_ms`、`warm_ms` | 3台分の生成・検査に要した時間を各3回。単位はms |
| `build` | `cache_mixed` | 他の版や機体の生成物、別の作業領域のキャッシュが混ざれば `true` |
| 各機 | `sid`、`input_sha256` | 台帳のSID、比較用TSコピーのSHA-256 |
| 各機 | `boot_login_ms`、`boot_first_part_ms` | 電源投入からログインとNAS初断片までの時間を各3回 |
| 各機 | `latency_ms` | 入力とNAS着との定常遅延。20〜2,000件。同じ計測点で旧版と件数を揃える |
| 各機 | `cpu_bp`、`mem_kib` | CPU使用率は百分率の100倍、メモリはKiB。5秒間隔で20〜2,000組 |
| 各機 | `cm` | `copy_sha256`、`media_ms`、`detect_ms` の組を3〜300件。旧版と同じ素材と長さで測る |
| 各機 | `quality` | 下記の違反件数。未測定を0にしない |

`quality` には次の項目をすべて入れる。

- 録画: `drops`、`recording_gaps`、`wrong_sid`
- リソース: `oom_events`、`swap_events`、`cma_failures`
- CM検出: `main_content_deletions`

旧版で違反が1件でもあれば比較の基準にしない。新版で1件でもあれば、速くても不合格。

保存済みの `/proc/stat` 前後差分と後時点の `/proc/meminfo` を `x96_perf_proc.proc_sample` に渡すと、`cpu_bp` と `mem_kib` が得られる。5秒間隔で取得したかは別に確認する。`MemFree` で代用しない。新版の `MemAvailable` が0なら性能不合格。旧版の最小値が0なら比較の基準にしない。

## 判定

```sh
python3 tools/x96_image.py check-performance \
  --baseline <old.json> --baseline-sha256 <old-pin> \
  --candidate <new.json> --candidate-sha256 <new-pin> \
  --scenario-sha256 <scenario-pin>
```

起動は最悪値、ビルドは中央値、遅延とCPUは昇順の `ceil(0.95×件数)` 番目を比較する。メモリは最小値。CMは動画1時間当たりの検出時間に換算し、同じ方法でp95を比べる。表示の丸めは合否に使わない。

終了コードは合格が `0`、ファイル・条件が不適切なら `2`、比較できたが不合格なら `3`。数値が合格でも、同局代録、物理媒体、切戻し、操作別承認の代わりにはならない。
