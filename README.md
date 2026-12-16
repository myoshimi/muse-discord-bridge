# muse-discord-bridge

Discord のフォーラムチャンネルのスレッドと、Meta のパーソナル AI エージェント「Muse」の
サイドチャットを、1 スレッド対 1 サイドチャットで結び、イベント駆動で双方向に転送する常駐 Bot です。

- フォーラムにスレッドが立つ・投稿が来ると、対応するサイドチャットへ送ります
- 投稿に画像が添付されていれば、1 枚 (JPEG / PNG / GIF / WebP、2 MiB まで。読めなければ次の画像を
  3 枚目まで試します) を画像として一緒に送ります。ほかの添付は、ファイル名・形式・大きさ・URL を本文に書いて送ります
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

### 返答を Muse の名前で投稿する (任意)

既定では、Muse の返答は Bot の名前で投稿します。`BRIDGE_POST_VIA_WEBHOOK=true` にすると、
フォーラムの Webhook から、Muse に付けた名前で投稿します (名前が分からないときは `Muse`)。

- Bot に **Manage Webhooks (ウェブフックの管理)** を、フォーラムチャンネルで許可します。
  上の 4 つに足した URL は次のとおりです

  ```text
  https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=275414844480
  ```

  既にサーバにいる Bot には、フォーラムチャンネルの **権限** で Bot (または Bot のロール) に足します
- 起動すると、Bot は自分が作った `muse-bridge` という Webhook をフォーラムで探し、無ければ作ります。
  消しても、次の返答のときに作り直します
- 権限が無いと、ログに `replies cannot go through a webhook` と `Manage Webhooks` のヒントを出し、
  終了コード 2 で止まります。フォーラムが見えないときは、同じログに `DISCORD_FORUM_CHANNEL_ID` を
  確かめるヒントが出ます
- Muse の名前は起動時に musegadget に聞き、その後は 1 時間ごとに聞き直します。
  Discord が使わせない名前 (`discord` や `clyde` を含むもの、`everyone`、`here`) のときも `Muse` になります
- Webhook の投稿には Discord の重複防止 (nonce) が効きません。同じ返答が 2 回並ぶことがあります。
  再試行の前にスレッドの直近の投稿を読み、届いていたら送り直さないようにしていますが、
  次の場合は防げません
  - 投稿の途中で Bot を再起動したとき
  - Discord が 5xx を返し、discord.py が内部で送り直したとき (投稿が実は作られていた場合)
- Bot が出した「入力中…」は、Webhook の返答では消えず、10 秒ほど残ることがあります
- `BRIDGE_EDIT_CORRECTIONS=true` のときの返答の編集も Webhook から行います。Webhook を使う前に Bot が
  投稿した返答は Bot から編集します。Webhook (`muse-bridge`) を消すと、それまでに Webhook から投稿した返答は
  編集できなくなります
- Webhook の投稿は Muse へ転送しません (Bot の投稿と同じく、往復を防ぐため)

### Bot のアイコンと名前を設定から反映する (任意)

Developer Portal で手で替える代わりに、設定から Bot のアイコンを反映できます。
musegadget は Muse の名前しか返さず、Muse のアイコンは取り寄せられないので、画像は自分で用意します。

- `BRIDGE_BOT_AVATAR` に画像のファイルのパスか `https://` の URL を書きます。PNG・JPEG・GIF・WebP で、
  10 MiB までです (形式は拡張子ではなく中身で見ます)
- 起動して Discord につながった後、裏で反映します。転送の開始は待たせません。Discord はアイコンの変更を
  厳しく制限するので、前回反映した画像と同じなら何もしません (画像のハッシュを DB に残します)
- `BRIDGE_POST_VIA_WEBHOOK=true` のときは、Webhook (`muse-bridge`) のアイコンにも同じ画像を使います
- `BRIDGE_BOT_NAME_FROM_MUSE=true` にすると、Bot のユーザー名を Muse の名前に合わせます。違うときだけ
  変えます。ユーザー名の変更は 1 時間に 2 回ほどまでです。Discord が使わせない文字 (`@`・`#`・`:` など) は除き、
  32 文字で切ります。使えない名前なら `Muse` にします
- レート制限・画像の不備・ダウンロードの失敗は、ログに WARNING を出して、その変更だけをあきらめます。
  転送は止めず、次の起動でやり直します。ログに URL のクエリ (`?` から後) は出しません。
  URL のパスはログに残るので、トークンや署名をパスに含む URL は使いません。
  リダイレクトはたどらないので、リダイレクトした先の URL を書きます
