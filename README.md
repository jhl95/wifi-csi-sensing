# Wi-Fi CSI Sensing

Wi-Fiのチャネル状態情報（CSI）を用いた非接触行動認識の研究で、計測システムの設計、組込み実装、データ収集、信号処理、FAR-RCの設計・実装と実験評価を担当した。見守りアプリのクラウド連携をきっかけに、実機のHTTPS転送とLinuxゲートウェイのWAN障害試験にも取り組んだ。

**研究・開発ポートフォリオ** [leejeongheon-engineering.jhl1346.workers.dev](https://leejeongheon-engineering.jhl1346.workers.dev/)

[トラブルシューティング](docs/troubleshooting.md) | [FAR-RC](far_rc/README.md) | [English](README_EN.md)

```mermaid
flowchart TD
    TX["ESP32-S3 TX"] -->|"ESP-NOW プローブ"| RX["ESP32-S3 RX<br/>CSI計測・332 Bレコード化"]
    RX -->|"HTTPSで直接送信"| RUN["Cloud Run<br/>認証・検証・保存"]
    RX -->|"WAN障害試験"| GW["Linuxゲートウェイ<br/>SQLiteに保存・再送"]
    GW -->|"HTTPSで中継"| RUN
    RUN --> GCS["Cloud Storage<br/>CSIバッチを保存"]
    GCS -->|"Eventarc・状態更新サービス"| DB["Firebase<br/>収集状態を更新"]
```

## 実装と検証

1. [CSIの計測と保存](#csiの収集)では、ESP32-S3で計測したCSIを332バイトのレコードにまとめ、HTTPSで送信してCloud Storageに保存する。
2. [WAN障害試験](lab/csi-gateway/README.md)では、LinuxゲートウェイでWAN復旧後の再送とOSPFによる経路切替を検証した。
3. [受信機のWi-Fi OTA](ota/README.md)では、受信機3台で順次配布と並行配布を比較した。計測用ファームウェアの設定を保つため、専用のパーティション構成と初回起動診断を備えたOTA用受信機は `ota/` で分けてビルドする。

## CSIの収集

TXはESP-NOW（2.4 GHz、HT20、MCS0 LGI）で、32ビットの送信シーケンス番号と32ビットのFreeRTOS tickを10 ms周期で送信する。RXの `csi_callback` は、指定したTXのCSI 128バイトと受信時刻などのメタデータを `csi_sample_t` に格納する。有効なTXプローブからシーケンス番号とtickを取り出し、ゲイン補正を処理してからキューに入れる。`packet_task` が独自定義のバイナリ形式（332バイト・CRC32付き、識別子 `PCSI`）にシリアライズする。

| モード | データ経路 | 実機での確認結果 |
|---|---|---|
| 固定チャネル計測 | 受信キュー32件 → UART0 → PC | 5分間で30,004レコード、100.003 Hz。受信キューのドロップ、UARTエラー、デコード拒否はいずれも0件 |
| Wi-Fi接続時の収集 | 受信キュー64件 → PSRAMバッチ（最大100レコード × 8スロット） → HTTPS → Cloud Run → Cloud Storage | GCSから取得した33,200 B（100レコード）のCRC32を確認 |
| 収集状態の更新 | オブジェクト作成 → Eventarc → 別のCloud Runサービス → Firebase Realtime Database | 重複・過去イベントの再送とRX再起動を検証 |

記録形式はリトルエンディアンで、先頭4バイトの識別子は `PCSI`。生CSIとゲイン補正済みCSIは、それぞれ128バイトを虚部・実部の順に記録する。

| バイト位置 | 内容 |
|---|---|
| 0-3 | 識別子 `PCSI` |
| 4 | フォーマットバージョン（`4`） |
| 5-319 | 残りのヘッダ、受信メタデータ、CSI、ゲイン補正関連情報 |
| 320-323 | TXシーケンス番号 |
| 324-327 | TX tick |
| 328-331 | 先頭328バイトのCRC32 |

## チャネル制御

TXは使用国で利用できる1-11chを、既定の送信周期では500 ms間隔で探索する。RXから応答元MAC、フレーム識別子、現在のチャネルが一致するACKを受けると固定し、ACKが4秒間途絶えると探索を再開する。TXの送信セマフォは未完了の送信要求を1件に制限し、RXでは8項目のACKキューを別タスクで処理する。

## Cloud Run

高齢者見守りアプリ「Ongyeol Island」ではクラウド連携を担当した。開発アプリからBLEでWi-Fiを設定し、実機からCSIをHTTPSで送信した。この経験をもとに、別のGCPプロジェクトでCloud Storageへの保存とFirebaseの収集状態（`batch_received`）の更新を確認した。`prediction_available` と `alert_enabled` はともに `false` に固定している。

BLEの初期設定にはESP-IDFのSecurity 1と機器固有のPoPを使う。HTTPS収集API用のデバイスキーは別に管理する。NVSの接続情報で起動時に自動接続する。起動時に接続できない場合にBLE設定へ戻るには、`CSI_REPROVISION_ON_TIMEOUT` を有効にする。

受信機は最大100レコード（33,200 B）を1バッチとし、最初のレコードから1秒、100件到達、200 msの無入力のうち最初の条件で確定する。PSRAMの8スロットを確保できなければ内部RAMの2スロットを使う。別タスクで初回を含めて最大3回送信し、再試行まで500 ms、次は1,000 ms待つ。

収集サーバーはリポジトリのルートから `docker build -f cloud/Dockerfile -t csi-ingest .` でビルドする。実行環境に `CSI_DEVICE_KEYS_JSON` と `CSI_BUCKET` を設定する。ローカル保存の試験には `CSI_LOCAL_DIR` を利用する。

- `GET /health`: サーバーの状態確認
- `POST /ingest/v1/csi`: 端末認証、長さ・CRC32の検証、CSIバッチの保存。同じIDと本文の再送はHTTP 200（`new=false`）、同じIDで本文が異なる場合はHTTP 409

状態更新は認証済みのEventarcリクエストを受ける別サービスで行う。Firebaseトランザクションでオブジェクトの作成時刻、`boot_id`、バッチ番号を比較する。`CSI_BUCKET` と `FIREBASE_DATABASE_URL` を設定し、以下のコマンドでハンドラを実行する。

```sh
python -m pip install firebase-admin functions-framework
functions-framework --source cloud/state_update.py --target storage_event --signature-type cloudevent
```

## 実機検証での改善

- HTTPS転送のボトルネック：損失箇所をカウンタで切り分け、バッチの確定タイミングを修正した。HTTPクライアントの再利用も行い、転送性能を55.4から99.9レコード/秒に改善した。最後の約70秒の計測区間では、受信キューのドロップとアップロード損失はいずれも0件だった。
- TXシーケンス番号の重複：UART計測で検出した重複45件についてTX tickとWi-Fiシーケンス番号が一致することを確認した。重複を除くと、TXシーケンス番号の逆行は0件、欠落は34件だった。
- Cloud Runの404エラー：比較用サービスと収集APIの応答を調べ、外部からのヘルスチェックを `/health` に変更した。実機からのHTTPS転送とGCSへの保存を確認した。

詳しい計測値、原因の切り分け、対処は[トラブルシューティング](docs/troubleshooting.md)に記録している。

## LinuxゲートウェイのWAN障害試験

直接アップロードの[DNS障害試験](docs/troubleshooting.md#dns障害時のバッチ再送)をもとに、LinuxゲートウェイにSQLiteの送信キューを設けた。実機試験ではESP32-S3のRXからHTTPSで受信し、Cloud Runへの送信を10,052 ms遮断した。遮断中にたまった10バッチ（1,000レコード）は復旧後6,448 msで全件の送信完了を確認し、Cloud Storageから取得した全10件のSHA-256がゲートウェイの記録と一致した。

Linuxネットワーク名前空間を使った再生試験では、単一WANの復旧後の再送と、二重WANでのOSPF経路切替を測った。[試験の構成・計測値・再現手順](lab/csi-gateway/README.md)を参照。

## FAR-RCの研究

TX 1台とRX 3台を用いた論文の実験では、一般室内（E1）で93.83%、防音室（E2）で96.00%の分類精度を得た。E2の参加者3名はE1にも参加している。[FAR-RCのコードと評価条件](far_rc/README.md)にモデル構成と実験結果をまとめた。

本リポジトリのTX/RX各1台の実機試験では、CSIの収集、転送、保存、状態更新を確認している。

## 後続開発

[ESP32-S3受信機のWi-Fi OTA](ota/README.md)では、受信機3台に同じファームウェアをHTTPSで配布した。順次・並行の両方で全台が更新を確定し、全台の確定までの時間をそれぞれ71.950秒、40.551秒と計測した。受信機1台では更新後のCSI収集再開も確認した。

## ソースコード

| 機能 | 関連ファイル | 実装内容 |
|---|---|---|
| 計測 | [送信](firmware/tx/main/probe_tx.c)、[受信](firmware/rx/main/csi_rx.c) | HT20、MCS0 LGI、10 ms周期の送信、CSIコールバック、ゲイン補正 |
| バイナリ形式 | [Cシリアライズ](firmware/rx/main/csi_packet.c)、[Pythonデコーダ](cloud/csi_packet.py) | 独自バイナリ形式（332バイト、リトルエンディアン、識別子 `PCSI`）、虚部・実部の順序、有効サブキャリア56本、CRC32 |
| チャネル制御 | [共通形式](firmware/probe_wire.h)、[応答](firmware/rx/main/channel_ack.c)、[送信制御](firmware/tx/main/probe_tx.c) | チャネル探索（1-11ch）、ACK検証、TX送信およびRX ACK送信完了のセマフォ |
| 初期設定・転送 | [Wi-Fi設定](firmware/rx/main/wifi_setup.c)、[PCツール](tools/provision.py)、[アップロードタスク](firmware/rx/main/https_upload.c) | BLE Security 1とPoP、NVSからの再接続、PSRAM/内部RAMのバッチバッファ、最大3回の送信試行、損失カウンタ |
| クラウド保存・状態更新 | [収集API](cloud/ingest.py)、[状態更新](cloud/state_update.py) | デバイス認証、長さ・CRC検証、重複保存の防止、Firebaseトランザクション |
| WAN障害試験 | [手順・計測結果](lab/csi-gateway/README.md)、[再送](lab/csi-gateway/gateway.py)、[ネットワーク構成](lab/csi-gateway/netlab.sh)、[計測](lab/csi-gateway/wan_trial.py)、[再生](lab/csi-gateway/replay.py)、[実機試験](lab/csi-gateway/hardware_trial.py)、[照合](lab/csi-gateway/audit.py)、[スモークテスト](lab/csi-gateway/smoke.py) | HTTPS/HTTP受信、SQLiteでの待機・再送、実機からのクラウド転送復旧、OSPFによる予備経路への切替 |
| 分類アルゴリズム（FAR-RC） | [前処理](far_rc/preprocess.py)、[リザバー](far_rc/reservoir.py)、[カーネル](far_rc/kernel.py) | 位相・振幅に基づく4分岐の特徴抽出、受信機ごとの特徴の統合、カーネル分類 |

## 実行環境

PC側はPython 3.11以上とC11コンパイラを使用する。以下のコマンドはリポジトリのルートで実行する。コンパイラを変更する場合は環境変数 `CC` を指定する。

```sh
python -m pip install numpy pyserial pandas
python -m unittest discover -s tests -v
```

FAR-RCのリザバー演算のテストにはPyTorchも必要になる。

ESP-IDF 5.4.3で `firmware/tx` と `firmware/rx` をそれぞれビルドする。新規のプロジェクトは `idf.py set-target esp32s3` で初期化する。既存プロジェクトではターゲットを維持し、`idf.py menuconfig` で使用国と相手側のSTA MACアドレスを設定してから `idf.py build` を実行する。

- UART：TXの `CSI_FIXED_CHANNEL` とRXの `CSI_SERIAL_CAPTURE` を有効にし、双方のチャネルを合わせる。UART0（GPIO43/44）、921600 bps、8N1。シリアルモニタを終了してから、PORTをRXのポートに置き換えて実行する。
- HTTPS：両方のオプションを無効にし、RXのPoP、デバイスキー、デバイスID、収集URLを設定する。試験ボードはFlash 16 MB、Octal PSRAM 8 MB（80 MHz）を使用した。BLE設定にはESP-IDFのPython環境とbleakが必要になる。

```sh
python -m tools.read_csi --port PORT --baud 921600 --seconds 15 -o capture.bin
python -m tools.read_csi capture.bin
python -m pip install matplotlib
python -m tools.plot_csi capture.bin --corrected -o capture.png
```

`plot_csi.py` はレコードごとの振幅と位相を描画する。ゲインの基準値を収集する区間は補正後のグラフから除外する。`--title` でタイトルを設定できる。

`capture.bin` にはMACアドレスが含まれるため、コミットしない。`read_csi.py` は同名の計測ファイルがある場合に処理を中止する。
