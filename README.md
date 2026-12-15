# muse-discord-bridge

Discord のフォーラムチャンネルのスレッドと、Meta のパーソナル AI エージェント「Muse」の
サイドチャットを、1 スレッド対 1 サイドチャットで結び、イベント駆動で双方向に転送する常駐 Bot です。

- フォーラムにスレッドが立つ・投稿が来ると、対応するサイドチャットへ送ります
- サイドチャットで Muse が返答すると、元のスレッドへ投稿します
- Muse とは、同じマシンで動く [Muse Gadget SDK](https://github.com/facebookincubator/muse-gadget-sdk)
  の `musegadget` サービスのローカルソケットでやりとりします。中継サーバは挟みません

設計は [`docs/superpowers/specs/2026-12-15-muse-discord-bridge-design.md`](docs/superpowers/specs/2026-12-15-muse-discord-bridge-design.md) にあります。

## 必要なもの

- systemd で動く Linux マシン。musegadget のペアリングに Bluetooth LE を使います。
  対応する OS は [musegadget の README](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/linux/README.md) にあります
- sudo を使える管理用のアカウント
- git、[uv](https://docs.astral.sh/uv/)、sqlite3 (バックアップに使います)、jq (ログを読むのに使います)。
  uv は root からも使うので、`/usr/local/bin` のように root の `PATH` が通る場所に入れます。
  OS に Python 3.13 が無ければ、uv が取ってきます
- スマートフォンの Muse アプリと、[gadgets.muse.ai](https://gadgets.muse.ai/settings/sdk-tokens) で発行する
  SDK トークン (`mgst_…`)
- Bot を追加できる Discord サーバと、そこのフォーラムチャンネル

### アカウントを 2 つ使う理由

このマシンでは、役割の違うアカウントを 2 つ使います。名前は例なので、変えてもかまいません。

| アカウント | 役割 |
|---|---|
| `muse` | musegadget が Muse のコマンドを実行するアカウント (`install.sh --run-as`)。主グループの `muse` がソケットのグループになる |
| `muse-bridge` | この Bot を動かすアカウント。ソケットにつなぐため、`muse` グループを補助グループに持つ |

musegadget を入れると、Muse はこのマシンで `muse` としてシェルのコマンドを実行し、
ファイルを読み書きできます (`system.run`・`file.read`・`file.write`)。
`muse` が sudo を使えると Muse も sudo を使えるので、sudo を持たない専用のアカウントにします。

Bot を `muse` とは別のアカウントで動かすのは、Muse から Bot の Discord トークンとデータベースを
読めないようにするためです。トークンは root だけが読める設定ファイルに、データベースは
`muse-bridge` だけが読めるディレクトリに置きます。

## musegadget の導入

1. Muse 用のアカウントを作ります。sudo を持たせず、`sudo`・`docker`・`adm` のような権限の強いグループにも入れません。
   Muse のコマンドはこのアカウントのホームディレクトリで動くので、ホームは作ります。

   ```sh
   sudo useradd --create-home --user-group muse
   ```

2. [gadgets.muse.ai](https://gadgets.muse.ai/settings/sdk-tokens) の **Account > SDK tokens** で
   SDK トークンを発行します。使う前に [Gadget SDK Terms](https://gadgets.muse.ai/sdk-terms) を読んでください。

3. 管理用のアカウントでインストーラを取ってきて、中身を読んでから、`--run-as muse` を付けて実行します。
   `--sdk-token` を付けなければトークンを画面に出さずに尋ねてくるので、シェルの履歴に残りません。

   ```sh
   curl -fsSL https://raw.githubusercontent.com/facebookincubator/muse-gadget-sdk/main/linux/install.sh -o install.sh
   less install.sh
   bash install.sh --run-as muse
   ```

   インストーラは、Muse に渡すアカウントが sudo を使えるかどうかを示して確認を求めます。
   管理者権限 (administrator rights) があると出たら、中止してアカウントを見直します。

4. インストーラがペアリングの受付を始めたら、Muse アプリで次の操作をします。受付は 10 分間です。

   - **Settings > Devices > Developer mode** で **Allow community devices** を有効にする
   - **Settings > Devices > Add Device** (右上の **+**) で、インストーラが表示した名前
     (`MuseGadgetXXXXXX`) のデバイスを追加する
   - コミュニティデバイスだという警告が出るので、自分のマシンであることを確かめて続ける
   - Wi-Fi を聞かれたら、表示されたネットワークを選ぶ (パスワードは要らない)

   ペアリングは信頼できるネットワークで行ってください。後からペアリングし直すときは
   `sudo musegadget pair` を使います。

5. 動いているか確かめます。

   ```sh
   sudo musegadget doctor                               # 設定と接続の点検 (何も変えない)
   stat -c '%U %G %a' /run/musegadget/musegadget.sock   # root muse 660 と出る
   sudo -u muse musegadget send-user-msg --wait 60 "テストです。短く返事をください"
   ```

   最後のコマンドは Muse のメインチャットに投稿し、返答を表示します。
   `doctor` は Muse とつながっているかまでは確かめないので、それはこのコマンドで見ます。

## Discord Bot の作成

1. [Discord Developer Portal](https://discord.com/developers/applications) の **New Application** で
   アプリケーションを作ります
2. **Bot** の画面で次の 2 つを行います
   - **Reset Token** でトークンを発行して控えます (`DISCORD_BOT_TOKEN`)。トークンは一度しか表示されません
   - **Privileged Gateway Intents** の **Message Content Intent** を有効にします。
     これが無いと、Bot は投稿の本文を読めません
3. **OAuth2 > URL Generator** で、Scopes に `bot` を、Bot Permissions に次の 4 つを選びます。
   できた URL をブラウザで開き、サーバに Bot を追加します
   - View Channels (チャンネルを見る)
   - Send Messages in Threads (スレッドでメッセージを送信)
   - Read Message History (メッセージ履歴を読む)
   - Add Reactions (リアクションの追加)

   同じ URL は次の形でも作れます。`<APPLICATION_ID>` は **General Information** の Application ID です。

   ```text
   https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=274877973568
   ```

4. フォーラムチャンネルの ID を控えます (`DISCORD_FORUM_CHANNEL_ID`)。Discord の
   **ユーザー設定 > 詳細設定** で **開発者モード** を有効にし、フォーラムチャンネルを右クリックして、
   メニューの一番下の ID のコピー (Copy Channel ID) を選びます

フォーラムにチャンネル単位の権限を付けている場合は、Bot (または Bot のロール) に
上の 4 つが許可されているかも確かめます。

## 設定

設定は環境変数で渡します。常駐させるときは `/etc/muse-discord-bridge/env` に書き、systemd が
`EnvironmentFile=` で読みます。ひな形はリポジトリの `.env.example` です。

| 変数 | 必須 | 既定値 | 内容 |
|---|---|---|---|
| `DISCORD_BOT_TOKEN` | ○ | | Discord Bot のトークン |
| `DISCORD_FORUM_CHANNEL_ID` | ○ | | 対象のフォーラムチャンネルの ID |
| `BRIDGE_ALLOWED_USER_IDS` | △ | (空) | Muse へ転送してよい投稿者のユーザー ID。カンマ区切り |
| `BRIDGE_ALLOWED_ROLE_IDS` | △ | (空) | Muse へ転送してよい投稿者のロール ID。カンマ区切り。どれか 1 つを持っていれば転送する |
| `BRIDGE_ALLOW_EVERYONE` | △ | `false` | `true` にすると、フォーラムに投稿できる人なら誰の投稿でも転送する |
| `MUSEGADGET_SOCKET` | | `/run/musegadget/musegadget.sock` | `musegadget` サービスのソケット |
| `BRIDGE_DB_PATH` | | `./data/bridge.sqlite3` (ユニットでは `/var/lib/muse-discord-bridge/bridge.sqlite3`) | SQLite のファイル |
| `BRIDGE_SEND_MAX_ATTEMPTS` | | `5` | Muse への送信の再試行の上限 |
| `MUSE_ACK_TIMEOUT_S` | | `65` | 送信してから受理の確認を待つ秒数 |
| `LOG_LEVEL` | | `INFO` | ログの水準 (`DEBUG`・`INFO`・`WARNING`・`ERROR`・`CRITICAL`) |
| `BRIDGE_RECORD_EVENTS_PATH` | | (無し) | 調査用。受けた生のイベントを、このファイルに JSONL で追記する |
| `BRIDGE_SUBSCRIPTION_IDLE_HOURS` | | `168` (7 日) | 投稿も返答もこの時間ないスレッドの、Muse の購読を閉じる。次の投稿で購読し直すが、閉じている間に Muse が自分から送った返答はそれまで届かない。`0` なら閉じない |

- △ の 3 つは、少なくとも 1 つを設定します。Muse はこのホストでシェルを実行できるので、
  フォーラムに書ける人をそのまま通すと、その人がホストを操作できます。2 つのリストがどちらも空で
  `BRIDGE_ALLOW_EVERYONE` も `true` でなければ、起動せずに終了コード 2 で止まります。
  ID は、開発者モードでユーザーやロールを右クリックしてコピーします
- 許可されていない投稿は転送しません。ログには投稿者の ID と理由 (`author_not_allowed`) だけを出し、
  本文は出しません
- `BRIDGE_ALLOW_EVERYONE` に書けるのは `true`・`false`・`1`・`0`・`yes`・`no` (大文字小文字は問いません)
- Muse の資格情報は要りません。ペアリングと SDK トークンは musegadget が持っています
- `BRIDGE_DB_PATH` はユニットが設定するので、env ファイルには書きません
- サービスが書き込めるのは `/var/lib/muse-discord-bridge/` の下だけです。
  `BRIDGE_RECORD_EVENTS_PATH` を使うときはその下を指定します。会話の中身が入るので、調べ終えたら消します
- `.env` は、起動したときの作業ディレクトリとその上のディレクトリにあるものだけを読みます
  (同じ変数が環境にもあれば、環境の値が勝ちます)。ユニットは `/var/lib/muse-discord-bridge` で
  起動するので、clone の直下 (`/opt/muse-discord-bridge/.env`) にあっても読みません

## インストールと起動

ユニット (`deploy/systemd/muse-discord-bridge.service`) は、次の配置を前提にしています。

| パス | 中身 |
|---|---|
| `/opt/muse-discord-bridge/` | このリポジトリの clone。root が持ち、Bot は読むだけ |
| `/opt/muse-discord-bridge/.venv/` | `uv sync` が作る仮想環境。ユニットはここの `bin/muse-discord-bridge` を起動する |
| `/opt/uv/python/` | uv が取ってきた Python (OS に Python 3.13 が無いときだけ) |
| `/etc/muse-discord-bridge/env` | 設定とトークン。root だけが読める (`0600`) |
| `/var/lib/muse-discord-bridge/` | データベース。`muse-bridge` だけが読める (`0700`) |

1. Bot 用のアカウントを作ります。ログインしないシステムアカウントです。
   ソケットのグループには、ユニットの `SupplementaryGroups=` で入れます。

   ```sh
   sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin muse-bridge
   ```

2. コードを置いて、依存を入れます。`<REPO_URL>` はこのリポジトリの URL です。

   ```sh
   sudo git clone <REPO_URL> /opt/muse-discord-bridge
   sudo env UV_PYTHON_INSTALL_DIR=/opt/uv/python \
       uv sync --locked --no-dev --directory /opt/muse-discord-bridge
   ```

   `UV_PYTHON_INSTALL_DIR` は、uv が取ってきた Python の置き場所です。指定しないとホームディレクトリ
   (`/root` など) の下に入り、`ProtectHome=` でホームが見えないサービスからは起動できません。
   更新のときも同じ指定で実行します。

3. 設定ファイルを作り、値を入れます (中身は「設定」の節)。systemd が root として読むので、
   `muse-bridge` に読む権限は要りません。

   ```sh
   sudo install -d -m 0700 /etc/muse-discord-bridge
   sudo install -m 0600 /opt/muse-discord-bridge/.env.example /etc/muse-discord-bridge/env
   sudoedit /etc/muse-discord-bridge/env
   ```

4. ユニットを入れます。

   ```sh
   sudo install -m 0644 /opt/muse-discord-bridge/deploy/systemd/muse-discord-bridge.service /etc/systemd/system/
   sudo systemctl daemon-reload
   ```

   ソケットのグループが `muse` でないとき (`--run-as` に別のアカウントを渡したとき) は、
   ここで下の「ソケットのグループを変える」を行います。

5. 起動し、ログを見ます。

   ```sh
   sudo systemctl enable --now muse-discord-bridge
   sudo journalctl -u muse-discord-bridge -f
   ```

   フォーラムに投稿を立てると、Muse アプリに新しいサイドチャットができ、Muse の返答がスレッドに戻ります。

### ソケットのグループを変える

ユニットは、ソケットのグループを `muse` としています。違う場合は、
`stat -c %G /run/musegadget/musegadget.sock` で確かめたグループをドロップインで指定します。
ドロップインに書いておけば、更新でユニットを入れ直しても消えません。

```sh
sudo systemctl edit muse-discord-bridge
```

```ini
[Service]
SupplementaryGroups=
SupplementaryGroups=<ソケットのグループ>
```

1 行目の空の指定で、ユニットにある `muse` を取り消します。Bot のアカウント名を変えたときは、
同じドロップインに `User=<アカウント>` を足します。

## ログの見方

Bot はログを JSON で 1 行ずつ標準出力に書き、journald がそれを受け取ります。
メッセージの本文は INFO 以上の水準には出ず、トークンはどの水準でも出ません。

```sh
# 流れてくるログを追う
sudo journalctl -u muse-discord-bridge -f
# 整形して読む
sudo journalctl -u muse-discord-bridge -o cat | jq -R 'fromjson? // .'
# 今日の警告とエラーだけ
sudo journalctl -u muse-discord-bridge -o cat --since today \
    | jq -R 'fromjson? | select(.level == "WARNING" or .level == "ERROR")'
```

- `-o cat` は journald の見出しを省き、Bot が書いた行だけを出します
- Python の例外は JSON にならずに出ることがあるので、`fromjson? // .` で JSON でない行もそのまま出します
- 1 行の項目は `ts`・`level`・`logger`・`msg` と、場面に応じた `thread_id`・`message_id`・
  `session_id`・`muse_message_id`・`attempt`・`state` です
- jq 1.6 は、19 桁ある Discord の ID の下の桁を丸めて表示します。ID を突き合わせるときは
  jq 1.7 以降を使うか、`-o cat` の生の行を見ます

## バックアップ

スレッドとサイドチャットの対応は、データベース (`/var/lib/muse-discord-bridge/bridge.sqlite3`) にしか
ありません。Muse からはサイドチャットの一覧を取れないので、失うと既存のスレッドを元のサイドチャットに
結び直せません。定期的にバックアップを取ってください。

データベースは WAL モードで、直近の書き込みが `bridge.sqlite3-wal` に残っていることがあります。
ファイルを `cp` するのではなく、sqlite3 の `.backup` で取ります。Bot を止めずに取れます。

```sh
sudo install -d -m 0700 -o muse-bridge -g muse-bridge /var/backups/muse-discord-bridge
sudo -u muse-bridge sqlite3 /var/lib/muse-discord-bridge/bridge.sqlite3 \
    ".backup '/var/backups/muse-discord-bridge/bridge-$(date +%Y%m%d).sqlite3'"
```

`muse-bridge` として実行するのは、root で開くと `-wal`・`-shm` のファイルが root のものとして作られ、
Bot が開けなくなることがあるからです。crontab に書くときは、`%` を `\%` にします。

戻すときは、Bot を止めてから、残っている `-wal`・`-shm` を消して入れ替えます。古い `-wal` が残ったままだと、
戻したファイルに別のデータベースの書き込みが重なって壊れます。

```sh
sudo systemctl stop muse-discord-bridge
sudo rm -f /var/lib/muse-discord-bridge/bridge.sqlite3-wal /var/lib/muse-discord-bridge/bridge.sqlite3-shm
sudo install -m 0600 -o muse-bridge -g muse-bridge \
    /var/backups/muse-discord-bridge/bridge-YYYYMMDD.sqlite3 /var/lib/muse-discord-bridge/bridge.sqlite3
sudo systemctl start muse-discord-bridge
```

バックアップより後に結んだスレッドとサイドチャットの対応は戻りません。

## 更新

先にデータベースのバックアップを取ります。

```sh
sudo git -C /opt/muse-discord-bridge pull --ff-only
# 設定のひな形とユニットの変更を確かめる
sudo git -C /opt/muse-discord-bridge diff ORIG_HEAD HEAD -- .env.example deploy/
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv/python \
    uv sync --locked --no-dev --directory /opt/muse-discord-bridge
sudo install -m 0644 /opt/muse-discord-bridge/deploy/systemd/muse-discord-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart muse-discord-bridge
```

設定の項目が増えていたら、`/etc/muse-discord-bridge/env` に足してから再起動します。

## トラブルシューティング

### ソケットにつながらない

- `No such file or directory`: musegadget が動いていません。`systemctl status musegadget` を見ます
- `Permission denied`: Bot のアカウントがソケットのグループに入っていません。次の 2 つを見比べます。
  musegadget を別の `--run-as` で入れ直すと、ソケットのグループも変わります

  ```sh
  stat -c '%U %G %a' /run/musegadget/musegadget.sock
  systemctl show -p User -p SupplementaryGroups muse-discord-bridge
  ```

ユニットと同じアカウントとグループでつながるかは、次で確かめられます (`muse` はソケットのグループに
読み替えます)。何も送らず、
`{"ok": true, "muse_name": ...}` が返れば成功です (名前がまだ分からなければ `null`)。

```sh
sudo systemd-run --wait --pipe --quiet -p User=muse-bridge -p SupplementaryGroups=muse \
    /opt/muse-discord-bridge/.venv/bin/python -c 'import socket; s = socket.socket(socket.AF_UNIX); s.connect("/run/musegadget/musegadget.sock"); s.sendall(b"{\"op\": \"muse_name\"}\n"); print(s.makefile().readline())'
```

### `not connected to the Muse`

musegadget は動いていますが、Muse につながっていません。ペアリングが外れた、SDK トークンを失効させた、
インターネットに出られない、などが原因です。

```sh
sudo musegadget doctor
sudo journalctl -u musegadget -f
```

ペアリングし直すときは `sudo musegadget pair`、SDK トークンを入れ替えたあとは
`sudo musegadget pair --force` を使います。つながらない間、Bot は時間をおいて送信を試し直し、
上限 (`BRIDGE_SEND_MAX_ATTEMPTS`) を超えたら元の Discord の投稿に ⚠️ を付けます。

### Message Content Intent を有効にしていない

Bot が起動してすぐ、ログに `discord refused the privileged intents` と出して終了コード 2 で止まります
(Gateway の close code 4014)。このときユニットは再起動しません。Developer Portal の
**Bot > Privileged Gateway Intents** で **Message Content Intent** を有効にし、
`sudo systemctl restart muse-discord-bridge` で起動し直します。

### フォーラムに投稿しても反応しない

- `DISCORD_FORUM_CHANNEL_ID` が、スレッドではなくフォーラムチャンネルの ID か
- Bot がサーバにいて、そのフォーラムで「Discord Bot の作成」の 4 つの権限を持っているか
- 試しの投稿を別の Bot や Webhook からしていないか。転送が往復しないよう、Bot と Webhook の投稿は転送しません
- 投稿者が許可リスト (`BRIDGE_ALLOWED_USER_IDS`・`BRIDGE_ALLOWED_ROLE_IDS`) に入っているか。
  入っていなければ、ログに `not relaying a post` と `author_not_allowed` が出ます

### 投稿に ⚠️ が付いた

その投稿は Muse へ届かなかったか、届いたかどうか分かりません。Bot は同じ投稿を自動では送り直さないので、
必要なら投稿し直します。ログで、その投稿の `message_id` の行を見ると理由が分かります。

- `state` が `failed`: 送れなかったことが確かです。再試行の上限を超えた (musegadget が Muse に
  つながっていない、など) か、Muse が受け付けませんでした
- `state` が `unknown`: 送った後に確認が返らず、届いたかどうか分かりません。二重に送らないよう、
  送り直しません。Bot が送信の途中で止まった投稿も、次の起動でこうなります

### サービスが起動しない

- 終了コード 2 で止まり、ログに `invalid configuration` と出る: 設定が足りないか、値がおかしいです。
  `problems` に項目が並びます。このときユニットは再起動しないので、env ファイルを直してから
  `sudo systemctl restart muse-discord-bridge` します
- 終了コード 2 で止まり、ログに `discord login failed` と出る: Discord がトークンを受け付けませんでした。
  Developer Portal でトークンを発行し直し、`DISCORD_BOT_TOKEN` を直してから起動し直します
- `203/EXEC`: `/opt/muse-discord-bridge/.venv` が無いか、その Python がサービスから見えない場所にあります。
  `readlink -f /opt/muse-discord-bridge/.venv/bin/python` が `/opt` か `/usr` の下を指しているか確かめます。
  違えば `.venv` を消してから (`sudo rm -r /opt/muse-discord-bridge/.venv`)、`UV_PYTHON_INSTALL_DIR` を付けて
  `uv sync` をやり直します
- `216/GROUP`: `SupplementaryGroups=` に書いたグループがありません (「ソケットのグループを変える」)

## 開発

[uv](https://docs.astral.sh/uv/) を使います。

```sh
uv sync                     # 依存を入れる
uv run pytest               # テスト
uv run ruff check           # lint
uv run ruff format          # 整形
```

設定は環境変数で渡します。開発時は `.env.example` を `.env` にコピーして値を入れます
(`.env` は git に入りません)。

```sh
cp .env.example .env
uv run muse-discord-bridge  # または uv run python -m muse_discord_bridge
```