- systemd のユニットは `ProtectHome=yes` なので、ホームの下の画像は読めません。
  `/var/lib/muse-discord-bridge/` などの `muse-bridge` が読める場所に置きます
- 画像を Developer Portal で手で替えた後に、同じ画像のまま起動し直しても、元には戻しません。
  戻したいときは画像を替えます

### スレッドの名前を Muse のサイドチャットの名前に合わせる (任意)

サイドチャットの名前は Muse が付け、Bot からは付けられません。`BRIDGE_SYNC_THREAD_TITLE=true` にすると、
逆に Discord のスレッドの名前を、Muse が付けたサイドチャットの名前に合わせます。人が付けたスレッドの
名前を上書きするので、既定は `false` です。

- Bot に **Manage Threads (スレッドの管理)** を、フォーラムチャンネルで許可します。フォーラムのスレッドは
  人が立てたものなので、この権限が無いと名前を変えられません。「Discord Bot の作成」の 4 つに足した URL は
  次のとおりです (`BRIDGE_POST_VIA_WEBHOOK=true` も使うなら `permissions=292594713664`)

  ```text
  https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=292057842752
  ```

- 名前の先頭の絵文字 (Muse の今の状態を示すもの) は外し、残りの名前を 100 文字で切ります。
  絵文字も含め、Unicode コードポイントで数えます
- 名前は Muse の購読に届く更新 (`sessions.updated`) から読み、前回付けた名前と違うときだけ変えます。
  前回の名前は DB にハッシュで残すので、起動し直しても付け直しません
- Discord はスレッドの名前の変更を 10 分に 2 回ほどに制限します。同じスレッドの変更は 10 分あけ、
  その間に名前が何度変わっても、最後の名前だけを付けます
- 変えられなかったとき (権限が無い・レート制限など) は、ログに WARNING を出します。転送は止めません。
  一時的な失敗では、次の更新がなければ 10 分間隔で初回を含めて合計 3 回まで試します。
  権限不足などで拒否された場合や試行を終えた後も、次の更新で名前が届くと、また試します。
  そのため、Manage Threads が無いまま会話が続くと、最短で 10 分ごとに WARNING が出ます。
  ログに名前は出しません (スレッドの ID だけ)
- アーカイブ・ロック・削除されたスレッドは変えません
- スレッドの名前を手で変えても、Muse の名前が次に変わるまではそのままです。変わったら、Muse の名前で
  上書きします
- 「Muse アプリで作ったサイドチャットを同期する」で作ったスレッドでは、名前から目印を外して付けます

### Muse アプリで作ったサイドチャットを同期する (任意)

ふだんブリッジが扱うのは、Discord のスレッドから始めた会話だけです。`BRIDGE_SYNC_MUSE_SIDE_CHATS=true` に
すると、Muse アプリで作ったサイドチャットのうち、**名前に目印があるもの**にフォーラムのスレッドを作り、
双方向に転送します。Muse アプリの会話を Discord に出すことになるので、既定は `false` です。

使い方:

1. 設定に `BRIDGE_SYNC_MUSE_SIDE_CHATS=true` を足して起動し直します
2. Muse アプリで、同期したいサイドチャットの名前に `[discord]` を入れます (大文字小文字は問いません。
   目印は `BRIDGE_SYNC_SIDE_CHAT_MARKER` で変えられます)
3. そのサイドチャットに次にメッセージが来たとき、Bot がフォーラムにスレッドを作ります。スレッドの名前は、
   サイドチャットの名前から目印 (と先頭の絵文字) を除いたものです

- 写せるのは、見つけた後のメッセージだけです。それより前の会話は、musegadget に取り寄せる手段が
  無いので写せません。スレッドの最初の投稿に、そのことと、最新のメッセージの抜粋を載せます
- Muse アプリで人が打ったメッセージも、`BRIDGE_RELAY_MUSE_USER_MESSAGES` に関係なくスレッドへ投稿します。
  スレッドへの Discord の投稿は、ふだんどおり許可リストを通ったものだけを、そのサイドチャットへ送ります
- 名前から目印を外すか、アプリでサイドチャットをアーカイブすると、同期をやめます。スレッドへの投稿は
  送らず、⚠️ を付けます。目印を戻すと、次のメッセージから同期を再開します
- Discord でスレッドが閉じても (使われないまま自動で閉じたときも)、サイドチャットに次のメッセージが
  来ると同期を再開します。止めたいときは目印を外します。スレッドを削除すると、そのサイドチャットは
  二度と同期しません
