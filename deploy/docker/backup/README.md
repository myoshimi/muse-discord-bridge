# Docker で稼働中の Bot の DB をバックアップする (#94)

Linux ホストの Python 3.11 以降 (標準ライブラリのみ) と Docker CLI を使います。
コンテナ名を指定するので、ホストのソケットを使う構成と、musegadget もコンテナで動かす構成の
どちらでも使えます。併用する場合はコンテナごとに設定してください。Bot を停止する必要はありません。

- 対象はコンテナの `/data/bridge.sqlite3` (版 7 以降) です。設定ファイル、トークン、
  musegadget のペアリングやホームは含みません。
- スレッド名や ID、転送待ちの本文などが含まれます。バックアップには実行者以外が読めない
  ローカルの保存先を使います。暗号化は行いません。同じホストの故障に備えるには、
  別途、世代ファイルを暗号化した外部ストレージに複製してください。
- `docker exec` で Bot と同じユーザーから DB を読み取り専用で開き、SQLite のオンライン
  バックアップ API で WAL のコミットも取り込みます。コンテナの `/data` とホスト側の保存先に
  それぞれ DB 1 個分以上の空きが必要です。コンテナ内の一時コピーは転送後に消えます。
- ホストで SQLite の整合性、外部キー、版、主要な表と列を検査します。保存先ではハードリンクと
  ファイルロックを使います。DB を開いての移行や Bot の起動は行いません。

## 導入と手動実行

このディレクトリで実行します。例では rootful Docker と systemd を使います。Docker へのアクセス権は
ホストを管理できる人にだけ与えてください。スクリプトの設置先と各ディレクトリの親も管理者だけが
書ける場所にします。

```sh
sudo install -d -o root -g root -m 0755 /opt/muse-bridge-backup
sudo install -o root -g root -m 0644 bridge_backup.py snapshot.py /opt/muse-bridge-backup/
sudo install -d -o root -g root -m 0700 /var/backups/muse-bridge /etc/muse-bridge-backup
BOT=muse-discord-bridge
# 複数台の例では BOT=muse-contained-b-bridge
sudo python3 -I -c 'import os,sys; os.umask(0o077); open(sys.argv[1],"xb").write(os.urandom(32))' \
    "/etc/muse-bridge-backup/$BOT.key"
```

鍵の作成はコンテナごとに 1 回だけです。既存の鍵は上書きしません。
鍵はバックアップとは別の安全な場所にも保管してください。紛失すると認証付きの復元ができません。

```sh
bridge_backup() {
    sudo /usr/bin/python3 -I /opt/muse-bridge-backup/bridge_backup.py \
        --root /var/backups/muse-bridge --container "${BOT:?}" \
        --key-file "/etc/muse-bridge-backup/$BOT.key" "$@"
}
NAME=$(bridge_backup create --keep 14) && bridge_backup verify "$NAME"
```

成功した `create` はファイル名だけを標準出力に書きます。保存先は
`/var/backups/muse-bridge/$BOT/$NAME` です。ファイル名には UTC の作成時刻と、コンテナ名・
作成時刻・DB 全体に対する HMAC-SHA256 を含めます。移送時もファイル名は維持してください。
鍵は 32〜4096 バイトで、実行者所有の通常ファイル (0600 または 0400) とします。
`--key-file` を省くと SHA-256 による破損検査だけになります。ファイルを差し替えてダイジェストも
作り直せる相手には無効です。認証付きの世代には検査・復元時にも同じ鍵が必要です。

作成したファイルは 0600、ディレクトリは 0700 です。他のコンテナの世代は整理しません。
新しい世代を検査して保存した後、同じコンテナ・認証方式・鍵で検査に通った世代を新しい順に
指定数だけ残します (既定 14、最小 1)。破損・鍵違いなどで検査に通らない世代は警告し、削除しません。
時計が巻き戻った場合の未来の日付の世代も残します。失敗や警告があれば、空き容量、Bot の起動状態、
ファイルと鍵の権限、コンテナ名、同時実行の有無を調べます。更新前に取った切り戻し用の DB は
自動整理の対象ディレクトリとは別に保管してください。

