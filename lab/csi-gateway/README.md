# LinuxゲートウェイのWAN障害試験

[English](README_EN.md)

収集APIと同じ `POST /ingest/v1/csi` を受ける試作ゲートウェイである。1件332 BのPCSI v4レコードを含むバッチをSQLiteに保存し、上流の収集APIが受理を返したら送信済みにする。ローカルHTTPの再生試験ではループバック、単一WAN断、OSPF経路切替を試した。実機試験ではESP32-S3からゲートウェイ経由でCloud RunにHTTPS転送し、Cloud Storageへの保存を確認した。

## 仮想ネットワークでの再生試験

[netlab.sh](netlab.sh)はIoT端末、ゲートウェイ、ルーター、上流サーバーを別々のLinuxネットワーク名前空間に置き、vethペアで接続する。ルーターのnftablesは転送をデフォルトで破棄し、IoT端末からゲートウェイ、ゲートウェイから上流へのTCP 8080とその戻り通信のみを通す。

| 接続先 | アドレス | OSPFコスト |
|---|---|---:|
| IoT端末 | `10.203.10.2` | |
| ゲートウェイ | `10.203.20.2` | |
| 上流・主回線 | `10.203.30.2` | 10 |
| 上流・予備回線 | `10.203.40.2` | 100 |
| 上流・ループバック | `10.203.99.2/32` | |

単一WAN試験では主回線を切断してから復旧させる。二重WAN試験ではルーターと上流でFRRoutingを動かし、両方のOSPF隣接関係を確認してから主回線を切断する。ゲートウェイは切替後も上流の同じループバックIPアドレスへ送信する。

### 実行方法

実測ファイルがなくても、Cのテスト用エンコーダが出力する合成レコードで再送処理を確認できる。リポジトリのルートで実行する。

```bash
python3 lab/csi-gateway/smoke.py
```

回線試験にはローカルの計測ファイル（332 B固定長、`PCSI` v4）を毎秒100件、1バッチ100件で再生する。入力が短ければ先頭から繰り返し、各送信バッチには新しい番号を付ける。照合には無線シーケンス番号ではなくバッチ番号と本文を使う。

```bash
python3 lab/csi-gateway/wan_trial.py /path/to/capture.bin \
  --mode loopback --outage-seconds 10 --output-dir /tmp/csi-loopback

sudo python3 lab/csi-gateway/wan_trial.py /path/to/capture.bin \
  --mode single --outage-seconds 10 --output-dir /tmp/csi-single

sudo python3 lab/csi-gateway/wan_trial.py /path/to/capture.bin \
  --mode ospf --output-dir /tmp/csi-ospf
```

Python 3.11以上とNumPyを使用する。`smoke.py` にはC11コンパイラも必要である。名前空間の試験にはLinuxと `iproute2`、`nftables`、`curl` が必要で、OSPF試験ではFRRoutingの `zebra`、`ospfd`、`vtysh` も使う。単一WANとOSPFの試験では名前空間に固有の接頭辞を付け、終了時に削除する。出力ディレクトリにはSQLite、受信したバッチ、ログを保存するため、試行ごとに新しいディレクトリを指定する。

単一WANでは復旧直前に再送待ちバッチ数を記録する。OSPFではカーネルの経路切替と、切断後に追加した最初のバッチの保存確認を別々に測る。いずれも終了時にバッチ番号ごとに保存データと入力を照合する。

### 再生試験の結果

| 試験 | 待機・復旧の観測 | 最終保存 |
|---|---|---:|
| ループバックで収集APIを10秒停止 | 10バッチ・1,000件待機。再起動後 3,573 ms で最初の再送完了 | 17バッチ・1,700件 |
| WSL2で単一WANを10秒切断 | 復旧前に10バッチ・1,000件待機。復旧後 3,676 ms で最初の再送完了 | 17バッチ・1,700件 |
| WSL2でOSPFの主回線を切断 | 予備経路への切替 107 ms、切断後最初のバッチ保存 1,022 ms | 24バッチ・2,400件 |