- Bot がスレッドを作るので、フォーラムで **Send Messages (投稿の作成)** も要ります。「Discord Bot の作成」の
  4 つに足した URL は次のとおりです (ほかの任意の機能の権限も使うなら、その分も足します)。タグを必須にした
  フォーラムでは作れません (ログに WARNING が出ます)

  ```text
  https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=274877975616
  ```

- スレッドを作れなかったときは WARNING を出し、そのサイドチャットの次の更新 (1 分以上後) でやり直します。
  30 秒で作り終わらなかったときも同じですが、Discord には作られていることがあり、そのときはスレッドが
  2 つになります。ログには ID だけを出し、名前やメッセージは出しません
- 設定を `false` に戻すと、それまでに同期したスレッドは残りますが、どちら向きにも転送しません。
  スレッドへの投稿は送らず ⚠️ を付けます。サイドチャットの購読も開きません (目印を外したかどうかを
  見る手段が無くなるため)。もう一度 `true` にすると、目印のあるものは同期を再開します
- 目印を外した後に届いたものは転送しません。外したことは、名前を変えたときに届く更新 (`sessions.updated`)
  で知ります (2026-12-16、実機で確かめました)。Bot が止まっている間に外したときは、起動後に最初の更新が
  届くまでの間のものを転送することがあります (実機でまだ確かめていません)。人に見せたくない話をするときは、
  先に目印を外し、少し待ってからにします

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
| `BRIDGE_POST_VIA_WEBHOOK` | | `false` | `true` にすると、返答を Webhook から Muse の名前で投稿する (「返答を Muse の名前で投稿する」) |
| `BRIDGE_BACKFILL_MAX_MESSAGES` | | `50` | 起動したとき、Bot が止まっていた間の投稿をスレッドごとに読み直す件数の上限。新しい方から数える。`0` で読み直さない |
| `BRIDGE_BACKFILL_MAX_AGE_HOURS` | | `24` | 起動したときに読み直す投稿の古さの上限 (時間)。これより古い投稿は転送しない。`720` (30 日) まで |
| `BRIDGE_BACKFILL_TIMEOUT_S` | | `90` | 起動時の読み直しにかける時間の上限 (秒)。読み終えるまで転送を始めないので、超えたら残りを読まずに始める |
| `BRIDGE_EDIT_CORRECTIONS` | | `false` | `true` にすると、Muse が転送済みの返答を後から直したときに、Discord のメッセージを編集して合わせる。`BRIDGE_POST_VIA_WEBHOOK=true` なら Webhook から編集する (Webhook を使う前に Bot が投稿した返答は Bot から)。実機での確認が済むまでは `false` のままにする |
| `BRIDGE_RELAY_MUSE_USER_MESSAGES` | | `false` | `true` にすると、Muse アプリのサイドチャットで人が打ったメッセージを、引用の形で「Muse アプリのユーザーが送ったメッセージ」と示してスレッドへ投稿する。Bot 自身が送った分の戻り (エコー) と区別できないときは投稿しない。実機での確認が済むまでは `false` のままにする |
| `BRIDGE_BOT_AVATAR` | | (無し) | Bot のアイコンにする画像のファイルのパスか `https://` の URL (「Bot のアイコンと名前を設定から反映する」)。無ければアイコンに触れない |
| `BRIDGE_BOT_NAME_FROM_MUSE` | | `false` | `true` にすると、Bot のユーザー名を Muse の名前に合わせる |
| `BRIDGE_SYNC_THREAD_TITLE` | | `false` | `true` にすると、スレッドの名前を Muse が付けたサイドチャットの名前に合わせる (「スレッドの名前を Muse のサイドチャットの名前に合わせる」)。Bot に Manage Threads が要る |
| `BRIDGE_SYNC_MUSE_SIDE_CHATS` | | `false` | `true` にすると、Muse アプリで作ったサイドチャットのうち、名前に目印があるものにスレッドを作って双方向に転送する (「Muse アプリで作ったサイドチャットを同期する」) |
| `BRIDGE_SYNC_SIDE_CHAT_MARKER` | | `[discord]` | 同期するサイドチャットの名前に入れる目印。大文字小文字は問わない。1〜32 文字 |
| `BRIDGE_REBIND_FORUM` | | `false` | `true` にすると、データベースが別のフォーラムか別の `BRIDGE_INSTANCE_NAME` のものでも、今の設定のものとして起動する。1 回だけ使い、起動したら外す (「データベースを別のフォーラムで開いたとき」) |
| `BRIDGE_SUBSCRIPTION_IDLE_HOURS` | | `0` (閉じない) | 投稿も返答もこの時間ないスレッドの、Muse の購読を閉じる。次の投稿で購読し直すが、閉じている間に Muse が自分から送った返答は失われる (musegadget は購読し直しても過去の返答を送ってこない)。上限は `8760` (365 日) |
| `BRIDGE_STOP_REPLY_WAIT_S` | | `60` | 止めるとき、返答を待っているスレッドがあれば、購読を閉じる前に最大この秒数だけ返答を待つ。`0` なら待たない。上限は `300`。待つのは 10 分以内に Muse へ届けた投稿の返答だけ。待っている間にもう一度 SIGTERM か Ctrl-C を送ると、待つのをやめて止まる。ユニットと `compose.yaml` は止めるのに 90 秒まで待つので、延ばすときはそちらも延ばす |

