# 実機試験の手順

ESP-IDF 5.4.3、16 MBフラッシュのESP32-S3受信機、Python 3.11以上、OpenSSLを使用する。以下はWindowsのESP-IDF PowerShellで、リポジトリ内の `ota/` を作業ディレクトリとして実行する。PCとRXを相互に到達できる同じ試験用LANに置く。RXは有効な時刻を取得できるよう、必要に応じて `CSI_NTP_SERVER` を設定する。

RX1で収集再開を確認する場合は、親ディレクトリの [TXプロジェクト](../../firmware/tx) で送信先をRX1のSTA MACに設定する。実機比較では初期設定済みのRXを使用し、全台にWi-Fi経由で更新イメージを配布した。

## 1. 証明書とイメージ

初回はサーバーPCのLANアドレスを証明書に入れる。サーバーの再起動時は同じ証明書を使う。OpenSSLがPATHにない場合は、`lab_ca` に `--openssl <実行ファイルのパス>` を渡す。

```powershell
$lan = Read-Host 'OTA server LAN IPv4'
$root = (Get-Location).Path.Replace('\', '/')
$env:IDF_TARGET = 'esp32s3'

python -m tools.lab_ca $lan local/ota-tls
New-Item -Force -ItemType Directory firmware/rx/secrets | Out-Null
Copy-Item local/ota-tls/ca.pem firmware/rx/secrets/ota-ca.pem

$v1 = @(
    '-C', 'firmware/rx', '-B', "$root/local/build-v1"
    '-D', "SDKCONFIG=$root/local/sdkconfig-v1"
    '-D', 'PROJECT_VER=1.0.0', '-D', 'CSI_CAPTURE_RATE=OFF'
)
$v2 = @(
    '-C', 'firmware/rx', '-B', "$root/local/build-v2"
    '-D', "SDKCONFIG=$root/local/sdkconfig-v2"
    '-D', 'PROJECT_VER=1.1.0', '-D', 'CSI_CAPTURE_RATE=ON'
)

idf.py @v1 build
idf.py @v2 build
```

無線の使用国やSNTPを設定する場合は、先に `idf.py @v1 menuconfig` と `idf.py @v2 menuconfig` の両方で値を揃える。RXに組み込むのは `ca.pem` で、秘密鍵はサーバーの `local/` に保管する。

## 2. 機器別の設定を作り、初回版をUSBで書く

USBポートを実際の割り当てに置き換える。初回版は共通で、機器ごとのID・認証鍵・接続先は `device_cfg` に書く。下の例では、実際にTXからプローブを受けられるRX1だけに `require_csi` を設定する。

```powershell
$ports = @{ rx1 = 'COM4'; rx2 = 'COM7'; rx3 = 'COM8' }
$txMac = Read-Host 'TX STA MAC'
$keys = @{}

foreach ($id in 'rx1', 'rx2', 'rx3') {
    $pop = python -c "import secrets; print(secrets.token_hex(8))"
    $key = python -c "import secrets; print(secrets.token_hex(24))"
    $keys[$id] = $key
    $profile = "local/$id.credentials.json"
    $image = "local/$id.bin"
    $port = $ports[$id]
    @{
        device_id   = $id
        tx_mac      = $txMac
        pop         = $pop
        ota_origin  = "https://${lan}:8445"
        ota_key     = $key
        require_csi = ($id -eq 'rx1')
    } | ConvertTo-Json | Set-Content $profile -Encoding ascii

    python -m tools.prepare_device $profile $image
    if ($LASTEXITCODE -ne 0) { throw "could not prepare $id" }

    idf.py @v1 -p $port flash
    if ($LASTEXITCODE -ne 0) { throw "could not install $id factory app" }

    python -m esptool --chip esp32s3 --port $port write_flash --flash_size 16MB 0x912000 $image
    if ($LASTEXITCODE -ne 0) { throw "could not install $id profile" }
}
$keys | ConvertTo-Json | Set-Content local/ota-device-keys.json -Encoding ascii
```

Wi-Fi接続情報は通常のNVSに保存する。未設定の機器は[既存のWi-Fi設定ツール](../../tools/provision.py)を使用できる。起動ログに出るデバイス名を `--name` に渡し、PoPは上で生成した機器別プロファイルの値を使う。設定後は `idf.py @v1 -p $($ports['rx1']) monitor` などで `boot version=1.0.0 slot=factory` とIP取得を確認する。

## 3. 順次配布と並行配布

サーバー用のPowerShellを別に開く。Windowsのファイアウォールでは、試験対象のRXからサーバーのTCP 8445への受信接続を許可する。サーバーログで3台の更新確認がHTTP 200になることを確認してから配布する。

```powershell
$lan = Read-Host 'OTA server LAN IPv4 used in the certificate'
python -m server.ota_server --db local/ota.db serve --host $lan --port 8445 --cert local/ota-tls/server.pem --key local/ota-tls/server.key --keys local/ota-device-keys.json
```

配布用のPowerShellから、`1.1.0` を登録して順次配布を開始する。測定中はホスト、AP、配布イメージを固定する。全台の `state` が `confirmed` になった時点の `status` を保存する。

```powershell
python -m server.ota_server --db local/ota.db release local/build-v2/csi_rx.bin
$job = python -m server.ota_server --db local/ota.db deploy --mode serial --keys local/ota-device-keys.json 1.1.0 rx1 rx2 rx3 | ConvertFrom-Json
python -m server.ota_server --db local/ota.db status $job.rollout_id
```

別ターミナルを使う場合は、ビルド時と同じ `$v1` と `$ports` を設定しておく。続いて、同じ試験用factoryイメージを入れたRXを `1.0.0` に戻す。シリアルモニターを閉じて `otadata` のみを消去する。各機の `last_seen_ms` が再起動後に更新され、稼働バージョンがすべて `1.0.0` になったことを確認する。

```powershell
python -m server.ota_server --db local/ota.db close $job.rollout_id
foreach ($port in $ports.Values) {
    idf.py @v1 -p $port erase-otadata
    if ($LASTEXITCODE -ne 0) { throw "could not reset $port" }
}
python -c "import sqlite3; db=sqlite3.connect('file:local/ota.db?mode=ro', uri=True); print(db.execute('SELECT id, version, last_seen_ms FROM devices ORDER BY id').fetchall())"
```

同じイメージを並行で配布し、最後の確定報告が届くまで状態を確認する。

```powershell
$job = python -m server.ota_server --db local/ota.db deploy --mode parallel --keys local/ota-device-keys.json 1.1.0 rx1 rx2 rx3 | ConvertFrom-Json
python -m server.ota_server --db local/ota.db status $job.rollout_id
```

比較には `all_confirmed_ms`、`peak_overlapping_transfers`、各機の `download_ms` を使う。実機でCSIが再開したことはRX1のシリアルログで判定する。

## ホスト試験

以下はLinux、macOS、WSLのシェルで実行する。Windows PowerShellでもPythonの単体試験は同じコマンドで実行できる。

```sh
python -m unittest discover -s tests -v
cc -std=c11 -Wall -Wextra -Werror -Ifirmware/rx/main tests/test_ota_outcome.c -o /tmp/ota-outcome
/tmp/ota-outcome
```
