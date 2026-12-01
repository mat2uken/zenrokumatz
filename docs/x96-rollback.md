# 旧環境へ戻すための退避確認

対象は運用中の旧版。書込み先の予備媒体や新版の候補ファイルとは分けて保管する。元の起動媒体を削除・上書き・再分割しない。検査に通っても、復元や再起動の許可にはならない。

## 退避物と照合値

退避は機体ごとに分け、独立した保管先を使う。ディレクトリと全ファイルを所有者だけが読める権限にする。トークン、ホスト秘密鍵、設定を共有領域・ログ・Gitに入れない。

| ファイル | `files` の項目 | 内容 |
|---|---|---|
| `old-boot-fat.img` | `boot` | 旧起動FAT区画の全128 MiB。MBRを含まない |
| `old-uboot-env.txt` | `env` | 旧環境の `name=value` の行。画面表示やプロンプトを含まない |
| `old-host-key` | `host_key` | 当該機の旧Dropbear Ed25519秘密鍵 |
| `old-identity.bundle` | `identity` | 個体設定の退避。検査は内容を展開せずSHAだけを比較 |
| `old-root-ext4.img` | `root` | 旧ext4ルートの区画全体。旧ext4起動のunit1だけ必須 |

`rollback.json` は `schema: 1`、`unit`、`old_release`、`legacy_root`、`media`、`root_geometry`、`files` を持つ。`legacy_root` と `media` は旧環境の台帳と一致させる。`files` の各項目に `bytes` と `sha256` を格納する。退避の承認時に取得した `rollback.json` のSHA-256を、退避先とは別に保管する。

`root_geometry` はRAM機では `null`。ext4機では `start_sectors`・`sectors` の組で、単位は512バイト。元の区画から読み取った値を、退避物とは別に控える。退避像のサイズから推測しない。

## 読取り専用の検査

```sh
python3 tools/x96_image.py --fleet <運用台帳> check-rollback --unit <unitN> \
  --old-release <old-id> --backup <private-dir> \
  --manifest-sha256 <independent-pin> --openssl <trusted-absolute-path>
```

unit1では、別保管の実測値を `--root-start-sectors` と `--root-length-sectors` で渡す。どちらかが未記録なら検査は停止する。

照合するのは退避物のバイト、台帳のFAT ID、U-Bootの `aml_dt` と `ethaddr`、SSH公開鍵指紋と秘密鍵の整合、ext4の最低限のサイズ。環境変数を実行しない。結果には環境変数値、秘密鍵、個体束のハッシュを出さない。

## 切戻しを認定する前に

この検査は、実機から退避したことや復元後に動くことまでは証明しない。別に登録した予備媒体に対し、旧媒体・env・個体鍵を揃えた切戻しを現場で確認する。代録・現場電源とUART・操作別承認がなければ、書込み・復元は行わない。