- △ の 3 つは、少なくとも 1 つを設定します。Muse はこのホストでシェルを実行できるので、
  フォーラムに書ける人をそのまま通すと、その人がホストを操作できます。2 つのリストがどちらも空で
  `BRIDGE_ALLOW_EVERYONE` も `true` でなければ、起動せずに終了コード 2 で止まります。
  ID は、開発者モードでユーザーやロールを右クリックしてコピーします
- 許可されていない投稿は転送しません。ログには投稿者の ID と理由 (`author_not_allowed`) だけを出し、
  本文は出しません
- `BRIDGE_ALLOW_EVERYONE`・`BRIDGE_POST_VIA_WEBHOOK`・`BRIDGE_BOT_NAME_FROM_MUSE` に書けるのは `true`・`false`・`1`・`0`・`yes`・`no` (大文字小文字は問いません)
- Muse の資格情報は要りません。ペアリングと SDK トークンは musegadget が持っています
- 起動したとき、Bot が止まっていた間にフォーラムへ来た投稿を、スレッドの履歴から読み直して転送します。
  読むのは、動いているスレッドと、`BRIDGE_BACKFILL_MAX_AGE_HOURS` の間にアーカイブされたスレッドです。
  Bot が知らないスレッドは、最初の投稿がその時間より新しいものだけを読みます。読み直した投稿も、
  許可リストなど、その場で受けた投稿と同じ判定を通します
- 起動したとき、Bot が止まっていた間にアーカイブ・ロック・削除されたスレッドも反映します。
  削除されたスレッドへの返答は、投稿を試さずに失敗として記録します
- ロック中にモデレーターが投稿すると、許可リストに従って Muse に転送します。ロックが解けるまでは
  返答の購読を再開せず、スレッド名も変更しません。購読停止中の返答は後から取得できません
- 時間切れ (`BRIDGE_BACKFILL_TIMEOUT_S`)、Discord の障害、停止で読み残したスレッドは、読み始める位置を
  DB に残します。次に起動するまでにそのスレッドへ新しい投稿が転送されても、次の起動は残した位置から読みます。
  残した位置は、`BRIDGE_BACKFILL_MAX_AGE_HOURS` を過ぎると捨てます。WARNING の `threads_left` が 0 でないときは、
  次の起動で読み直されます
  - 読み直しは新しい投稿から `BRIDGE_BACKFILL_MAX_MESSAGES` 件までです。残した位置より後に、それを超える数の投稿が
    届いていると、古い方の読み残しには届きません
  - 読み残した投稿は、次の起動までに転送した新しい投稿より後に Muse へ届きます。起動をまたぐと順番は前後します
- 許可リストに人を足して起動し直すと、その人の投稿のうち、`BRIDGE_BACKFILL_MAX_AGE_HOURS` の間のもので、
  そのスレッドで最後に転送した投稿より後のものが転送されます。許可されずに捨てた投稿は記録しないので、
  起動のたびに判定し直すためです。送りたくなければ、足す前に `BRIDGE_BACKFILL_MAX_MESSAGES=0` で
  一度起動します
- `BRIDGE_DB_PATH` はユニットが設定するので、env ファイルには書きません
- データベースは、最初に起動したときのフォーラム (`DISCORD_FORUM_CHANNEL_ID`) と `BRIDGE_INSTANCE_NAME` を
  覚えます。違う設定で開くと起動しません (「データベースを別のフォーラムで開いたとき」)。
  前の版で作ったデータベースは、更新した後の最初の起動で、そのときの設定を覚えます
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

### 返答の訂正を集計する (#79)