いずれもバッチの欠落、余分なオブジェクト、内容の不一致は0件だった。ループバックでは[Cのテスト用エンコーダ](../../tests/packet_fixture.c)の3レコードを繰り返した。WSL2の2試験ではGCSから取得した実測100レコードを毎秒100件で繰り返し再生し、各条件を1回測った。収集APIの再起動またはリンク操作の完了を起点とし、約100 ms間隔で確認した。

## 実機からCloud Storageへの転送試験

ESP32-S3のTX/RXを各1台使った。RXからWindowsのWi-Fi側アドレスへHTTPS送信し、ポート転送でWSL2上のゲートウェイにつないだ。ゲートウェイはSQLiteへの保存後にRXへ応答し、Cloud Runの収集APIへHTTPSで転送する。

WSL2上でゲートウェイの実行ユーザーからCloud Runの解決先IPアドレスへのTCP 443を一時的に遮断した。RXからゲートウェイへのLAN接続は維持した。遮断解除後にSQLite上で全件が送信済みになった時点を記録し、Cloud Storageから取得したファイルをSHA-256で照合した（1回計測）。

| 項目 | 観測値 |
|---|---:|
| 遮断前にCloud Storageで確認した実機バッチ | 1バッチ・100レコード（33,200 B） |
| 上流HTTPSの遮断時間 | 10,052 ms |
| 遮断ルールに一致したパケット | 40 |
| 復旧直前の再送待ち | 10バッチ・1,000レコード（バッチ番号 674-683） |
| 遮断解除から全10バッチの送信完了確認まで | 6,448 ms |
| Cloud StorageとのSHA-256照合 | 10/10バッチ一致、欠落0件 |

### 実機試験の手順

RXの `CSI_UPLOAD_URL` にゲートウェイのLAN側HTTPSアドレスと `/ingest/v1/csi` を指定する。サーバー証明書のSANにはRXが接続するIPアドレスまたはホスト名を入れ、試験用CAの公開証明書は `idf.py menuconfig` でRXの証明書バンドルに追加する。収集APIとRXに設定したデバイスID・キーの組を、ゲートウェイにも環境変数 `CSI_DEVICE_KEYS_JSON` で渡す。

```sh
PYTHONPATH=. python3 lab/csi-gateway/gateway.py \
  --listen "$GATEWAY_LISTEN_IP" --port 8444 --db local/outbox.db \
  --tls-cert secrets/gateway.pem --tls-key secrets/gateway.key \
  --upstream "$CLOUD_RUN_URL"
```

新しいDBで起動し、実機バッチがCloud Storageに届いたことを確認してから[実機障害試験スクリプト](hardware_trial.py)をゲートウェイと同じLinuxユーザーで実行する。遮断ルールは同じユーザーからCloud Runの解決先IPアドレスへのTCP 443通信に適用し、試験終了時に削除する。

```sh
sudo -v
python3 lab/csi-gateway/hardware_trial.py --db local/outbox.db \
  --host "$CLOUD_RUN_HOST" --device "$DEVICE_ID" --boot "$BOOT_ID" --seconds 10
```

`pending_ids` に出たバッチだけを空のディレクトリにダウンロードし、[照合ツール](audit.py)で比較する。`FIRST` と `LAST` には対象のバッチ番号を指定する。

```sh
python3 lab/csi-gateway/audit.py --db local/outbox.db \
  --objects local/downloaded --device "$DEVICE_ID" --boot "$BOOT_ID" \
  --seq "$FIRST" "$LAST"
```

OpenSSLがある環境では、`python3 lab/csi-gateway/smoke.py --tls` でHTTPS受信・再送・重複処理をローカル確認できる。

## ファイル構成

- [gateway.py](gateway.py): HTTP/HTTPS受信、SQLiteキュー、上流への再送
- [replay.py](replay.py): 記録ファイル（PCSI v4）の再生クライアント
- [netlab.sh](netlab.sh): Linuxネットワーク名前空間、veth、nftables、リンク操作
- [wan_trial.py](wan_trial.py): ループバック・単一WAN・OSPF試験の実行と照合
- [hardware_trial.py](hardware_trial.py): 実機転送中のCloud Run向けTCP 443遮断と復旧計測
- [audit.py](audit.py): SQLiteの送信履歴とダウンロード済みバッチのSHA-256照合
- [smoke.py](smoke.py): ローカルでの再送・重複・TLS検証
