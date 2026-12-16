# 調査: 複数の Muse を同じ Discord サーバにつなぐ

- 日付: 2026-12-16
- 対象 Issue: #54
- 前提: 設計書 `docs/superpowers/specs/2026-12-15-muse-discord-bridge-design.md` の 3・6・10・11 章
- 表記: **[確認]** はコード・設定を読んで、または手元で動かして確かめたこと。**[推測]** はそこからの推論。
  **[未確認]** は 2 つ目のペアリング済みの Muse が無いと確かめられないこと

## 結論

1. **最初の段階は「Muse ごとにブリッジのプロセスを 1 つ置き、フォーラムも Muse ごとに分ける」にする。**
   プロセスごとに、musegadget のソケット、Discord Bot のトークン、フォーラム、データベースを
   1 組ずつ持たせる。偽の Discord と musegadget でブリッジを 2 プロセス動かし、
   双方向の転送先が分かれることを確かめた [確認]。2 アカウントでの実機確認は残っている
2. **同じフォーラムを 2 つのブリッジに見せてはいけない。** 人の投稿は両方のブリッジに届き、
   両方の Muse に送られる。Bot と Webhook の投稿は互いに無視するので Muse どうしの往復は起きないが、
   1 つのスレッドに 2 つの Muse の返答が並ぶ [確認]。今のコードはこれを検出しない
3. **今のコードで足りなかったのは、並べたときの「名前」だけだった。** ログに個体を見分ける項目が無い、
   Docker のコンテナ名と設定ファイルとソケットのディレクトリが固定、systemd のユニットが 1 つ分、の 3 点。
   この PR で、ログの `instance` 項目 (`BRIDGE_INSTANCE_NAME`)、compose の引数化、systemd の
   テンプレートユニット (`muse-discord-bridge@.service`) を足した。1 つだけ動かすときの既定値は変えていない
4. **musegadget を同じホストで 2 つ動かすことは、SDK のコードを読む限りできそうだが、確かめていない。**
   状態ディレクトリ、ソケット、コマンドを実行するアカウントは環境変数で分けられる。ただし、
   配布されているユニットとインストーラは 1 つ分しか想定していない。2 つ目を動かすかどうかは利用者が決める
   (「未確認のこと」の節)

## 調べたこと

- ブリッジ: `src/muse_discord_bridge/` (`config.py`、`app.py`、`logging_setup.py`、`store.py`、
  `discord_io/filters.py`、`discord_io/bot.py`、`discord_io/webhook_poster.py`)、`deploy/`、README、設計書
- musegadget: ホストに入っている Linux 版 SDK (版 0.1.0) の `config.py`、`cli.py`、`service.py`、
  `identity.py`、`ble_server.py`、`doctor.py`、`data/musegadget.service`。読んだだけで、動かしても変えてもいない