通常の JSON ログを時刻順で渡すと、本文・ID・インスタンス名を出さずに件数だけを表示します。
`LOG_LEVEL=INFO` または `DEBUG` で使います。生のイベントの保存は不要です。

```sh
# systemd で動かしている場合 (リポジトリのルートで実行)
sudo journalctl -u muse-discord-bridge -o cat --since today \
    | uv run python -m muse_discord_bridge.correction_report
# Docker で動かしている場合
sudo docker logs --since 24h muse-discord-bridge \
    | sudo docker exec -i muse-discord-bridge python -m muse_discord_bridge.correction_report
```

- `done_pairs` は、`delta.message_done` に本文があり、同じ購読で、その後に本文のある確定済み
  `message.assistant` 行が届いた件数です。各返答で最初の 1 行だけを比べ、空白などを整えても異なる
  件数を `done_differences` に数えます。`message_done` に本文がなく、未確定の行や途中の断片から
  本文を組み立てた場合は `fallback_pairs` と `fallback_differences` に分けます。
  比較件数が 0 なら一致の有無は分かりません。違いがあっても Muse が意図的に直したかは分かりません。
- `replies_posted` は Discord に投稿した返答数、`detected` は後続の行も含む訂正の検出回数です。
  1 件の返答に複数の訂正が届くことがあります。検出と結果をインスタンス、会話、返答ごとに照合し、
  完了を `completed`、失敗を `failed`、対象外を `ignored` に数えます。完了時の分割数は `chunks`、
  編集・欠落・追加・削除の各合計は `edited`・`skipped`・`posted`・`deleted` です。
- `unmatched_detections` と `unmatched_outcomes` は、片方だけが記録された件数です。集計期間の境目や
  編集無効時 (`BRIDGE_EDIT_CORRECTIONS=false` のスキップは DEBUG) にも生じます。読めなかった行は
  `unreadable` に数えます。Docker ではコンテナを作り直すと以前のログは含まれません。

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

データベースの版は、起動したときに上がります。上げた後は戻せません。古い版のプログラムで開くと
「newer」を含むエラーで起動しません。更新を取り消すときは、コードを戻すのと一緒に、更新の前に取った
バックアップを「バックアップ」の節の手順で戻します。バックアップより後の記録は失われます。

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

その投稿は Muse へ届かなかったか、届いたかどうか分からないか、返答を取りこぼした可能性があります。
Bot は同じ投稿を自動では送り直さないので、必要なら投稿し直します。ログで、その投稿の `message_id` の行を
見ると理由が分かります。

- `state` が `failed`: 送れなかったことが確かです。再試行の上限を超えた (musegadget が Muse に
  つながっていない、など) か、Muse が受け付けませんでした
- `not relaying a post: its side chat is not synced any more`: 同期をやめたサイドチャット
  (名前から目印を外した、アプリでアーカイブした) のスレッドへの投稿です。送りません
- `state` が `unknown`: 送った後に確認が返らず、届いたかどうか分かりません。二重に送らないよう、
  送り直しません。Bot が送信の途中で止まった投稿も、次の起動でこうなります
- `a reply may have been lost while the bridge was down`: 投稿は Muse に届きましたが、Bot が止まって
  いる間に返答が書かれた可能性があります。musegadget は、購読し直しても過去の返答を送ってこないので、
  その返答は Discord に届きません。Muse アプリのサイドチャットで見られます。起動したとき、スレッドの
  最後に届けた投稿 (24 時間以内) の後に返答が 1 つも無ければ付けます。Muse がもともと返事をしなかった
  投稿にも付くことがあります。止めるときは、返答を待っているスレッドがあれば
  `BRIDGE_STOP_REPLY_WAIT_S` (既定 60 秒) まで待つので、計画した停止では起きにくくなっています

### 添付した画像が Muse に届かない

画像として送るのは、JPEG / PNG / GIF / WebP で 2 MiB 以下の 1 枚だけです (先頭から 3 枚目までを試します)。それ以外の添付は、
本文に URL などを書いて送ります。画像を読み込めなかったときも本文だけで送るので、⚠️ は付きません。
ログに次の WARNING が出ていれば、その投稿の `message_id` で探せます。

- `could not download the image`: Discord から画像を読めませんでした。`error` に例外の種類が出ます
- `the image is not what it says it is`: 中身が 4 つの形式のどれでもないか、2 MiB を超えていました。
  `detected` に中身から判定した形式が出ます
- `muse refused the message with its image; sending it without`: Muse が画像付きの送信を受け付けなかったので、
  本文だけで送り直しました

### サービスが起動しない

