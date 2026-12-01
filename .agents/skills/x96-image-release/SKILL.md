---
name: x96-image-release
description: X96Max_Pの機体を指定した起動イメージの作成・照合・配備判断と、既存録画の受動受入に使う。一般の録画操作や局変更には使わない。
---

# X96Max_P イメージの運用

[現行手順](../../../docs/ram-rootfs.md) と [同梱台帳](../../../board/x96max/fleet.json) を参照する。同梱台帳の個体情報は架空。運用台帳は別保管し、`--fleet <運用台帳>` をサブコマンドの前に指定する。承認の代わりにこのスキルを使わない。実装済みCLIと未認定の作業を、毎回区別する。

## 最初に決める

- `unitN` を必須にする。IP・プロンプト・「ramboot」の名前から推測しない。`python3 tools/x96_image.py inspect --unit unitN` で登録値を確認する。
- 計画のみなら計画で止める。局変更の依頼だけならイメージ操作を開始しない。
- 配布候補なら対象版と別保管の全体/manifest SHA-256を受け取る。書込み許可、試験起動、恒久化は別々。今のCLIにはその3操作がない。オフライン候補を全機分組むときだけ `package-lab --all` を使える。動作しない実験用rootfsに限定し、実機に試し書きしない。

予備媒体のFAT IDを使う普通ファイルは `package-spare-lab --all` と `verify-spare-lab` で検査する。3台分の登録と共通エクスポートのSHAを別保管する。使用条件は[予備媒体の検査専用FAT](../../../docs/ram-rootfs.md#予備媒体idの検査専用fatを作る)を参照。実物の媒体確認や書込み許可とは別。

## 現在使える検査

1. 旧成果物の診断は `python3 tools/x96_image.py verify-export --unit unitN --export <directory>`。DTB・実uImage・CPIOの照合。成功を媒体への書込み許可としない。
2. 完成FAT候補は `python3 tools/x96_image.py verify --unit unitN --release <id> --image <file> --image-sha256 <pin> --manifest-sha256 <pin>`。`fdtget` と `mtools` が必要。候補の中だけからpinを調達しない。不一致なら書込みに進まない。
3. 既存録画は `python3 tools/x96_image.py --fleet <運用台帳> accept --unit unitN`。STBの送出増加・読者数・サービスIDとNASの録画状態を照合する。NASの保存ファイルはこの検査では読まない。STBが403を返す環境では許可済みNASから実行し、許可リストを変更しない。AVとCMはNASの完了partのコピーで別に確認する。`/v1/streams` は開かず、別チューナー起動や再選局、USBリセットはしない。

4. 完了partのコピーに限り `python3 tools/x96_image.py check-part-copy` を使える。[録画と性能の受入基準](../../../docs/x96-recording-acceptance.md)に従い、別保管のMP4・sidecarのSHA-256とEITイベントIDを照合する。合格はSIDの物理的な出所、AV同期、CMの合格ではない。

5. 復号済みのTSコピーは `python3 tools/x96_image.py check-ts-copy` で対象SIDの映像・音声PIDを確認する。先頭番組へ代替しない。専用の `--eit-watch` と採取時刻 `--at-ms` があれば、同じコピーのEITを照合できる。チューナー、ECM、録画原本、稼働ランチャーには触れない。

6. 新旧比較は [性能比較レポート](../../../docs/x96-performance-report.md) に沿って `python3 tools/x96_image.py check-performance` を使う。測定条件とレポートを別保管のSHAで照合する。速くても録画の欠落・誤局・本編誤削除があれば不合格。

7. 保守後の保存報告は `check-backup-coverage` で対象局と前後の重なりを照合する。[同局代録の証跡](../../../docs/x96-backup-coverage.md)を参照。保守開始前には実際に代録が保存されていることを別に確認する。

## 切戻し用の証拠

`check-rollback --unit unitN` は別保管のmanifest pinを使う読み取り検査。[旧環境の退避確認](../../../docs/x96-rollback.md)を参照する。unit1の旧ext4区画の開始と長さは、退避像から推測しない。成功しても復旧試験の合格ではない。

[早期起動の照合](../../../docs/x96-early-boot.md)は架空の個体束と保存データだけで試す。固定ファイルへの展開が成功しても、通常init、ネットワーク、サービスは有効にならない。

`check_signed_operation_fixture` は試験鍵での署名・再利用検査に限る。試験台帳の記録や署名照合の成功を、実機の承認に読み替えない。

## 実機変更に進まない条件

現時点ではここで止める。機体同定・完成像・媒体照合、録画の代替、旧版を戻せること、現場UART/電源と操作別承認が揃わなければ、旧スクリプトや手動コマンドで代用しない。unit1の現行SDはディスクroot、unit3はエンコード中のソフト再起動がハングする。

将来の順序は、共通版生成→完成像検証→登録済み予備媒体へ書込み→読戻し→一時起動→受入→別承認で恒久化。途中の失敗時は次へ進まず、媒体やenvを保存したまま旧版へ切り戻す。本文書は試験起動や永続化の具体操作を発行しない。

3台のラボ像を一式で見直す場合は `verify-lab-fleet` を使う。[引継ぎ](../../../docs/x96-rollout-handoff.md)の停止条件を確認し、生成時の台帳と別保管の照合値を指定する。

## 証跡

`unit`・版、検査した物のSHA、何を確認したか、どの前提で止まったか、旧版の戻し先を出す。鍵・トークンは表示しない。媒体・起動・録画・AV/CMを区別し、未測定項目を合格として扱わない。
