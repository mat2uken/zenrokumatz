# X96Max_P Linux 録画端末

X96Max_P 3台を Buildroot/Linux で動かし、放送波から得た番組情報と映像・音声をNASの録画管理へ配信する。機体の状態、検証、イメージの運用方法は [docsの索引](docs/README.md) を参照。

2026-12-01の確認では、unit1はSD上のext4で復旧・稼働中、unit2とunit3はRAM rootfsで稼働中。unit3のSoCはSM1で、U-Bootのプロンプト名から機種を判定しない。

**現在のCLIは検査とローカルファイルの組立て専用。機器への書込み・起動切替は停止中。** [現行手順](docs/ram-rootfs.md) の受入条件を満たすまでは稼働媒体に手を加えない。

NASの録画管理とSTBの責務、ソースの出所はそれぞれ [NAS実装](nas/README.md) と [取得元の固定値](sources.lock.json) を参照。