- 終了コード 2 で止まり、ログに `invalid configuration` と出る: 設定が足りないか、値がおかしいです。
  `problems` に項目が並びます。このときユニットは再起動しないので、env ファイルを直してから
  `sudo systemctl restart muse-discord-bridge` します
- 終了コード 2 で止まり、ログに `discord login failed` と出る: Discord がトークンを受け付けませんでした。
  Developer Portal でトークンを発行し直し、`DISCORD_BOT_TOKEN` を直してから起動し直します
- 終了コード 2 で止まり、ログに `replies cannot go through a webhook` と出る: `BRIDGE_POST_VIA_WEBHOOK=true` なのに、
  Webhook を使えません。`hint` が `Manage Webhooks` なら、Bot がフォーラムでその権限を持っていません。
  権限を足すか、設定を `false` に戻します。`hint` が `DISCORD_FORUM_CHANNEL_ID` なら、Bot がフォーラムを
  見られないか、ID が違います
- 終了コード 2 で止まり、ログに `the database belongs to another forum or instance` と出る:
  「データベースを別のフォーラムで開いたとき」を見ます
- 終了コード 1 で止まり、ログに `could not open the database` か `could not read the database` と出る:
  データベースを開けないか、読めませんでした。`error_type` に例外の種類、`error` に SQLite のメッセージが
  出ます。`database is locked` なら、同じ `BRIDGE_DB_PATH` を別のブリッジか別のプロセスが使っています。
  `disk I/O error` や `file is not a database` なら、ディスクの空きと、そのパスにあるファイルを確かめます
- `203/EXEC`: `/opt/muse-discord-bridge/.venv` が無いか、その Python がサービスから見えない場所にあります。
  `readlink -f /opt/muse-discord-bridge/.venv/bin/python` が `/opt` か `/usr` の下を指しているか確かめます。
  違えば `.venv` を消してから (`sudo rm -r /opt/muse-discord-bridge/.venv`)、`UV_PYTHON_INSTALL_DIR` を付けて
  `uv sync` をやり直します
- `216/GROUP`: `SupplementaryGroups=` に書いたグループがありません (「ソケットのグループを変える」)

### データベースを別のフォーラムで開いたとき

データベースは、最初に起動したときのフォーラムの ID と `BRIDGE_INSTANCE_NAME` (無ければ無し) を覚えます。
どちらかが今の設定と違うと、Discord につなぐ前に、ログに `the database belongs to another forum or instance`
と出して終了コード 2 で止まります。`recorded_forum_channel_id`・`recorded_instance_name` が覚えている値、
`forum_channel_id`・`instance_name` が今の設定です。フォーラムの ID が同じで `BRIDGE_INSTANCE_NAME` だけが
違うときは、`hint` が `only the instance name differs` で始まります。

- 2 つのブリッジが 1 つのデータベースを使っていた: ブリッジごとに `BRIDGE_DB_PATH` を分けます。
  既定の `data/bridge.sqlite3` は作業ディレクトリからの相対パスなので、手で動かすときは必ず指定します
- 意図して設定を変えた (動いているブリッジに `BRIDGE_INSTANCE_NAME` を付けた、フォーラムを作り直した):
  env ファイルに `BRIDGE_REBIND_FORUM=true` を足して 1 回起動します。データベースは今の設定を覚え直し、
  ログに WARNING の `the database was bound to this forum again` が出ます。起動したら
  `BRIDGE_REBIND_FORUM` を外します (残すと、起動のたびに WARNING が出て、取り違えを検出しません)
- 前のフォーラムのスレッドとサイドチャットの対応は、覚え直しても消えません。別のフォーラムに移って
  前の対応を持ち越したくなければ、新しい `BRIDGE_DB_PATH` で始めます

## Docker で動かす

systemd のユニットの代わりに、コンテナで動かすこともできます。ファイルは `deploy/docker/` にあります
(`Dockerfile` と `compose.yaml`)。この構成では musegadget をホストで動かし、Bot はホストのソケットに
つなぎます。

musegadget もコンテナに入れ、Muse がコマンドを実行できる範囲をそのコンテナに閉じ込める例が
`deploy/docker/musegadget/` にあります。Bluetooth LE はペアリングのときしか使わないので、ペアリングだけを
別のマシンで行えます。既存のペアリングを移して実機で接続と送受信を確認しました。新規の BLE ペアリングは
未検証です。手順は[コンテナの README](deploy/docker/musegadget/README.md)、調べたことは
`docs/research/2026-12-16-musegadget-in-docker.md` にあります。

