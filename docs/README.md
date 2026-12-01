# docs/ 索引

ここには、現在の運用・設計・機体の状態を判断するために必要な文書だけを置く。
ログ、履歴、途中の経緯メモ、現状と乖離した文書は Git 管理外の `work/archive/docs/` に移した。

## 運用手続き

- [起動イメージの検査・更新・復旧](ram-rootfs.md) — 3台の実測、現在使える読み取り、配備前の停止条件。
- [NASビルドの現行方針](build-on-nas.md) — 版差・キャッシュ・録画保全。
- [機体台帳](../board/x96max/fleet.json) — ボード、媒体、チューナー、局の検証入力。
- [録画と性能の受入基準](x96-recording-acceptance.md) — 安全に測れる範囲、同条件の比較、録画の停止条件。

## 設計

- [旧環境の退避確認](x96-rollback.md) — 旧FAT・環境・個体設定の照合と切戻しの条件。
- [早期起動の照合契約](x96-early-boot.md) — 起動引渡し、実測、個体設定の模擬検査と実機化の残条件。

- [dt295-external-descramble-design.md](dt295-external-descramble-design.md) — DT295の外部複合設計。
- [dt295-internal-card-feasibility.md](dt295-internal-card-feasibility.md) — 内蔵カード利用の可否。
- [epg-decommission-design.md](epg-decommission-design.md) — EPGホスト廃止の設計。
- [eit-program-names.md](eit-program-names.md) — 放送波EITからの番組名取得。
- [dt295-station-logos.md](dt295-station-logos.md) — 局ロゴ取得とCMカットへの利用。

## 機体の状態

最新の確認は[起動イメージ手順の機体一覧](ram-rootfs.md#現在の状態2026-12-01-jstsshとhttpで確認)を参照。次は当時の検証資料であり、配備の手順ではない。

- [unit2-complete.md](unit2-complete.md) — 2026-11-21時点の完成検証。
- [unit3-status.md](unit3-status.md) — 2026-11-19の構築検証。

検証ログの原本と経緯メモはリポジトリ外に保管している。
