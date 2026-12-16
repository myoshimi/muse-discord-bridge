# 調査: Cloudflare Workers などのサーバレス環境で動かせるか

- 初回調査 2026-12-15、ローカルでの検証を追記 2026-12-16 (#88)
- 対象 Issue: #24
- 前提: 設計書 `docs/superpowers/specs/2026-12-15-muse-discord-bridge-design.md` の 3・4・6・8 章
- 表記: **[確認]** は一次資料 (コード・公式ドキュメント) で確かめたこと。**[推測]** はそこからの推論。
  **[ローカル検証]** は実験用の workerd での観測。出典は末尾の番号 ([S1] など) で示す

## 結論

1. **技術的には、1 つの Durable Object (DO) に Discord Gateway と Muse Link の 2 本の外向き
   WebSocket を持たせれば、常駐ホスト無しで動かせる見込みがある。** ただし Muse 側は SDK の
   Link 接続 (WebSocket + Noise XX + 独自の多重化) を TypeScript で作り直すことになる。
   公式の HTTP API や Webhook で Muse のチャットに投稿・受信する手段は見つからなかった
2. **Muse 側を作り直さない限り、常駐ホストは無くならない。** Discord 側だけを Workers に移しても、
   `musegadget` と Link を持つ常駐ホストが残る。経路が 1 段増えるだけで得るものが少ない
3. **推奨: 当面は常駐版 (MVP) を正とする。** サーバレス化は「全部を 1 つの DO に載せる」案を
   将来の選択肢として残し、着手は (a) Meta が公式の HTTP/Webhook API を出す、または
   (b) 実機で Worker から Link がつながり、規約上の扱いを Meta に確かめられた、のどちらかを
   満たしてからにする。常駐版では Muse とストアの Protocol を実装済み (#36)。
4. **[ローカル検証]** workerd で SQLite の版管理と重複排除を試し、プロセスをまたいで確認した。
   Discord ID を JS の数値で受けると精度が落ち、現行の `PRAGMA` とトランザクションにも変更が要る。
   4 節に再現手順と移植方針を示す。X25519 とローカルの WebSocket は動いたが、Muse への接続は未検証

## 調べたこと

- `facebookincubator/muse-gadget-sdk` の `main` (コミット `5e01115`、2026-12-14) の
  `linux/src/musegadget/` (`link_client.py`、`noise/`、`muse_api.py`、`config.py`、`identity.py`、
  `service.py`、`cli.py`、`server_hosts.py`)、`linux/README.md`、
  `linux/docs/raspberry-pi-2-headless.md`、`protocols/`、リポジトリの `README.md` [S1]
- `niclydon/muse-mcp` (コミット `43299b2`) の `README.md` [S2]
- Gadget SDK Terms [S3]
- Cloudflare の DO の WebSocket・料金・制限、Workers の WebSocket と Web Crypto のドキュメント [S4]〜[S8]
- Discord の Webhook Events のドキュメント [S9] と、Workers/DO 向けの Gateway クライアント [S10]

## 各論

### 1. Discord: DO で Gateway の接続を保てるか

**[確認]**

- DO は WebSocket のクライアントになれる。「You can also use WebSockets as a client to connect to
  other servers」[S4]。Worker からは `fetch()` に `Upgrade: websocket` を付けて開き、
  `resp.webSocket.accept()` で使う [S6]
- **休止 (Hibernation) は DO が WebSocket サーバのときだけ使える。**「Outgoing WebSockets do not
  hibernate.」[S4]。外向きの接続が開いている間は「prevents eviction for up to 15 minutes」で、
  その後も開いたままのことがある (「may remain open after that」) [S4]
- **コードを更新すると、接続中の WebSocket は切れる** (「A forced code update disconnects
  WebSockets」) [S4]
- CPU 時間は 1 回の呼び出し (HTTP リクエスト・WebSocket のメッセージ・Alarm) ごとに既定 30 秒で、
  メッセージが来るたびに戻る。`limits.cpu_ms` で 5 分まで延ばせる [S7]
- 料金: DO は 128 MB 分の wall-clock の時間で課金される。Paid プランは月 400,000 GB-s まで含まれ、
  超過は 100 万 GB-s あたり $12.50。Free プランは 1 日 13,000 GB-s [S5]
- `@discordkit/gateway` は DO で JS のタイマーが追い出しで消えることを前提に、DO の Alarm で
  ハートビート系のタイマーを置き換える仕組み (`Scheduler`) を持つ。RESUME (session id と
  sequence の再送) に対応し、Discord のセッション開始は 1 日 1000 回までなので、再接続が多い環境
  (Vercel Fluid の 13〜30 分の切断) では使い切るおそれがあると注意している [S10]
- **HTTP で届く仕組みはフォーラムの投稿に使えない。** Webhook Events で届くのは
  `APPLICATION_AUTHORIZED`、`ENTITLEMENT_*`、`QUEST_USER_ENROLLMENT`、`LOBBY_MESSAGE_*`、
  `GAME_DIRECT_MESSAGE_*` の 12 種だけで、ギルドの `MESSAGE_CREATE`・スレッド作成は無い [S9]。
  Interactions はスラッシュコマンドなどで、ふつうのメッセージは届かない (Issue #24 の前提どおり)

**[推測]**

- 1 つの DO を常に起こしておくと 0.125 GB × 2,592,000 秒 (30 日) = 324,000 GB-s で、Paid プランの
  月の込み分 (400,000) に収まる。Free プランでも 1 日 10,800 GB-s で 13,000 に収まる。
  DO を 2 つにすると Paid では月 3 ドル程度の超過になるので、Discord と Muse の 2 本の接続は
  1 つの DO にまとめる
- ハートビート (Discord の HELLO が示す間隔、ふつう 40 秒程度) の送受信が I/O になるので、
  実際には DO は起きたままでいる見込みが高い。ただし追い出しもデプロイでの切断も起きるので、
  `session_id`・`resume_gateway_url`・最後の `seq` を DO のストレージに書き、1 分ごとの Alarm で
  「接続が生きているか」を見て、切れていれば RESUME する作りにする。再接続のたびに IDENTIFY すると
  1 日 1000 回の枠を減らす
- 代わりの案: 小さな常駐の Gateway 中継を別に置き、署名付き HTTP で Worker へ渡す構成の例がある
  [S11]。ただしこれは常駐ホストを残すことになり、Muse 側の常駐と合わせる理由が無い。
  REST の定期取得 (Cron Trigger) はイベント駆動にならず、要件に合わない

### 2. Muse Link を Workers から張れるか

**Link クライアントのしていること [確認]** (SDK の `link_client.py`・`muse_api.py`・`noise/`) [S1]

| 段階 | 内容 |
|---|---|
| VM の取得 | `GET https://api.muse.ai/fetch_vms`。`Authorization: Bearer <access_token>`、`X-API-Version: 1.0.0`。`vm_list` の各要素から `vm_ws_url` (または `vm_url`)、`vm_auth_token`、`vm_id` を取る |
| デバイストークンの更新 | `POST /device_token/refresh`。`Authorization: Bearer hatch_refresh:<refresh_token>`、本文は `{"device_id": <node id>, "sdk_token": ...}`。**access と refresh の両方が新しくなる (rotation)**。サービスは access token が 3 時間を過ぎたとき (`TOKEN_REFRESH_AGE_S`) と、VM の取得が 401 のときに更新する。更新が 401 ならペアリングし直し |
| 接続 | `wss://<noise_host>/v1/noise?vm_id=...` に、`Authorization: Bearer <vm_auth_token>` を付けて WebSocket を開く。401 なら VM を取り直す。`websockets` の ping は 20 秒ごと、受信の上限は 128 KiB |
| Noise | `Noise_XX_25519_AESGCM_SHA256` の initiator。静的鍵は**セッションごとに新しく作る** (`write_message3`)。認証は upgrade 時の bearer が担い、メッセージ 3 のペイロードは空。nonce は 4 バイトの 0 と 64 ビットのビッグエンディアンの通し番号 |
| 多重化 | 暗号化したフレームを分割・再組立てする層 (`framing.py`、1 チャンク 65,489 バイト、最大 256 チャンク) の上に、`stream_id` 付きの `ServiceFrame` (リクエスト・レスポンス・本文チャンク・リセット) を手書きの protobuf で載せる (`envelope.py`)。宛先のサービスは `daemon` (0) と `gadget` (6) |
| 制御 | `gadget` サービスへ `POST /api/gadget/control` の長いストリームを開き、u32 (リトルエンディアン) の長さ付き JSON で `link.register` を送る。VM からは `link.invoke`・`link.unpaired` などが来る |
| チャット | 送信は `daemon` への `POST /chat/stream`。受信は `POST /chat/subscribe` (NDJSON)。Muse の名前は `GET /api/gadget/me` |

規模は `link_client.py` が 1,205 行、`noise/` が 6 ファイル計 1,836 行。同じプロトコルの C++ 版が
ESP32 向けにある (`esp32/components/noise_core/`) が、JavaScript 版は SDK に無い。
Noise とこの多重化の形式は `protocols/` の文書には書かれておらず、SDK のコードだけが仕様になっている。

**Workers で作れるか**

- [確認] Workers の Web Crypto は `X25519` (`generateKey`・`deriveBits`・`importKey`・`exportKey`)、
  `AES-GCM`、`HMAC`、`SHA-256` の digest に対応している [S8]。Noise のこの組み合わせ
  (25519 / AESGCM / SHA256) に要る暗号はそろっている。ChaCha20-Poly1305 と BLAKE2 は表に無いが、
  このプロトコルでは使わない
- [確認] 外向きの WebSocket は `fetch()` に `Upgrade: websocket` を付けて開ける [S6]。
  バイナリのフレームも送れる
- [ローカル検証] 4 節の DO から、同じ workerd 内のテスト相手に `https://` の `fetch()` で
  `Upgrade: websocket` とダミーの `Authorization` を送ると相手が両方のヘッダを確認し、101 を返した。
  `accept()` の前に `binaryType = "arraybuffer"` を指定してバイナリを往復させた。互換日が
  2026-03-17 以降の既定ではバイナリを `Blob` として受け取る [S12]。
  これは Worker 間の通信であり、外部への TLS 接続や実際の Muse の認証は試していない
- [ローカル検証] Web Crypto で X25519 鍵ペアを 2 組作り、公開鍵を `raw` 形式の 32 バイトとして
  出力し、上の WebSocket で往復した値を読み込んだ。両方の `deriveBits` で同じ 256 ビットを得た。
  Noise XX 全体の相互運用性は未確認
- [推測] CPU は問題にならない。暗号は Web Crypto のネイティブ実装で、1 メッセージあたりの処理は
  ミリ秒単位。30 秒の上限 [S7] には遠い
- [推測] 作業量は「Noise XX の initiator + フレーム分割 + `ServiceFrame` の protobuf + HTTP 風の
  ストリーム多重化 + 制御ストリーム + トークン更新」で、Python で 3,000 行ほどのものの移植になる。
  公開の仕様が無いので、SDK が変わると黙って壊れうる

**公式の HTTP/Webhook API [確認できず]**

- Muse のチャットへ外から投稿し、新着を受け取る公式の HTTP API や Webhook は見つからなかった。
  見つかったのは、モデルを呼ぶ API (`api.meta.ai/v1`) と、Muse が外部のサービスを呼ぶ
  Connector (MCP か REST。開発者が審査に出す仕組み) の報道・解説だけ [S13]。どちらも
  「サイドチャットのイベントを受け取る」ものではない
- `muse-mcp` は「There is no cloud version and no hosted API; you bring the paired device and the box」
  と書き、Link 自体もチャットの一覧・作成・改名・アーカイブ・削除をできないとしている [S2]

### 3. ペアリング済みの資格情報を別の実行環境へ移せるか

**[確認] SDK の文書とコード** [S1]

- `linux/docs/raspberry-pi-2-headless.md` (コミュニティの手順) は、Bluetooth の無い機器のために
  「別の機械でペアリングし、状態をコピーする」手順を載せている。BLE は「carries only the
  provisioning handshake」で、`pairing.json` ができたあとは `wss://<noise_host>/v1/noise` で話す。
  「The pairing is bound to the device identity in `identity.json`, not to the machine that
  performed the BLE handshake.」。移すのは `identity.json`・`pairing.json`・`sdk_token` の 3 つ
- 同じ文書の制限: 「Only one host may hold a pairing at a time. Leaving the pairing machine's service
  enabled gives two live control sessions for the same device.」。ペアリングし直すときは
  Bluetooth のある機械がまた要る
- `pairing.json` に入るのは `access_token`・`refresh_token`・`access_token_saved_at`・
  ノード ID・`noise_host`・`api_url_v2` など (`config.py`、`service.py`)。トークンの更新には
  `sdk_token` も送る (`muse_api.py`)
- 登録しない (`register_device=False`) Link セッションは制御ストリームも `link.register` も開かず、
  「cannot replace the normal run service's live transport for the same persistent device identity」
  (`linux/README.md`、音声通話の節)。ただし資格情報は「host-local pairing store」からだけ取り、
  トークンの期限切れは「let the normal `musegadget run` service refresh it first. Do not copy
  tokens into command-line arguments.」としている

**[確認] Gadget SDK Terms (「Muse Gadget SDK Token Terms of Use」、更新日の表示なし)** [S3]

- 1 節: SDK トークンは「personal, non-commercial use with your own Muse account」のため
- 2 節: 「it is personal to you. Other than by embedding it as described below, do not share or
  publish it.」、「A Token may be linked to no more than 50 total devices.」、
  「You are responsible for all activity under your Token.」
- 4 節: 「You may not circumvent or remove any usage restriction or safety measure.」
- 7 節: 「These terms govern your access to Muse through that code and the Gadget SDK Tokens.」
- 資格情報を別の機械やクラウドに置くこと、プロトコルを作り直すこと、についての条項は
  **見つからなかった** (許可も禁止も書いていない)

**[推測]**

- 技術的には、BLE のある Linux 機でペアリングした 3 ファイルの中身を DO のストレージ
  (と Workers の secret) に移せば、DO が同じデバイスとして Link を張れる見込みがある。
  移す元は「Bot 専用の新しい identity」にし、家の `musegadget` とは別のデバイスにする
  (同じ identity を 2 か所で動かすと、制御セッションが 2 本になるうえ、refresh token の
  rotation で片方の資格情報が使えなくなる)
- 規約は個人の非商用で自分のアカウントに使う限り、外部ホスティングを明示的には禁じていない。
  ただし「share」の範囲 (クラウド事業者の secret に置くこと) と、SDK 以外の実装でつなぐことは
  解釈の問題になる。着手前に Meta に確かめたほうがよい

### 4. 状態: SQLite → D1 / DO のストレージ

**[確認]** DO の SQL API は SQLite を使う DO でだけ使え、`DurableObjectStorage` の `sql` に出る
[S14]。DO の SQLite の料金は 2026-01 から (行の読み書きと保存量) [S5]。

**[確認]** DO の `ctx.storage.sql.exec()` は同期呼び出しで、明示的なトランザクションは
`ctx.storage.transactionSync()` を使う [S14]。書き手は 2 本の接続を持つ 1 つの DO なので、
その DO に状態も持たせれば、今の `StorePort` と同様に同期 API を使える。これを D1 より優先する。

#### ローカルでの再現手順 (#24、#88)

リポジトリ直下で次を実行する。プロジェクトの Python 環境と `npx` を使う。初回は npm から
`workerd@1.20261214.1` を取得する。Cloudflare や Discord のアカウント、SDK トークンは不要。

```sh
uv run --locked python experiments/workerd/run.py
```

[実験コード](../../experiments/workerd/) は Python 版の `_MIGRATIONS` を読み、Discord ID と
読み直し位置の列だけを `TEXT NOT NULL` に置き換えた SQL を一時ディレクトリに作る。
互換日を 2026-12-01 に固定し、SQLite 用に `enableSql` と一時ディスクを使う [S15]。
同じディスクで `workerd test` を 2 回実行し、初回に作ったデータを別プロセスで読み直す。
`globalOutbound` はテスト相手に固定してあり、Worker は外部へ接続しない。終了時に一時データを消す。
成功時は作成と再起動のそれぞれで `[ PASS ] bridge` が出る。チェックの失敗は終了コードに反映される。

**[ローカル検証] 2026-12-16 に 2 回とも成功した。**

| 対象 | 観測結果 | 移植方針 |
|---|---|---|
| Discord の ID | `SELECT 9007199254740993` を JS で読むと `9007199254740992` になった。SQL で先に `CAST(... AS TEXT)` すれば元の値を保持 | HTTP API の 64 ビット ID は文字列で扱う [S16]。DB は符号なし 64 ビットの最大値まで収まる 20 桁の十進文字列に左ゼロ詰めする |
| 新旧の順序 | `2^53 + 3` と `2^53 + 4` は JS の Number で同じ値になる。20 桁の文字列なら順序と一意性を保てた。桁数の異なる 9 と 10 の小さい方、最大の `2^64 − 1` も正しく取得 | 同じ桁数にそろえると `ORDER BY`、`MAX`、`MIN` が数値順で働く。API に戻すときは `BigInt(value).toString()` で先頭のゼロを外す |
| 版管理 | `PRAGMA user_version` の読み書きと `PRAGMA journal_mode = WAL` は `SQLITE_AUTH` で拒否された | WAL 指定は省き、専用の版管理表に適用済みの版を記録する。現行の全 7 段階を適用し、再起動時に再適用しないことを確認した |
| 原子性 | `BEGIN IMMEDIATE` は拒否された。`transactionSync()` 内で例外を投げると、表作成と版の追加が両方戻った。投稿の挿入も取り消せた | 各版の DDL と版の追加を 1 つの同期コールバックにまとめる。ネットワーク送信は外で行う |
| 外部キーと重複 | `PRAGMA foreign_keys` は既定で 1。未登録のスレッドへの挿入は失敗。再起動後に同じ投稿・返答の再登録を防ぎ、分割投稿済み ID の JSON も保持 | 対応表と各記録の間に外部キーを残す。分割投稿の ID は JSON 配列内でも文字列とする |

**[移植時の注意]** この試作は新規 DB でスキーマと一部の SQL を確かめた。既存 DB の移行や
`StorePort` 全体の実装は含まない。移行時は Python 側で `discord_message_ids` の JSON 数値や
`binding` のフォーラム ID を文字列に変換してから JS に渡す。名前のハッシュを掃除する
`prune_thread_titles` でも ID を整数に戻さず、キーと表で表記をそろえる。送信中の異常終了、
本番での永続性と Alarm からの復旧も別途試す必要がある。記録ファイル (`record_events_path`) の
代替にはログや R2 が考えられるが、本文を含み得るため保存先と保持期間を決める必要がある。

### 5. 推奨する構成と、今しておくこと

**構成の比較 [推測]**

| 案 | 常駐ホスト | Muse 側 | 評価 |
|---|---|---|---|
| A. 今の常駐版 (MVP) | 要る | `musegadget` のソケット | 公式の SDK だけを使う。資格情報を Bot が持たない。**当面はこれ** |
| B. Discord だけ Workers/DO、Muse は常駐 | 要る | 常駐の中継から DO へ | 常駐は消えない。経路と障害点が増えるだけ。**採らない** |
| C. 1 つの DO に Gateway と Link の両方 | 不要 | Link を TS で作り直す | 技術的には成り立つ見込み。非公開のプロトコル依存と規約の解釈が残る。**将来の選択肢** |
| D. 公式の HTTP/Webhook API が出たら Workers + DO (または Workers + Queue) | 不要 | 公式 API | 出れば最善。今は無い |

C を選ぶときの形: DO 1 つが (1) Gateway の接続と RESUME、(2) Link の接続 (VM の取得・トークン更新・
Noise・サイドチャットの購読)、(3) SQLite の状態、(4) 1 分ごとの Alarm による見張りと再試行、を持つ。
入口の Worker は DO を起こすためと、状態の確認のためだけに置く。

**今のコードでしておくこと (どちらの案にも効くもの)**

1. **[確認] Muse クライアントの境界。** `Bridge` は `MusePort` を受け取る (#36)。
   `send()` の結果 (`SendAck` / `MuseNotSent` / `MuseRejected` / `MuseSendUnknown`) と
   `subscribe()` が切れた後の再購読を、別実装でも同じ意味に保つ
2. **[確認] ストアの境界。** 同期 API の `StorePort` も実装済み (#36)。両 Protocol は
   `tests/test_bridge.py` で具象クラスのメソッドと引数、同期・非同期の一致、呼び出しの網羅を
   確かめている。DO へ移す際には 4 節の変更を加え、状態遷移の検証を `tests/test_store.py` から移す
3. **Discord の型を中に入れない。** 今も `discord_io/bot.py` で `ForumMessage` に変換してから
   `Bridge.handle_message()` に渡しているので、この境界を守る。許可リスト・フィルタ・整形は
   純粋な関数のままにしておけば、TS に移すときの仕様とテストの写しにそのまま使える
4. **再試行を記録から再開できる形を保つ。** 今は起動時の `Bridge.start()` が残った行を拾い直す。
   DO では「Alarm で起きたら同じ処理を呼ぶ」ことになるので、待ちの状態をメモリ上のタスクだけに
   持たないようにする (`pending` の行と次に試す時刻を記録に残す)

Python のまま Workers (Python Workers) に載せられるかは調べていない。discord.py と
Unix ソケットのクライアントはそのまま動かない見込みが高いので [推測]、C を選ぶなら TS で書き直す前提で、
上の境界と既存のテストを仕様として持っていく。

## 未確認のこと

- Worker から `/v1/noise` へ、`Authorization` 付きの upgrade が受け付けられるか
  (Cloudflare の送信元の IP や User-Agent を Muse 側が拒まないか)。実機で試すしかない
- workerd で Noise XX のハンドシェイクから多重化まで SDK と相互運用できるか
- Workers の WebSocket が ping を送るか。Link の VM 側が無通信の接続を何秒で切るか
- 登録しない (`register_device=False`) セッションで `/chat/stream` と `/chat/subscribe` が使えるか
  (使えれば、Bot は `link.register` を省ける)
- 規約: SDK 以外の実装で Link につなぐこと、トークンと資格情報をクラウドの secret に置くことの扱い。
  Meta への問い合わせが要る
- DO の外向き WebSocket が 15 分を過ぎても実際に保たれるか。追い出しの頻度
- 既存 DB の変換と、デプロイ後の DO の Alarm による再開 (4 節)
- 外向き WebSocket で受けたメッセージが DO の「リクエスト」として課金されるか
- Python Workers で discord.py や `websockets` が動くか (調べていない)
- Muse の Connector (Muse から外部を呼ぶ仕組み) で、Muse の返答を Discord へ送らせる案が
  成り立つか (Muse の判断で呼ばれるので、全メッセージのイベント駆動の転送にはならない見込み)

## 出典

初回調査は 2026-12-15。[S8]・[S12]・[S14]〜[S16] は 2026-12-16 に確認した。

- [S1] facebookincubator/muse-gadget-sdk、コミット `5e01115` —
  <https://github.com/facebookincubator/muse-gadget-sdk/tree/5e011153dca517d7f75ac530ab868f083f38880d>
  (`linux/src/musegadget/link_client.py`・`muse_api.py`・`config.py`・`service.py`・`cli.py`・
  `noise/noise_xx.py`・`noise/framing.py`・`noise/envelope.py`、`linux/README.md`、
  `linux/docs/raspberry-pi-2-headless.md`、`protocols/DEVICE.md`)
- [S2] niclydon/muse-mcp `README.md`、コミット `43299b2` — <https://github.com/niclydon/muse-mcp>
- [S3] Muse Gadget SDK Token Terms of Use — <https://gadgets.muse.ai/sdk-terms>
- [S4] Cloudflare: Durable Objects — Use WebSockets —
  <https://developers.cloudflare.com/durable-objects/best-practices/websockets/>
- [S5] Cloudflare: Durable Objects — Pricing —
  <https://developers.cloudflare.com/durable-objects/platform/pricing/>
- [S6] Cloudflare: Workers — Using the WebSockets API —
  <https://developers.cloudflare.com/workers/examples/websockets/>
- [S7] Cloudflare: Durable Objects — Limits —
  <https://developers.cloudflare.com/durable-objects/platform/limits/>
- [S8] Cloudflare: Workers — Web Crypto —
  <https://developers.cloudflare.com/workers/runtime-apis/web-crypto/>
- [S9] Discord: Webhook Events — <https://docs.discord.com/developers/events/webhook-events>
- [S10] `@discordkit/gateway` (JSR) — <https://jsr.io/@discordkit/gateway>
- [S11] marceloeatworld/discord-bridge (常駐の Gateway から Worker へ署名付き HTTP で渡す例) —
  <https://awesome.ecosyste.ms/projects/github.com%2Fmarceloeatworld%2Fdiscord-bridge>
- [S12] Cloudflare: WebSockets — Binary messages —
  <https://developers.cloudflare.com/workers/runtime-apis/websockets/#binary-messages>
- [S13] Muse の Connector とモデル API についての報道・解説 (いずれも二次資料) —
  <https://cryptobriefing.com/meta-muse-developer-connector-api-access/>、
  <https://parallel.ai/articles/meta-muse-custom-integrations>、
  Meta のヘルプ「How Muse works with Connectors」 —
  <https://www.meta.com/mr-in/help/superintelligence/1687253048996149/>
- [S14] Cloudflare: SQLite-backed Durable Object Storage —
  <https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/>
- [S15] Cloudflare: workerd の設定スキーマ —
  <https://github.com/cloudflare/workerd/blob/main/src/workerd/server/workerd.capnp>
- [S16] Discord: API Reference — Snowflakes —
  <https://docs.discord.com/developers/reference#snowflakes>