### どちらを選ぶか

- 基本は systemd を勧めます。サンドボックスが細かく (システムコールの制限、`ProtectSystem=strict` など)、
  ソケットのグループも名前で渡せます
- Docker は、ホストのサービスを Docker でまとめて管理しているときや、ホストに uv と Python を
  入れたくないときに選びます
- 両方を同時に動かさないでください。同じトークンで 2 つの Bot が動き、データベースも別々になるので、
  同じ投稿を二重に転送します
- rootful の Docker を使います。rootless の Docker や userns-remap では、`group_add` に書いた GID が
  コンテナの中でソケットのグループにならず、つながりません
- `docker` グループは root と同じ権限なので、Muse のアカウント (`muse`) を入れてはいけません。
  下の手順は管理用のアカウントから `sudo` で実行します

### 準備と起動

「musegadget の導入」「Discord Bot の作成」を済ませてから行います。`muse-bridge` アカウントは要りません
(イメージの中の UID 10001 で動きます)。

1. コードを置き、設定ファイルを作ります。中身は「設定」の節と同じです。`BRIDGE_DB_PATH` と
   `MUSEGADGET_SOCKET` は `compose.yaml` が決めるので書きません。

   ```sh
   sudo git clone <REPO_URL> /opt/muse-discord-bridge
   sudo install -d -m 0700 /etc/muse-discord-bridge
   sudo install -m 0600 /opt/muse-discord-bridge/.env.example /etc/muse-discord-bridge/env
   sudoedit /etc/muse-discord-bridge/env
   ```

2. musegadget が再起動しても、ソケットのディレクトリを残すようにします。

   ```sh
   sudo install -d /etc/systemd/system/musegadget.service.d
   printf '[Service]\nRuntimeDirectoryPreserve=yes\n' \
       | sudo tee /etc/systemd/system/musegadget.service.d/preserve-runtime-dir.conf
   sudo systemctl daemon-reload
   ```

   コンテナには `/run/musegadget` をディレクトリごと読み取り専用で渡します。bind mount は渡したときの
   ディレクトリを指し続けますが、musegadget のユニットは止まるたびに `/run/musegadget` を消して
   作り直す (`RuntimeDirectory=`) ので、そのままでは musegadget を再起動したあと、Bot から新しいソケットが
   見えなくなります。ソケットのファイルだけを渡しても同じことが起きます。この設定を入れない場合は、
   musegadget を再起動するたびに `sudo docker compose restart` します

3. ソケットのグループの GID を、`compose.yaml` の隣の `.env` に書きます。コンテナにグループの名前は
   無いので、数値で渡します。この `.env` には GID だけを書き、トークンは書きません。

   ```sh
   cd /opt/muse-discord-bridge/deploy/docker
   echo "MUSEGADGET_SOCKET_GID=$(stat -c %g /run/musegadget/musegadget.sock)" | sudo tee .env
   ```

   musegadget を別の `--run-as` で入れ直すと GID も変わるので、書き直して `sudo docker compose up -d` します

4. イメージを作って起動し、ログを見ます。

   ```sh
   sudo docker compose up -d --build
   sudo docker compose logs -f --no-log-prefix bridge | jq -R 'fromjson? // .'
   ```

`BRIDGE_BOT_AVATAR` を使うときは、画像をイメージに入れません (利用者ごとの設定なので)。
`https://` の URL を書くか、画像のファイルを読み取り専用でマウントし、コンテナの中のパスを書きます。
`compose.yaml` の `volumes:` のコメントにある例を有効にし、env ファイルに
`BRIDGE_BOT_AVATAR=/config/avatar.png` と書きます。コンテナは UID 10001 で動くので、
画像は誰でも読めるモード (`0644`) にします。

SELinux が有効なホスト (Fedora・RHEL など) では、コンテナからホストのソケットにつなぐことを
ポリシーが止めることがあります (この構成では確かめていません)。`/run/musegadget` に `:z`・`:Z` を
付けると、musegadget が使うディレクトリのラベルが書き換わるので付けません。止められるときは systemd で
動かします。AppArmor (Ubuntu の `docker-default`) は、このソケットへの接続を止めません。

### 接続状態と自動復帰

`sudo docker compose ps` で Bot の状態を確認できます。両方の Compose で、Bot が起動を終え、
イベントループ・Discord Gateway・ローカルの musegadget が応答するかを調べます。
一時的な切断では再接続を待ちます。プロセス終了時とホスト再起動時には Docker が Bot を起動します。
保守で停止したままにするには `sudo docker compose stop bridge` を使います。
詳しくは [ヘルスチェックと復旧](deploy/docker/HEALTH.md) を参照してください。

