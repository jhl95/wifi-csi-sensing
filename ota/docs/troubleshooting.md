# トラブルシューティング

## PCからはHTTPSに接続できるがRXはタイムアウトする

Windows上のPC自身から `GET /health` はHTTP 200だった。RXでは `ESP_ERR_HTTP_CONNECT` が出ており、サーバーにRXのリクエストは届いていなかった。Windows Defenderファイアウォールで、試験対象のRXからサーバーのTCP 8445への受信通信を許可した。対象3台からの `POST /ota/v1/check` がHTTP 200になったことをサーバーログで確認した。

## Python 3.13で証明書検証に失敗する

PCの疎通確認で `CERTIFICATE_VERIFY_FAILED: Missing Authority Key Identifier` が出た。試験用のサーバー証明書にAKIがなかった。同じCAでサーバー証明書を発行し直し、厳格な証明書検証と `GET /health` が通ることを確認した。RXに組み込んだCAはそのまま使った。[証明書生成ツール](../tools/lab_ca.py)はサーバー証明書にAKIを付け、厳格モードで検証する。
