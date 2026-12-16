# Docker で Bot の状態を調べる (#93)

ホストの musegadget を使う構成でも、両方をコンテナで動かす構成でも、`bridge` にヘルスチェックが
付きます。新しいイメージと Compose ファイルの両方を反映してください。次の例では単体構成の
コンテナ名を使います。複数台では対象の名前に置き換えます。

```sh
sudo docker inspect --format '{{.State.Health.Status}}' muse-discord-bridge
sudo docker inspect --format '{{range .State.Health.Log}}{{.End}} {{.ExitCode}} {{.Output}}{{end}}' muse-discord-bridge
sudo docker exec muse-discord-bridge python -m muse_discord_bridge.health
```

上から Docker の判定、直近の検査結果、今すぐ 1 回だけ検査するコマンドです。最後のコマンドは
成功すると終了コード 0、失敗すると 1 を返します。Docker の検査履歴に残るため、コマンドの出力は
次の固定語に限ります。

| 検査結果 | 意味と確認すること |
|---|---|
| `healthy` | Bot のイベントループが応答し、起動処理が終わり、Discord Gateway の接続があり、musegadget がローカルの問い合わせに応答した |
| `starting` | 最初の READY、Webhook の準備、スレッドの状態確認、履歴の読み直し、ブリッジの起動のいずれかを待っている。長引くときは Bot のログを調べる |
| `discord-disconnected` | 起動後に Gateway から切断された。Discord との通信を調べる。再接続で READY または RESUMED が届けば、次の検査で再判定する |
| `bridge-unavailable` | Bot の状態確認用ソケットが無い、応答が無い、または応答が不正。起動直後と停止中にも出る。続く場合は Bot のログと負荷を調べる |
| `musegadget-unavailable` | サービスから正常な応答を得られない。musegadget のログ、ソケットのマウントと権限、補助グループを調べる |
| `health-disabled` | `BRIDGE_HEALTH_SOCKET` が未設定。Compose の設定がコンテナに反映されたかを確認する |

## 判定の範囲

- コマンドはまず Bot のイベントループに問い合わせます。Bot はコンテナ専用の一時領域に
  `BRIDGE_HEALTH_SOCKET` (`/tmp/muse-discord-bridge-health.sock`、0600) を開きます。
  ポートの公開や追加の権限は不要です。Compose 以外でこの変数がなければソケットは作りません。
  同じパスに別のファイルやソケットがあれば上書きせず、設定エラーとして Bot の起動を中止します。
- Bot が起動済みで接続中のときだけ、検査コマンドから `MUSEGADGET_SOCKET` へ `muse_name` を
  問い合わせます。名前が未確定でも正常に応答すれば成功です。投稿やチャット購読は行いません。
  問い合わせはそれぞれ 2 秒で打ち切ります。
- この検査だけでは、リモートの Muse との接続、個々の購読、Discord への投稿権限は分かりません。
  送受信に問題がある場合は、登録・購読のログと、テスト用スレッドでの往復を別途確認します。

## 障害と復旧

Docker は 30 秒間隔で検査し、1 回の上限は 6 秒です。起動時の猶予は 3 分で、最初に成功すると
猶予期間中でも通常の判定に移ります。通常の判定で 3 回連続して失敗すると `unhealthy` となり、
検査が成功すると `healthy` に戻ります。スレッド確認と履歴の読み直しにはそれぞれ
`BRIDGE_BACKFILL_TIMEOUT_S` までかかるため、起動に時間を要する設定では `start_period` を調整します。

`unhealthy` だけでは Bot を再起動しません。接続断ではまず自動再接続を待ちます。
musegadget のみを再起動した場合も、共有ボリューム上で作り直されたソケットに接続し直します。
ホストのソケットを使う場合は、ディレクトリが置き換わらないようリポジトリの README にある
`RuntimeDirectoryPreserve=yes` の設定を確認します。

Bot 自体が終了したときは Compose の再起動ポリシーに従います。設定エラーで再起動を繰り返すときは
該当の Bot を止め、ログを確認して設定を修正してから起動します。手作業で再起動する前に、
返答を待っている会話がないことを確かめます。購読が途切れた間の返答は再配信されません (#64)。

### ホストや Docker の再起動後 (#96)

両方の Compose で `bridge` は [`restart: unless-stopped`](https://docs.docker.com/engine/containers/start-containers-automatically/#use-a-restart-policy)
を使います。以前の `on-failure` では Docker デーモンの再起動後に自動復帰しません。
変更を反映するには、対象のプロジェクトでイメージをビルドし、`docker compose up -d` で作り直します。
ホスト側で Docker が自動起動することも確認してください。

保守で止めたままにするときは `docker compose stop bridge` を使います。手動停止した Bot は
デーモンを再起動しても停止したままです。再開は `docker compose start bridge` で行います。
プロセスに直接シグナルを送ると、正常終了でも Docker が再起動することがあります。

[隔離試験](musegadget/README.md#資格情報を使わずに接続を試す) では、テスト用の 2 組で
musegadget の停止と再開、Discord の切断・復帰イベント、Bot の異常終了と手動停止を試せます。
ホストや Docker デーモン自体は再起動しません。