### 終了コード 2 で止まったとき

systemd のユニットと違い、Compose には「この終了コードなら再起動しない」(`RestartPreventExitStatus=`) を
書けません。設定の誤りやトークンの拒否で終了コード 2 になっても、Docker は間隔を延ばしながら
(最長 1 分おきに) 再起動し続けます。再起動を繰り返していたら、終了コードとログを見ます。

```sh
sudo docker inspect -f '{{.State.ExitCode}} restarts={{.RestartCount}}' muse-discord-bridge
sudo docker compose logs --no-log-prefix --tail 20 bridge
```

2 なら「サービスが起動しない」の項目を見て env ファイルを直し、`sudo docker compose up -d` で
作り直します (env ファイルを変えると作り直されます)。すぐに直せないときは `sudo docker compose stop` で止めておきます。

### バックアップと戻し方

[定期バックアップと復元の手順](deploy/docker/backup/README.md) では、稼働中の DB を
ボリュームの外へ保存し、世代管理・整合性検査・空のディレクトリへの復元を行います。
両方の Docker 構成に対応します。以下はホストのソケットを使う単体構成で手動コピーする例です。

データベースは名前付きボリューム `muse-discord-bridge_bridge-data` の中にあります。イメージに sqlite3 の
コマンドは無いので、Python の `sqlite3` で `.backup` と同じことをします。Bot と同じ UID で開くので、
`-wal`・`-shm` の持ち主も変わりません。

```sh
cd /opt/muse-discord-bridge/deploy/docker
sudo install -d -m 0700 -o 10001 -g 10001 /var/backups/muse-discord-bridge
sudo docker compose run --rm --no-deps -v /var/backups/muse-discord-bridge:/backup \
    --entrypoint python bridge -c \
    'import sqlite3, sys; sqlite3.connect("/data/bridge.sqlite3").backup(sqlite3.connect(sys.argv[1]))' \
    "/backup/bridge-$(date +%Y%m%d).sqlite3"
```

戻すときは、Bot を止め、残っている `-wal`・`-shm` を消してから入れ替えます (理由は「バックアップ」の節)。

```sh
sudo docker compose stop bridge
sudo docker compose run --rm --no-deps -v /var/backups/muse-discord-bridge:/backup:ro \
    --entrypoint sh bridge -c \
    'rm -f /data/bridge.sqlite3-wal /data/bridge.sqlite3-shm && cp /backup/bridge-YYYYMMDD.sqlite3 /data/bridge.sqlite3'
sudo docker compose start bridge
```

`sudo docker compose down` はボリュームを残しますが、`-v` を付けるとデータベースも消えます。

### 更新

先にバックアップを取ります。

```sh
cd /opt/muse-discord-bridge/deploy/docker
sudo git -C /opt/muse-discord-bridge pull --ff-only
# 設定のひな形と Docker の設定の変更を確かめる
sudo git -C /opt/muse-discord-bridge diff ORIG_HEAD HEAD -- .env.example deploy/
sudo docker compose build --pull
sudo docker compose up -d
sudo docker image prune -f   # 古いイメージ (タグの外れたもの) を消す
```

データベースの版は一方向にしか上がりません。更新を取り消すときは、更新の前のバックアップも戻します
(上の「更新」の節と同じ)。

## 複数の Muse をつなぐ

Muse ごとに、musegadget・Bot・フォーラム・データベースを 1 組ずつ用意し、ブリッジのプロセスを
1 つずつ動かします。**同じフォーラムを 2 つのブリッジに見せてはいけません** (人の投稿が両方の Muse に
送られます)。systemd ではテンプレートユニット `deploy/systemd/muse-discord-bridge@.service` を、
Docker でホストのソケットを使う場合はプロジェクト名と設定ファイルを分けます。
musegadget も Docker で動かす場合は [複数台の手順](deploy/docker/musegadget/README.md#複数の-muse-を動かす) で
`compose.multi.yaml` を重ねます。起動前に[設定の重複と分離を検査](deploy/docker/musegadget/MULTI.md)
してください。`BRIDGE_INSTANCE_NAME` を設定すると、
ログの全行に `instance` が付きます。データベースを取り違えると、起動せずに止まります
(「データベースを別のフォーラムで開いたとき」)。2 つ目の Muse では確かめていません。手順と未確認の点は
`docs/research/2026-12-16-multi-muse.md` にあります。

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