## 復元の練習

Bot や Docker にアクセスせずに検査できます。上の `BOT` と関数を使います。
別のシェルで行うときは、変数と関数を設定し直し、`NAME` に復元したい世代のファイル名を入れます。

```sh
DEST=$(sudo mktemp -d /var/backups/bridge-restore.XXXXXXXX) &&
    bridge_backup restore "$NAME" "$DEST" &&
    sudo stat "$DEST/bridge.sqlite3"
```

保存先の外の新規または空の専用ディレクトリだけに `bridge.sqlite3` を作ります。
コピー後にもう一度検査します。既存の DB や `-wal`・`-shm` などがある場所は拒否します。
稼働中の DB は差し替えません。実際に切り戻す際は対象の Bot を停止し、現在の DB と付随する
`-wal`・`-shm` を一緒に退避します。上の例で復元したファイルは root 所有で、Bot の UID 10001
からは読めません。所有者を合わせた一時コピーを作り、停止済みコンテナのボリュームに配置します。
退避先とバックアップ本体の権限は変えません。

```bash
# 対象を停止、退避した後の例。BOT と DEST は上の手順の値
(
    set -eu
    test "$(sudo docker inspect -f '{{.State.Status}}' "${BOT:?}")" = exited
    IMAGE=$(sudo docker inspect -f '{{.Image}}' "$BOT")
    STAGE=$(sudo mktemp -d /var/backups/bridge-stage.XXXXXXXX)
    sudo install -o 10001 -g 10001 -m 0600 "${DEST:?}/bridge.sqlite3" "$STAGE/bridge.sqlite3"
    sudo docker run --rm --network none --read-only --cap-drop ALL --volumes-from "$BOT" \
        -v "$STAGE/bridge.sqlite3:/restore.sqlite3:ro" --entrypoint python "$IMAGE" -I -c '
import os, shutil, tempfile
dest = "/data/bridge.sqlite3"
if any(os.path.lexists(dest + suffix) for suffix in ("", "-wal", "-shm", "-journal")):
    raise SystemExit("move the previous database and its sidecars first")
with tempfile.NamedTemporaryFile(dir="/data") as tmp, open("/restore.sqlite3", "rb") as src:
    shutil.copyfileobj(src, tmp)
    tmp.flush()
    os.fsync(tmp.fileno())
    os.link(tmp.name, dest)'
    sudo unlink "$STAGE/bridge.sqlite3"
    sudo rmdir "$STAGE"
)
```

この例は rootful Docker でユーザー名前空間の変換がない場合の手順です。エラーで中断した場合は
一時コピーが残るため、専用の作業ディレクトリを確認してください。成功後に対象の Bot を起動し、
ログと以前のスレッドとの対応を確認します。
復元した世代より新しい投稿記録は戻りません。DB 版と合わせて Bot の版も選びます。

## 毎日の実行例

手動での作成と復元の確認が済んでから、同じ `BOT` を指定します。配布例では上の鍵を使います。
systemd はホストの現地時刻で毎日 03:00 から 15 分以内に起動します。ホストの停止で逃した分は
次の起動時に 1 回実行します。Bot が停止中などで失敗した場合は、復旧後に手動で再実行します。

```sh
sudo install -m 0644 muse-bridge-backup@.service muse-bridge-backup@.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start "muse-bridge-backup@${BOT:?}.service" &&
    sudo systemctl enable --now "muse-bridge-backup@$BOT.timer"
sudo systemctl list-timers "muse-bridge-backup@$BOT.timer"
sudo journalctl -u "muse-bridge-backup@$BOT.service" -n 20
```

止めるときは `sudo systemctl disable --now "muse-bridge-backup@$BOT.timer"` を実行します。
このタイマーは Bot の停止・起動や本体の DB への復元を行いません。
