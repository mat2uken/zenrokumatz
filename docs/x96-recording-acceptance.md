# 録画と性能の受入基準

イメージ変更の判断には、同じ端末・局・入力・負荷で取り直した変更前の値（B）を使う。下表には旧版で短時間に測った値を記す。新版は同じ条件で測り直す。

| 指標 | 基準の記録 | 検証と暫定合格条件 |
|---|---|---|
| 冷起動 | 旧unit3は電源→login約45秒 | 代録下で3回。login・NAS初断片とも最悪値 ≤1.1B |
| ビルド | 旧NASのwarm更新は1台数分。cold未計測 | 3台分の生成・照合。cold ≤B、warm ≤0.8Bを目標 |
| 配信遅延 | 未測定 | 隔離TSの同じフレームを刻印、NAS着の定常p95 ≤1.1B |
| CPU | 旧稼働版で177秒平均 59.1/61.3/61.6% | `/proc/stat`を5秒間隔。同局p95 ≤B＋5ポイント |
| メモリ | 旧稼働版の空き 1416272/2920784/2525724 kB | 最小MemAvailable ≥0.9B。OOM・swap・CMA枯渇なし |
| 録画 | 40秒確認では各機送出 +20、drop +0 | 受動監視と完了partの検査。未承認の空白・誤局なし |
| CM検出 | 過去の2素材で検出小計 148.581/50.617秒 | 局別に動画1時間当たりのp95 ≤1.2B。本編誤削除なし |

過去値の条件は [unit3の起動記録](unit3-status.md)、[NASビルド](build-on-nas.md)を参照。CMの詳細な測定記録はリポジトリ外に保管した。CPU・メモリの欄は2026-12-01のSSHで採ったunit1、2、3の順。録画は同日の許可済みNASから `/v1/status`、`/v1/program`、`/api/nodes` を確認した結果。

新旧の測定値は[性能比較レポート](x96-performance-report.md)にまとめる。履歴の短時間測定や合成試験は、配備の合格に使わない。

変更は一度に1要因。初回は6000k、GOP 60、spool 192 MiBを維持する。32 MiBの復号TSリングとspoolを同時に変えない。配信遅延はGOP周期と別に測る。bwdifや特徴量を変える場合は、再生・AV同期・特徴量の件数とPTS・CM結果も比較する。

本編が先頭、1segが先頭、対象SIDなしの3種のTSで、PAT/PMTから本編映像と対応音声を選び、EITとNASの番組IDが同じSIDになることを確認する。復号前のECMは削らない。CMは固定コピーで測り、原本は変更しない。

## TSコピーでの対象番組の選択

復号済みのローカルTSコピーを使う。188バイト区切りで32 MiBまで。別保管のSHA-256を渡し、`fd` 入力に対応するffprobeで番組一覧を調べる。

```sh
python3 tools/x96_image.py check-ts-copy --unit <unitN> \
  --ts <copy.ts> --ts-sha256 <ts-pin> --ffprobe <trusted-absolute-path>
```

台帳のSIDに属する映像・音声のPIDだけを返す。本編より先に低解像度の番組が現れても、先頭の映像や別SIDへ切り替えない。対象なし、別番組とPIDが重複、HD映像とAAC音声が各1本に決まらない場合は停止する。

同じTSのEITも調べる場合は、オフライン検査対応の `--eit-watch <trusted-absolute-path>` と、採取時刻の `--at-ms <unix-ms>` を加える。現在時刻や対象外の番組へ切り替えない。EITのSID・ネットワークIDと、台帳に登録があるTSIDを照合する。PATにあるPMTのPIDも映像・音声の検査結果と比較する。指定時刻を含む3分以上のイベントを扱う。保存範囲でPATやEITが変わって照合できない場合は停止する。EITが返す `event_id` を、同じ番組の完了part検査に使う。

番組選択は保存した範囲だけを確認する。チューナーを開かず、TSとECMを書き換えない。実機のランチャー、長時間のPID変化、TSとNAS完了partが同じ番組に由来することは別途確認する。

## 完了partのオフライン検査

同じ完了partのMP4とsidecarを、録画領域とは別の私有領域へコピーする。両方のSHA-256と、別に保存したEITのイベントIDを同じpartの証拠として控える。sidecarからイベントIDを転記しない。原本や稼働中のpartを検査対象にしない。

```sh
python3 tools/x96_image.py check-part-copy --unit <unitN> \
  --mp4 <copy.mp4> --mp4-sha256 <mp4-pin> \
  --sidecar <copy.json> --sidecar-sha256 <sidecar-pin> \
  --event-id <eit-event-id> --ffprobe <trusted-absolute-path>
```

SID、ネットワークID、設定上の局番号、イベントIDを照合する。sidecarが欠落なしの完了を示すことも確認する。MP4は2 GiBまで。`fd` 入力に対応するffprobeが必要で、走査は240秒で打ち切る。映像は1280×720以上のH.264/HEVC、音声はAACを1本ずつ要求する。低解像度の映像は通さない。

MP4自体からSIDは確認できない。この検査だけで、MP4とsidecarが元から同じpartだったことや、EITの元データ、AV同期、時間の連続性、CMの結果は証明できない。別の受入試験が必要。

## 本番の受動監視

本番の監視は `python3 tools/x96_image.py --fleet <運用台帳> accept --unit <unitN>` と既存NAS録画を使用。検証目的の第2読者は作らない。配備後は各機を24時間、全体を72時間測る。番組境界・日またぎ・04:10を含める。代録と切戻しがない状態では配備しない。保守後は[同局代録の証跡](x96-backup-coverage.md)で、対象局と本録画前後の重なりを照合する。