- 2026-12-16 の実機での確認 (1 つの Muse を musegadget でペアリングし、ブリッジを
  `deploy/docker/compose.yaml` で動かした):
  - musegadget のサービス 1 つが、ペアリングした Muse 1 つと、ソケット 1 つに当たる
  - `session_id` を付けずに購読すると、メインチャットしか届かない
  - 購読し直しても、過去のメッセージは送り直されない (#64)
- `docker compose config` で、compose の変更の前と後の出力を比べた (既定値では同じになる)

## 2 プロセスでの転送テスト [確認]

リポジトリのルートで次を実行する。ペアリングや Discord のトークンは不要。

```sh
uv run pytest -q tests/test_multi_muse.py
```

2026-12-16 に Bot 投稿と Webhook 投稿の 2 ケースが通った。
`tests/fakes/multi_muse_bridge.py` で `app.run` を 2 プロセス起動し、各プロセスの
`MuseClient` を別々の Unix ソケットで `FakeMusegadget` に接続した。SQLite ファイルも別々にした。
Discord への接続と投稿先にはテスト用の実装を使い、同じサーバの 2 フォーラムで発生した投稿を
両方の `BridgeBot.on_message` に渡した。起動時の履歴の読み直しは無効にした。

- 両方で許可した人はフォーラムで送信先を選べた。片方だけで許可した人の投稿は、許可した側の
  フォーラムからだけ転送された。Bot と Webhook は許可リストに含めても転送されなかった。
- 返答はそれぞれの元のスレッドに 1 回だけ届いた。両方の Muse で同じ返答 ID を使っても、
  片方の重複判定が他方に影響しなかった。Webhook の表示名は各ソケットから取得した名前と一致した。
- 一方のプロセスを停止し、同じ DB で起動し直すと、元のサイドチャットを再購読した。
  同じ投稿と返答をもう一度与えても転送せず、次の返答を転送した。もう一方は元の購読で返答を受け取った。
- 各 DB のフォーラム ID、インスタンス名、スレッドとサイドチャットの対応を照合した。
  各プロセスの JSON ログは全行にそれぞれの `instance` が付いた。

Discord Gateway の実際のイベント配信、別アカウントでのペアリングと接続、コンテナや systemd の
権限・設定はこのテストの範囲外。

## ブリッジを 2 つ並べたときに崩れる前提

| 項目 | 今 | 2 つ並べると | 対応 |
|---|---|---|---|
| フォーラム (`DISCORD_FORUM_CHANNEL_ID`) | ブリッジは親がこのフォーラムのスレッドの投稿だけを扱う (`filters.skip_reason` の `other_channel`) | 同じフォーラムなら、人の投稿が両方の Muse に送られる | **フォーラムを Muse ごとに分ける (必須)**。検出は後述の「直す必要があること」 |
| Bot のトークン | 1 つ | 同じトークンを 2 つのプロセスで使うと、Gateway のセッションが 2 つになり、両方に全イベントが届く [推測]。フォーラムで振り分けるので動く見込みだが、レート制限を分け合う | **Muse ごとに Bot を分ける**。Discord 上で見分けられ、権限とトークンが漏れたときの範囲も分かれる |
| Webhook の名前 (`muse-bridge`) | `_is_ours` は名前・作った Bot の ID・トークンの有無で自分の Webhook を探す。Webhook はチャンネルごとにある | 別の Bot なら作った Bot の ID で、同じ Bot でもフォーラムが違えば別のチャンネルの Webhook なので、取り違えない [確認] | **変えない**。名前を変えると既存の Webhook が見つからずに新しく作り、それより前の返答の編集が Bot 経由になって失敗する |
| Webhook で名乗る名前 | ソケットから Muse の名前を聞く | ブリッジごとに自分の Muse の名前になる | 変更なし |
| ソケット (`MUSEGADGET_SOCKET`) | 既定 `/run/musegadget/musegadget.sock` | 2 つ目の musegadget は別のパスになる | ブリッジごとに指定する。テンプレートユニットは `/run/musegadget-<名前>/musegadget.sock` を既定にした |
| データベース (`BRIDGE_DB_PATH`) | 既定は作業ディレクトリからの `data/bridge.sqlite3`。systemd と Docker は別のパスを指定する | 同じディレクトリから手で 2 つ起動すると、1 つのファイルを共有する。もう一方のフォーラムのスレッドを購読し直し、自分の Muse に送る | systemd のテンプレートと compose はブリッジごとに分ける。手で動かすときは必ず指定する。検出は後述 |
| ログ | JSON 行に個体を表す項目が無い | 1 か所に集めると、どちらの行か分からない (systemd ならユニット名、Docker ならコンテナ名では分かる) | **`BRIDGE_INSTANCE_NAME` を足した**。設定すると全行に `instance` が付く |
| Docker のコンテナ名 | `container_name: muse-discord-bridge` で固定 | 2 つ目のプロジェクトを起動すると名前がぶつかる | **compose のプロジェクト名にした** (既定は今と同じ `muse-discord-bridge`) |
| Docker のボリューム | `bridge-data` | compose がプロジェクト名を前に付ける (`<プロジェクト>_bridge-data`) ので、もともと分かれる [確認] | 変更なし |
| Docker の設定ファイル | `env_file` が `/etc/muse-discord-bridge/env` で固定 | 2 つ目も同じファイル (同じトークンとフォーラム) を読む | **`BRIDGE_ENV_FILE` で変えられるようにした** |
| Docker のソケットのディレクトリ | `/run/musegadget` を渡す | 2 つ目の musegadget のディレクトリを渡せない | **`MUSEGADGET_SOCKET_DIR` で変えられるようにした** (コンテナの中のパスは同じ) |
| Docker のソケットの GID | `compose.yaml` の隣の `.env` に 1 つ | ブリッジごとに違う | ブリッジごとの `--env-file` に書く (後述の手順) |
| Docker のイメージ (`muse-discord-bridge:local`) | 1 つ | 共有してよい | 変更なし |
| systemd のユニット名・`StateDirectory=`・`EnvironmentFile=` | 1 つ分で固定 | 2 つ目を置けない | **テンプレートユニット `muse-discord-bridge@.service` を足した** |
| systemd の `User=muse-bridge` | 1 つ | テンプレートの全インスタンスが同じアカウントで動き、互いのデータベースを読める | 気になるなら、インスタンスのドロップインで `User=` を分ける |
| 許可リスト (#29) | プロセスごとの設定 | Muse ごとに自然に分かれる | 変更なし。共通にしたいときは同じ値を書く |
| ループの防止 (設計書 10 章) | Bot・Webhook の投稿は転送しない。Muse 側は `role = assistant` だけ | ある Muse の返答がもう一方へ流れることは無い。フォーラムも別 | 変更なし。Muse どうしの会話は別の Issue |

## 直す必要があること (この PR では入れていない)

- **フォーラムやデータベースの取り違えを検出する。** #68 で入れた。データベースは最初に開いたときの
  フォーラム ID と `BRIDGE_INSTANCE_NAME` を `bridge_state` に記録し、違う設定で開くと終了コード 2 で止まる。
  意図した変更は `BRIDGE_REBIND_FORUM=true` で 1 回起動して記録を書き換える (設計書 10 章の「DB の取り違え」)
- **同じフォーラムを 2 つのブリッジが見ていることの検出。** ブリッジどうしは互いを知らないので、
  コードでは難しい。手順書に「フォーラムを分ける」と書くことで済ませる
- **設定の誤りで止まったときのログに `instance` が付かない。** `BRIDGE_INSTANCE_NAME` も設定の 1 つなので、
  設定を読めなかったときはまだ分からない。systemd ではユニット名、Docker ではコンテナ名で見分けられる

`BRIDGE_INSTANCE_NAME` からデータベースやソケットの既定のパスを作ることはしなかった。
1 つで動いている環境にあとから名前を付けると、新しい空のデータベースに切り替わり、
スレッドとサイドチャットの対応が失われる (既存のスレッドに新しいサイドチャットができる) ため。

## musegadget を同じホストで 2 つ動かせるか

### SDK のコードから分かること [確認]

- 状態ディレクトリ (ペアリング、デバイスの識別子、SDK トークン) は `MUSEGADGET_STATE_DIR`、
  既定は `/var/lib/musegadget`
- ソケットは `MUSEGADGET_SOCKET`、既定は `/run/musegadget/musegadget.sock`。サービスは起動するたびに
  ソケットを作り直し、root で動いていれば所有者を `root:<--run-as のアカウントの主グループ>`、
  モードを `0660` にする
- コマンドを実行するアカウントは `musegadget run --run-as`、既定は `MUSEGADGET_RUN_AS`
- 追加のコマンド (drop-in) は `MUSEGADGET_COMMANDS_DIR`、既定は `/etc/musegadget/commands.d`。
  分けなければ 2 つの Muse が同じコマンドを持つ
- デバイスの識別子 (`identity.json` の MAC) は状態ディレクトリごとに乱数で作られるので、
  状態ディレクトリを分ければ別のデバイスになる
- 配布されているユニット (`musegadget.service`) は `RuntimeDirectory=musegadget` と
  `StateDirectory=musegadget` を持ち、名前もパスも 1 つ分で固定
- `musegadget doctor` は `musegadget.service` しか見ない
- ペアリング (`musegadget pair`) は Bluetooth LE で、アダプタの名前を書き換えて受付を開く。
  受付は同時に 1 つしか開けない [推測]。2 つ目は `MUSEGADGET_STATE_DIR` を 2 つ目のディレクトリにして実行する
- **状態ディレクトリを musegadget より先に作ると、ペアリングの解除が一部しか片付けない。**
  musegadget は自分で作ったディレクトリにだけ目印 (`.musegadget-state`) を置き、解除のときに
  目印の無い (既定以外の) ディレクトリからはペアリングしか消さない。systemd の `StateDirectory=` は
  musegadget より先にディレクトリを作るので、2 つ目のユニットに `StateDirectory=` を書くなら、
  目印も置く必要がある
- サービスが Muse に名乗る名前 (`display_name`) の既定はホスト名なので、同じホストの 2 つは
  同じ名前で出る [推測]

### 2 つ目のサービスの形 (案、未検証)

1 つ目はそのまま (`musegadget.service`、`/run/musegadget/`) にし、2 つ目に名前を付けて分ける。
テンプレートユニット `muse-discord-bridge@.service` は、この命名を既定にしている。

| 項目 | 1 つ目 | 2 つ目 (名前 `<name>`) |
|---|---|---|
| musegadget のユニット | `musegadget.service` | `musegadget-<name>.service` (配布のユニットを写して直す) |
| 状態ディレクトリ | `/var/lib/musegadget` | `/var/lib/musegadget-<name>` (`MUSEGADGET_STATE_DIR`) |
| ソケット | `/run/musegadget/musegadget.sock` | `/run/musegadget-<name>/musegadget.sock` (`MUSEGADGET_SOCKET`、`RuntimeDirectory=musegadget-<name>`) |
| コマンドを実行するアカウント | `muse` | `muse-<name>` (`MUSEGADGET_RUN_AS`)。ソケットのグループもこれになる |
| ブリッジ | `muse-discord-bridge.service` | `muse-discord-bridge@<name>.service` |

Muse ごとにアカウントを分けるのは、Muse がそのアカウントでシェルを持つため (設計書 3.4)。
分けておけば、ある Muse が別の Muse のソケットにつなぐこともできない (ソケットはグループの外に閉じている)。
ホームディレクトリなど、それ以外の分離はふつうの Unix の権限に頼る。

### 別のホストに置く場合

ソケットはローカル専用なので、ブリッジは musegadget と同じホストに置く。ホストごとに
「musegadget 1 つ + ブリッジ 1 つ」を置けば、同じホストに 2 つ置くときの問題は起きない。
Discord 側の注意 (フォーラムと Bot を分ける) は同じ。

## 並べる手順 (案、未検証)

2 つ目の Muse を `<name>` とする。コマンドでは `NAME` に入れておく (例の `b` は置き換える)。
1 つ目は今の手順 (README) のまま動かしておく。2 つ目の musegadget は、上の表の形で別に用意してある前提。

```sh
NAME=b
```

### systemd

1. 2 つ目の Bot を Developer Portal で作り、2 つ目のフォーラムに招く (README の「Discord Bot の作成」)
2. 設定ファイルを作る。`DISCORD_BOT_TOKEN` と `DISCORD_FORUM_CHANNEL_ID` は 2 つ目のもの。
   `MUSEGADGET_SOCKET`・`BRIDGE_DB_PATH`・`BRIDGE_INSTANCE_NAME` はユニットが決めるので書かない

   ```sh
   sudo install -m 0600 /opt/muse-discord-bridge/.env.example "/etc/muse-discord-bridge/$NAME.env"
   sudoedit "/etc/muse-discord-bridge/$NAME.env"
   ```

3. テンプレートユニットを入れて起動する。ソケットのグループが `muse-<name>` でないときは、
   起動の前に `sudo systemctl edit muse-discord-bridge@<name>` で `SupplementaryGroups=` を直す
   (グループが無いと、ユニットは起動に失敗する)

   ```sh
   sudo install -m 0644 /opt/muse-discord-bridge/deploy/systemd/muse-discord-bridge@.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now "muse-discord-bridge@$NAME"
   sudo journalctl -u "muse-discord-bridge@$NAME" -f
   ```

### Docker (musegadget をホストで動かす場合)

1. Bot と設定ファイル (`/etc/muse-discord-bridge/<name>.env`) は systemd と同じ。
   `BRIDGE_INSTANCE_NAME=<name>` はこの設定ファイルに書く
2. 2 つ目の musegadget のユニットにも `RuntimeDirectoryPreserve=yes` のドロップインを入れる
   (README の「Docker で動かす」の 2)
3. compose に渡す値を、`compose.yaml` の隣にブリッジごとのファイルで書く。`.env` (1 つ目) には触らない

   ```sh
   cd /opt/muse-discord-bridge/deploy/docker
   sudo tee "$NAME.env" <<EOF
   COMPOSE_PROJECT_NAME=muse-discord-bridge-$NAME
   MUSEGADGET_SOCKET_DIR=/run/musegadget-$NAME
   MUSEGADGET_SOCKET_GID=$(stat -c %g "/run/musegadget-$NAME/musegadget.sock")
   BRIDGE_ENV_FILE=/etc/muse-discord-bridge/$NAME.env
   EOF
   sudo docker compose --env-file "$NAME.env" up -d --build
   sudo docker compose --env-file "$NAME.env" logs -f --no-log-prefix bridge
   ```

   以後の `docker compose` (`restart`・`stop`・`logs`) にも同じ `--env-file` を付ける。
   付け忘れると 1 つ目のプロジェクトを操作する。シェルで同じ名前の変数を `export` していると、
   そちらが `--env-file` より優先される [確認]

コンテナ名は `muse-discord-bridge-<name>`、ボリュームは `muse-discord-bridge-<name>_bridge-data` になる。
バックアップ (README) はボリュームごとに行う。

### Docker (musegadget もコンテナで動かす場合)

単体用の設定では、プロジェクト名を変えてもボット名、設定ファイル、外部 DB が共通になる (#86)。
[複数台の手順](../../deploy/docker/musegadget/README.md#複数の-muse-を動かす) の
`compose.multi.yaml` を重ね、同じ名前からプロジェクト、ボット名、設定パス、DB 名を決める。
`test-containers.sh` で 2 組の構成を照合し、外部通信を止めて偽の musegadget を各組に置いた。
各ボットから対応するソケットに接続でき、片方の musegadget 再起動後も接続し直せた [確認]。

## 未確認のこと (2 つ目のペアリング済みの Muse が要る)

2 つ目の musegadget を動かすかどうかは利用者が決める。動かすなら、次を確かめる。

1. 同じホストで 2 つの musegadget が、同時に Muse につながったままでいられるか
   (サーバ側が同じホスト名・同じ IP の 2 つのデバイスをどう扱うか)
2. 別々のアカウントの Muse に、同じホストから順にペアリングできるか。2 つ目のペアリングで
   1 つ目のペアリングやアダプタの設定 (名前) が崩れないか
3. `MUSEGADGET_STATE_DIR` を変えた `musegadget pair`・`unpair`・`doctor` が 2 つ目のディレクトリだけを
   扱うか。インストーラ (`install.sh`) が 2 つ目の導入に使えるか (ユニット名が固定なので、使えない見込み)
4. Muse アプリで 2 つのデバイスを見分けられるか (`display_name` がホスト名で同じになる)
5. 実際の Discord と 2 アカウントの Muse で、各フォーラムの投稿がそれぞれの Muse だけに届き、
   返答がそれぞれのフォーラムだけに戻るか。ログの `instance` で 2 つを見分けられるか
6. (Bot を共有する場合だけ) 1 つのトークンで 2 つのプロセスが Gateway につないだときの振る舞い

## 次の段階: 1 つのフォーラムで複数の Muse を選ぶ

Issue の 2 (振り分け) と 3 (見分け方) のうち、フォーラムを分けない案 (タグ・名指し) は、
1 つのプロセスが複数のソケットを持ち、スレッドとサイドチャットの対応表に Muse を持たせる
(スキーマの変更) ことになる。最初の段階で足りるかを実機で確かめてから、設計書に節を足して決める。
