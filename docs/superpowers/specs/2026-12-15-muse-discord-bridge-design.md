# 設計: Discord フォーラムと Muse サイドチャットの双方向連携 Bot

- 日付: 2026-12-15
- 対象 Issue: #3 (Step 1)
- 状態: MVP を実装した (#10)。実装で決めたことは各章に書き足した。実機で確かめる項目は
  「13. 実機でしか確かめられないこと」にまとめた。2026-12-16 の実機の確認結果 (#12) を反映した (#77)

## 1. 目的

Discord の指定したフォーラムチャンネルに立ったスレッドと、Meta のパーソナル AI エージェント
「Muse」のサイドチャットを、1 スレッド対 1 サイドチャットで結び、片側で起きたことを
イベント駆動で反対側へ転送する常駐 Bot を作る。

- Discord のスレッド作成・新規メッセージを受けたら、対応するサイドチャットへ投稿する
- そのサイドチャットで Muse が返答したら、元のスレッドへ投稿する
- 中継サーバ (Cloudflare Workers の MuseKnock など) を挟まず、自前の常駐環境だけで完結させる

## 2. ゴール・非ゴール・アンチゴール

**ゴール (MVP)**

- 1 つのフォーラムチャンネル配下のスレッドと、スレッドごとのサイドチャットとの間で、
  テキストを双方向に転送する
- 再接続・再起動・再送があっても、同じメッセージを二重に転送しない
- Bot 自身の投稿を拾い直して無限に往復しない
- systemd で常駐でき、失敗はリトライし、構造化ログで追える

**非ゴール (MVP では扱わない。後続の Issue で扱う)**

- 画像などの添付ファイルの中身の転送 (MVP では URL とメタデータだけを送る。
  画像 1 枚を `image` で送ることは、MVP の後に足した (#14、9.1))
- メッセージの編集・削除の同期
- Bot が止まっている間に Discord に投稿されたメッセージの取り込み
- Muse アプリから人がサイドチャットに打ったメッセージの Discord への転送
- 複数のフォーラムチャンネル

**アンチゴール (動いても、こうなったら失敗)**

- Discord と Muse の間で無限に往復する
- Muse の返答に含まれる `@everyone` などで、Discord のメンバーに通知が飛ぶ
- トークンなどの資格情報がログやリポジトリに出る
- Bot を動かすために、Muse に必要以上の権限 (sudo を持つアカウントでのシェル) を渡す

## 3. Muse Gadget SDK の調査結果

調べた版: `facebookincubator/muse-gadget-sdk` の `main` (2026-12-15 時点)。
主に `linux/README.md`、`linux/AGENTS.md`、`linux/src/musegadget/service.py`、
`link_client.py`、`muse_turn.py`、`terminal_chat.py` を読んだ。
参考実装の `niclydon/muse-mcp` も同じ SDK の上に作られている。

### 3.1 全体像

SDK の Linux Device SDK (`linux/`) は、Linux マシンを「Muse gadget」(Muse Link デバイス) にする。

- `install.sh --sdk-token mgst_…` で `musegadget` サービスが入り、Muse アプリから
  Bluetooth LE でペアリングする (ペアリング窓は 10 分。スマートフォンの Muse アプリで
  **Allow community devices** を有効にする必要がある)
- サービスはペアリング情報とトークンを `/var/lib/musegadget` に root だけが読める形で持ち、
  利用者の Muse (VM) へ WebSocket + Noise の Link 接続を張り続ける
- 同じマシン上のプログラムは、**ローカルの Unix ソケット**経由で、資格情報を持たずに
  Muse とやりとりできる。CLI の `musegadget send-user-msg` と `musegadget chat` も
  このソケットを使っている

### 3.2 ローカルソケットのプロトコル

- パス: `/run/musegadget/musegadget.sock` (環境変数 `MUSEGADGET_SOCKET` で変えられる)
- 権限: `0660`。接続できるのは root と、Muse のコマンドを実行するアカウントのグループ
- 1 接続に 1 リクエスト。リクエストは JSON 1 行 (上限 4 MiB)

| リクエスト | 応答 |
|---|---|
| `{"message": "...", "session_id": "...", "image": {...}, "wait": 秒}` | JSON 1 行。成功時は `{"ok": true, "response": {...}}` |
| `{"op": "subscribe_chat", "session_id": "..."}` | NDJSON のストリーム (下記) |
| `{"op": "muse_name"}` | `{"ok": true, "muse_name": "..."}` |

**送信**

- `session_id` を付けるとサイドチャットへ、付けないとメインチャットへ投稿する
- `session_id` は `[A-Za-z0-9-]{1,64}`。**Muse がまだ知らない ID に送ると、そのサイドチャットが作られる**
- `image` は `{"mime_type", "data_base64", "filename"}`。JPEG / PNG / GIF / WebP、2 MiB まで、1 メッセージに 1 枚
- `wait` (1〜600 秒) を付けると返答まで接続を保ち、`reply` に返答の本文が入る。
  同じチャットで `wait` 付きの要求は直列化される
- 受理の確認 (acknowledgement) は `response` に入る。`response.get("result", response)` の
  `message_id` (または `reply_to_message_id`) が、投稿したユーザーメッセージの ID。
  `session_id` も返る
- 失敗は `{"ok": false, "error": "..."}`、または Muse が拒否したときの `{"ok": false, "status": N}`。
  `"not connected to the Muse"` と `"the pairing changed before the message went; it was not sent"` は
  **送られていない**ことが確定している。確認が返る前に接続が切れたときは、送られたかどうか分からない

**購読 (`subscribe_chat`)**

- 応答は NDJSON。`{"type": "ready"}` のあと `{"type": "chat_event", "event": {...}}` が続き、
  最後に `{"type": "error", "error": "..."}` で終わる
- 購読は**その時点の Link 接続の上でだけ**生きる。サービスが Muse へ再接続すると購読は
  `error` で終わるので、クライアントが購読し直す
- **まだ存在しないサイドチャットは購読できない** (上流は 404。ソケット経由では
  `"Muse chat subscription failed"` としか返らず、404 と区別できない)。SDK の `send_and_wait` も、
  新しいサイドチャットでは「先に送ってから購読する」順にしている
- 購読を開いても、過去のメッセージは再生されない (#64 で実機で確かめた。SDK のコードには
  `muse_turn.ReplayScope` があるが、ソケットの購読では効いていない)。届くのは状態のスナップショット
  (`model_lock.updated`・`agent.status`・`task.status`・`approvals.snapshot`) だけで、返答
  (`delta.*`・`message.assistant`) も `message.user` も届かない。**購読が開いていない間に書かれた
  返答は失われる。** 同じ返答が 2 度届いたときに備えて、受信側の ID による重複排除は残す
- SDK (musegadget 0.1.0) の `subscribe_chat` には、続きから受け取る指定 (`after_seq` のようなもの) が無い。
  ソケット経由では履歴も取れない (`GET /chat/history` は `LinkSession.request()` 側の機能)
- `session_id` を付けない購読 (`{"op": "subscribe_chat"}`) は、メインのチャットのイベントだけを受け取る。
  サイドチャットのイベントは届かないので、購読をサイドチャットごとに張る (#64)

### 3.3 チャットイベントの形

`chat_event` の `event` は次の形の dict。SDK のコードが読んでいるキーから整理した
(実機の実データでの確認は 13 章)。

```json
{
  "type": "event",
  "event": "message.assistant",
  "seq": 42,
  "session_id": "…",
  "message_id": "…",
  "payload": {
    "session_id": "…",
    "message_id": "…",
    "role": "assistant",
    "display_text": "…",
    "transcript": "… または構造化データ",
    "content": "…",
    "reply_to_message_id": "…",
    "parent_message_id": "…"
  }
}
```

- `session_id` は `payload.session_id` か `event.session_id`、メッセージ ID は
  `payload.message_id`、`event.message_id`、`payload.id` の順に探す
- イベント名 (`event`)
  - `message.user`: ユーザーのメッセージ (Bot が送ったものも、Muse アプリで打ったものも。
    どちらもサイドチャットの購読に届くことを実機で確かめた。13 章の 11)。
    画像を付けた送信では、`metadata.attachments` に画像の情報 (`mime_type`・`bytes_len`・`width`・`height`) が、
    `metadata.parts` に本文と画像の部品 (`text` と `file_ref`) が入る (実機。13 章の 13)
  - `delta.message_start` / `delta.text_append` (`payload.text` が差分) / `delta.message_done`: 返答のストリーミング
  - `message.assistant`: 確定した返答の行
  - `agent.status` / `task.status`: 進捗。`task.status` の `completed` / `failed` などが終わりの印
  - `sessions.updated`: サイドチャットの情報の更新。`session.session_id`・`session.title` (Muse が付けた名前)・
    `session.snippet`・`session.archived`・`session.updated_at`・`is_thread` などを持つ。購読している
    サイドチャットに届く (実機。13 章の 16)。`BRIDGE_SYNC_THREAD_TITLE=true` のとき、`session.title` を
    スレッドの名前に使う (9.2 の 10、#76)。サイドチャットを指定しない購読 (メインのチャット) には、
    ほかのサイドチャットにメッセージが来るたびに、そのサイドチャットの `sessions.updated`
    (`is_thread: true`、`is_primary: false`) が届く。メッセージそのものは届かない (実機。13 章の 17)。
    これでアプリで作ったサイドチャットを見つけて同期する (9.5、#78)
- 本文は `display_text` → `transcript` (文字列か構造化データ) → `content` の順に取る
- `seq` は 2 系列ある。`message.user` / `message.assistant` の「行」はチャット自身の通し番号、
  ライブの差分・状態イベントは別の番号
- 1 イベントは 256 KiB まで

### 3.4 制約と注意

- **Muse はこのマシンでシェルを持つ。** サービスは `system.run`・`file.read`・`file.write` を
  Muse に提供し、インストール時に選んだアカウントの権限で実行する。sudo を持つアカウントなら
  Muse も sudo を使える。Bot を置くホストでは `install.sh --run-as <専用アカウント>` で
  sudo を持たない専用アカウントを選ぶ (`examples/command_guard` で実行前の検査も足せる)
- ペアリングはスマートフォンでの操作が要るので、自動化できない
- Link はチャットの一覧・作成・改名・アーカイブ・削除をできない (`muse-mcp` の README)。
  サイドチャットは「新しい ID に送る」ことでしか作れず、題名も付けられない

## 4. Muse との接続方式の選定

| 方式 | 受信 (Muse → Discord) | 長所 | 短所 |
|---|---|---|---|
| A. CLI を呼ぶ (`musegadget send-user-msg --session-id … --wait`) | `--wait` の戻り値だけ | 最も簡単 | 1 通ごとにプロセスを起こす。待っている間に来た 2 通目は直列化される。Muse から後で届く返答や、`--wait` を過ぎた返答を取れない。イベント駆動にならない |
| **B. ローカルソケットを直接使う** | `subscribe_chat` の NDJSON | イベント駆動。asyncio でそのまま書ける。資格情報が要らない。`musegadget` パッケージを import しないので、Python の版や venv がサービスと独立する | プロトコルはサービスの docstring にあるだけで、公開 API として版管理されていない |
| C. SDK を直接使う (`LinkSession` を自プロセスで持つ) | `subscribe_chat` | 履歴 API なども使える | 別のデバイスとしてペアリングが要る。サービスと同じホストで動かすと識別子・Bluetooth がぶつかる。SDK の内部 API に依存する |
| D. `muse-mcp` を挟む | `events` ツール | チャット管理の道具が揃っている | MCP サーバという中継層が 1 つ増える。Muse 側に bridge 用チャットの準備も要る |

**B を採る。** 要件の「イベント駆動」と「中継サーバを挟まない」を両方満たし、
Bot は資格情報を持たない (SDK トークンは `musegadget` サービスだけが持つ)。
プロトコルの変化に備え、ソケットの扱いは `muse/client.py` に閉じ込め、
テストではプロトコルを模した偽サーバを使う。将来 C に替えるときも、この層だけを差し替える。

このため、当初の案にあった `MUSE_SDK_TOKEN` は **Bot の `.env` には置かない**。
SDK トークンは `musegadget` のインストール時に渡し、サービスが root だけが読める場所に保存する。

## 5. ルーティング方式の比較

| 方式 | 中身 | 評価 |
|---|---|---|
| ハブ＆スポーク | Bot はすべてを Muse の「受付用サイドチャット」へ送り、Muse (エージェント) が `thread_id` ごとに専用サイドチャットを作って振り分ける | 振り分けを LLM の判断に頼るので、取り違え・取りこぼしが起きうる。Link はチャットを作れないので、Muse 側にチャットを操作する仕組み (`muse-mcp` の bridge チャット相当) が別に要る。返答をどのスレッドへ返すかも、Muse の書式に頼ることになる |
| **直接対応付け** | Bot が `thread_id` ごとに新しい `session_id` (UUID v4) を作り、SQLite に対応を保存して、そのサイドチャットへ直接送る | 新しい ID への送信でサイドチャットが作られるので、Muse 側に準備が要らない。返答はサイドチャットごとの購読で届くので、どのスレッドの返答かが決まっている |

**直接対応付けを採る。** 決定的で、Muse 側の振る舞いに頼らない。
`session_id` は乱数の UUID v4 にする。スレッド ID から決定的に作る (UUID v5 など) と、
SQLite を失って作り直したときに既存のサイドチャットへつながり、前の会話の続きに新しいスレッドの
会話が混ざる (当初は購読の再生で過去の返答が重複して流れることも心配したが、実機では再生されない。#64)。SQLite は対応表の正本なので、運用手順でバックアップを取る。

## 6. 全体構成

```text
 Discord Gateway                                         musegadget サービス
 (discord.py)                                            (Link 接続を保持)
      │ on_message                                              ▲  │
      ▼                                                         │  │ NDJSON
 ┌──────────────┐   ForumMessage   ┌──────────────┐  send       │  │ chat_event
 │ discord_io   │ ───────────────▶ │   bridge     │ ────────────┘  │
 │ (filter・変換)│                  │ (送信キュー)  │                 │
 └──────────────┘                  │              │ ◀───────────────┘
      ▲                            │ subscription │  subscribe(session_id)
      │ thread.send                │ manager      │
      └─────────────────────────── │ (返答の組立)  │
                                   └──────┬───────┘
                                          │
                                       SQLite
                         (thread_map / inbound_messages / outbound_messages)
```

## 7. ディレクトリ構成

```text
.
├── pyproject.toml            # uv で管理。依存: discord.py, python-dotenv
├── uv.lock
├── .python-version
├── .env.example              # 値を空にした設定の例
├── .gitignore                # .env, data/, *.sqlite3 などを含める
├── README.md                 # セットアップ手順 (musegadget の導入、Discord Bot の作り方)
├── deploy/
│   └── systemd/muse-discord-bridge.service
├── docs/
│   └── superpowers/specs/    # 設計書
├── src/muse_discord_bridge/
│   ├── __init__.py
│   ├── __main__.py           # python -m muse_discord_bridge
│   ├── app.py                # 部品を組み立てて起動・停止する
│   ├── config.py             # 環境変数から Settings を作る
│   ├── logging_setup.py      # JSON 1 行のログ
│   ├── store.py              # SQLite (スキーマとマイグレーション、リポジトリ)
│   ├── bridge.py             # 送信キュー、購読の管理、返答の組立と投稿。DiscordPort・MusePort・StorePort もここ
│   ├── typing_indicator.py   # Muse の作業中の判定と、Discord の入力中の出し直し (9.2 の 8)
│   ├── thread_title.py       # スレッドの名前をサイドチャットの名前に合わせる (9.2 の 10、#76)
│   ├── side_chat_sync.py     # アプリで作ったサイドチャットの選び方・スレッドの名前・最初の投稿 (9.5、#78)
│   ├── discord_io/
│   │   ├── __init__.py
│   │   ├── bot.py            # discord.Client。イベントを bridge へ渡す
│   │   ├── filters.py        # 転送対象かどうかの判定
│   │   ├── access.py         # 転送してよい投稿者の許可リスト
│   │   ├── models.py         # ForumMessage, Attachment
│   │   ├── images.py         # Muse へ送る画像を添付から選び、読み込んで確かめる
│   │   ├── avatar.py         # Bot のアイコンの画像を、ファイルか URL から読んで確かめる (#65)
│   │   ├── profile.py        # Bot のアイコンと表示名を設定から反映する (#65)
│   │   └── formatting.py     # Muse 向けの本文、Discord 向けの分割
│   └── muse/
│       ├── __init__.py
│       ├── client.py         # ローカルソケットのクライアント (send / subscribe / muse_name)
│       └── events.py         # chat_event の解釈、返答の確定を検出する
└── tests/
    ├── fakes/
    │   ├── fake_musegadget.py  # ソケットのプロトコルを模した偽サーバ
    │   ├── fake_discord.py     # discord.py のオブジェクトの偽物
    │   ├── fake_port.py        # bridge から見た Discord (DiscordPort) の偽物
    │   └── manual_clock.py     # テストが進める時計と sleep (入力中の出し直しのテスト用)
    ├── test_config.py
    ├── test_store.py
    ├── test_muse_client.py
    ├── test_muse_events.py
    ├── test_discord_filters.py
    ├── test_access.py
    ├── test_formatting.py
    ├── test_bridge.py          # 偽サーバと偽の Discord を使った結合テスト
    ├── test_images.py
    ├── test_bridge_images.py   # 画像を添えた送信の結合テスト
    ├── test_typing_indicator.py
    ├── test_thread_title.py
    ├── test_discord_bot.py
    └── test_app.py
```

`discord_io` という名前は、PyPI の `discord` パッケージと名前がぶつからないようにするため。

## 8. SQLite スキーマ

標準ライブラリの `sqlite3` を使う。WAL モード、`foreign_keys=ON`。版は `PRAGMA user_version` で管理し、
起動時に順に上げる。Discord の ID (snowflake) は 64 ビット整数なので `INTEGER` で持つ。
時刻は UTC の ISO 8601 文字列。

```sql
-- スレッドとサイドチャットの対応 (1 対 1)
CREATE TABLE thread_map (
    discord_thread_id   INTEGER PRIMARY KEY,
    forum_channel_id    INTEGER NOT NULL,
    guild_id            INTEGER NOT NULL,
    thread_title        TEXT    NOT NULL,
    muse_session_id     TEXT    NOT NULL UNIQUE,   -- UUID v4。Bot が作る
    status              TEXT    NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'archived')),
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL,
    -- 版 7 で追加 (#78)
    origin              TEXT    NOT NULL DEFAULT 'discord'   -- 'muse': アプリで作ったサイドチャット
                        CHECK (origin IN ('discord', 'muse')),
    deleted_at          TEXT,   -- Discord でスレッドが削除された時刻
    unsynced_at         TEXT    -- アプリのサイドチャットの同期をやめた時刻 (同期中は NULL)
);

-- Discord → Muse。message_id で冪等にする
CREATE TABLE inbound_messages (
    discord_message_id  INTEGER PRIMARY KEY,
    discord_thread_id   INTEGER NOT NULL REFERENCES thread_map(discord_thread_id),
    state               TEXT    NOT NULL
                        CHECK (state IN ('pending', 'sending', 'sent', 'failed', 'unknown')),
    attempts            INTEGER NOT NULL DEFAULT 0,
    muse_message_id     TEXT,          -- 受理の確認にあった ID。Muse 側でのエコー判定に使う
    last_error          TEXT,
    received_at         TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL
);
CREATE INDEX inbound_messages_state ON inbound_messages(state);

-- Muse → Discord。サイドチャット・話者・Muse のメッセージ ID の組で冪等にする
CREATE TABLE outbound_messages (
    muse_message_id     TEXT    PRIMARY KEY,  -- 保存用の鍵。衝突時には受信した ID と異なる
    muse_session_id     TEXT    NOT NULL REFERENCES thread_map(muse_session_id),
    state               TEXT    NOT NULL
                        CHECK (state IN ('pending', 'posted', 'failed')),
    attempts            INTEGER NOT NULL DEFAULT 0,
    body                TEXT,          -- 投稿するまでの本文。posted になったら NULL にする
    discord_message_ids TEXT,          -- 2000 字で分割して投稿した ID の JSON 配列
    last_error          TEXT,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL,
    text_sha256         TEXT,          -- 版 2 で追加。いま Discord に出ている本文の SHA-256
    event_key           TEXT           -- 版 8 で追加。別の鍵を割り当てたときだけ話者と受信 ID を残す
);
CREATE INDEX outbound_messages_state ON outbound_messages(state);
CREATE UNIQUE INDEX outbound_messages_event ON outbound_messages(muse_session_id, event_key)
    WHERE event_key IS NOT NULL;

-- 版 3 で追加。使われない購読の見回り (9.4) と has_sent_inbound が、スレッドごとに引く列
CREATE INDEX inbound_messages_thread_updated ON inbound_messages(discord_thread_id, updated_at);
CREATE INDEX inbound_messages_thread_state ON inbound_messages(discord_thread_id, state);
CREATE INDEX outbound_messages_session_updated ON outbound_messages(muse_session_id, updated_at);

-- 版 4 で追加。起動時の読み直し (10 章) が読み残したスレッドの、読み始めるカーソル (#48)
CREATE TABLE backfill_unread (
    discord_thread_id   INTEGER PRIMARY KEY,   -- 外部キーは張らない (対応ができる前のスレッドもあるため)
    after_message_id    INTEGER NOT NULL,      -- この ID より後の投稿を読む。0 は「その時間内のすべて」
    recorded_at         TEXT    NOT NULL       -- 最後に読み残した時刻
);

-- 版 5 で追加。実行をまたいで持つ小さな値 (反映したアバターのハッシュなど、#65)
CREATE TABLE bridge_state (
    key                 TEXT    PRIMARY KEY,
    value               TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL
);

-- 版 6 で追加。起動時に「返答を取りこぼしたかもしれない」と ⚠️ を付けた投稿 (10 章、#64)
CREATE TABLE missing_reply_warnings (
    discord_message_id  INTEGER PRIMARY KEY
                        REFERENCES inbound_messages(discord_message_id),
    warned_at           TEXT    NOT NULL
);
```

版 2 は `ALTER TABLE outbound_messages ADD COLUMN text_sha256 TEXT` だけを行う。
`posted` にするときに本文のハッシュを残し、訂正 (9.2 の 7) を当てたら新しい本文のハッシュに
置き換える。本文そのものは残さない。版 1 から上げた行は `NULL` のまま。

版 3 は上の 3 つの索引を `CREATE INDEX IF NOT EXISTS` で足すだけで、行は変えない。見回りは 10 分おきに
イベントループの中で同期的に走り、スレッドごとに「最後の動き」(`MAX(updated_at)`) と「`sent` か
`unknown` が 1 件でもあるか」を引く。索引が無いと表を全件なめるので、行が増えるほど Gateway の
heartbeat を遅らせる。3 つとも、それぞれの問い合わせを索引だけで答えられる (`EXPLAIN QUERY PLAN` が
`USING COVERING INDEX` になることをテストで確かめている)。他の変更が先に版 3 を使ったら、この版を繰り下げる。

版 4 は表を足すだけで、行は変えない。`thread_map` に列を足さず別の表にしたのは、対応のないスレッド
(最初の投稿より前に読み残した) も覚えたいことと、読み切れば行ごと消せる一時的な状態だからである。
`record_backfill_unread` は、すでにある行は小さい方のカーソルを残して時刻だけ新しくする。
`backfill_cursors(max_age)` は `recorded_at` が `BRIDGE_BACKFILL_MAX_AGE_HOURS` より古い行を消してから、
`last_inbound_ids()` に行のカーソルを重ねて返す。

版 5 は表を 1 つ足す文だけで、行は変えない。キーと値の表にしたのは、反映済みの印のような小さな値を
足すたびに版を上げずに済むようにするため。今のキーは `bot_avatar_sha256` (値は
`<Bot のユーザー ID>:<画像の SHA-256>`) と `webhook_avatar_sha256` (`<Webhook の ID>:<画像の SHA-256>`)。
状態のファイルを別に置かなかったのは、DB がすでに Bot の書ける場所 (`StateDirectory`、Docker のボリューム) に
あり、書き込みの原子性とバックアップを DB と共にできるから。他の変更が先に版 5 を使ったら、この版を繰り下げる
(文が 1 つなので、番号を変えるだけで済む)。

キー `thread_title_sha256:<スレッドの ID>` には、そのスレッドに最後に付けた名前 (9.2 の 10、#76) の
`text_sha256` を持つ。名前そのものは残さない。同じ表のキーなので、版は上げていない。
削除と同じトランザクションでハッシュを消し、起動時にも削除済み・対応の無いキーを掃除する (#82)。
アーカイブだけなら再開できるので、手で付けた名前を守るためにハッシュを残す。

キー `binding` には、DB を結び付けたフォーラムとインスタンス名を JSON
(`{"forum_channel_id": <ID>, "instance_name": <名前か null>}`) で持つ (#68、10 章の「DB の取り違え」)。
同じ表のキーなので、版は上げていない。

版 6 は表を足すだけで、行は変えない。`inbound_messages` に列を足さず別の表にしたのは、表の列を
位置で書く既存の SQL とテストを変えずに済み、⚠️ を付けた投稿だけが行を持てば足りるからである。
`claim_missing_replies(within)` は、付ける投稿を選ぶのと記録するのを 1 つのトランザクションで行い、
選んだ投稿を返す。

版 7 は `thread_map` に列を 3 つ足すだけで、既存の行は `origin = 'discord'`、ほかは NULL になる (#78、9.5)。
`origin = 'muse'` の対応は、アプリで作ったサイドチャットに Bot がスレッドを作ったもので、`muse_session_id` は
アプリが付けた ID のまま (`adopt_session`)。送信が無くてもサイドチャットはあるので、`subscribable_threads` に
入る (設定がオンのときだけ。オフなら送信があっても入れない。`with_synced`、9.5 の 7)。`BRIDGE_SUBSCRIPTION_IDLE_HOURS` の最後の動きには対応の `updated_at` も数える (同期を始めた・再開した
時刻)。起動時の読み直し (10 章) は、何も記録していない同期のスレッドを、最初の投稿 (Bot のもの、ID は
スレッドと同じ) の後から読む。`deleted_at` は `mark_thread_deleted` が、`unsynced_at` は `unsync_thread` /
`resync_thread` が書く。別の表にせず列にしたのは、対応 1 つに 1 つずつの値で、対応を読むたびに要るから。

版 8 は `outbound_messages` に NULL 可の `event_key` と、NULL でない行だけを対象にした一意索引を
足す (#87)。以前の行は書き換えず、投稿途中の分割 ID や再試行の nonce も維持する。旧版で
`user:` で始まる鍵の本来の話者は復元できないため、従来どおり利用者の投稿として扱い、訂正しない。
**版 7 までの Bot は版 8 の DB を開けない**。旧版に戻す可能性がある場合は、更新前に Bot を停止して
DB をバックアップする。切り戻し時は旧版と一緒にそのバックアップを復元する。更新後の投稿履歴は
バックアップに含まれず、再度届いた投稿は重複するおそれがある。

Discord → Muse の本文はデータベースに保存しない。再送が要るときは Discord から読み直せる。
Muse → Discord の本文は、Muse から読み直す手段がソケットに無いので、投稿し終えるまでだけ `body` に持つ。

**状態の遷移**

- `inbound_messages`: `pending` → `sending` → `sent`。送られていないことが確定した失敗は
  `pending` に戻して再試行し、上限を超えたら `failed`。送ったかどうか分からなければ `unknown`。
  起動時に `sending` のまま残っている行は `unknown` にする (二重送信より取りこぼしを選ぶ)
- `outbound_messages`: `pending` → `posted`。Discord への投稿が恒久的に失敗したら `failed`

## 9. データの流れ

### 9.1 Discord → Muse

1. `on_message` を受ける。次のどれかに当たれば無視する
   - 作者が Bot (`message.author.bot`)、自分自身、または Webhook。判定は自分自身 (`own_message`)、
     Bot (`bot_author`)、Webhook (`webhook_id`) の順に行う。Webhook の投稿も `author.bot` が真なので、
     実機では `webhook_id` の判定より先に `bot_author` で捨てられた (13 章の 15)
   - チャンネルが `discord.Thread` でない、または `thread.parent_id` が設定のフォーラムチャンネルでない
   - システムメッセージ (`message.type` が `default` / `reply` 以外)
   - 本文も添付も空
   - 作者が許可リストに無い (11 章の `BRIDGE_ALLOWED_USER_IDS`・`BRIDGE_ALLOWED_ROLE_IDS`。
     `BRIDGE_ALLOW_EVERYONE=true` なら全員を通す)。Muse はこのホストでシェルを持つので (3.4)、
     フォーラムに書ける人をそのまま通さない。捨てた投稿は INFO で作者の ID と理由
     (`author_not_allowed`) だけをログに出し、本文は出さない
2. `ForumMessage` に変換する: `thread_id`、`thread_title`、`thread_locked`、`message_id`、`author` (表示名と ID)、
   `content`、`attachments` (ファイル名・URL・MIME タイプ・サイズ)、`is_starter`
   (フォーラムの最初の投稿は `message.id == thread.id`)。
   フォーラムの最初の投稿は、スレッドがキャッシュに入る前に届くことがある。そのとき discord.py は
   チャンネルを `PartialMessageable` にするので、1 の判定が「スレッドでない」になったら、
   スレッドを引き直して (`get_channel`、無ければ `fetch_channel`) から判定し直す
3. 対応表を引き、無ければ UUID v4 で `session_id` を作って `thread_map` に入れる
   (`Store.ensure_thread`)。スレッドのタイトルが変わっていれば更新する。
   ロック中は対応を `archived` に保つ。それ以外では、投稿でアーカイブが解けるので `active` に戻す
4. `inbound_messages` に `pending` で `INSERT OR IGNORE` (`Store.accept_inbound`)。
   挿入できなければ処理済みなので終える。`inbound_messages` は `thread_map` を外部キーで参照するので、
   対応表は必ず 3 で先に作る
5. スレッドごとの送信キューに積む。キューはスレッドごとに 1 つのワーカーが順に処理する
   (スレッド内の順序を保ち、スレッド間は並行)
6. ワーカーは対応表から `session_id` を引く。対応表は作らない
7. 添付に画像があれば読み込む (下記)。`sending` にしてソケットへ送る。受理の確認が返れば `sent` にし、
   `muse_message_id` を残す
8. そのサイドチャットの購読が無ければ、購読を始める (新しいサイドチャットは送信の後でないと購読できない)。
   `unknown` で終わったときも、サイドチャットができているかもしれないので購読を始める

**画像** (#14): 添付のうち JPEG / PNG / GIF / WebP で 2 MiB 以下のものを、先頭から 3 件まで候補にし、
読み込めた最初の 1 枚だけを本文と一緒に `image` で送る (3.2 の制約)。候補にするかは `content_type` で決め、
それが無いか `application/octet-stream` なら拡張子で決める。選び方と確かめ方は `discord_io/images.py` が持つ。

- 読み込むのは、7 でワーカーが送る直前 (`DiscordPort.read_attachment`。discord.py の
  `Attachment.read()` と同じく CDN から読む)。添付の URL は期限付きなので、受けたときの URL を
  後で使わない。前回の残りは起動の処理で投稿を読み直すので (10 章)、そのときの新しい URL を使う
- 読み込みは行を `sending` にする前に行う。停止で読み込みが打ち切られても、行は `pending` のまま
  次の起動で送られる。読み込みの間に停止が始まっていたら、送らずに `pending` のまま戻る。
  ここで送り始めると、停止の猶予で取り消されて `sending` のまま残り、届いていないのに次の起動で
  `unknown` と ⚠️ になりうるため。送信の再試行では、読んだ画像をそのまま使い、読み直さない
- 送る形式は、読んだバイト列のマジックナンバーで決める。申告と違っても 4 形式のどれかなら、その形式で
  送る (申告のまま送ると、サービスがメッセージごと拒否しうる)
- 読み込みの失敗 (Discord のエラー、30 秒の時間切れ) と、マジックナンバーが 4 形式のどれでもないとき、
  2 MiB を超えていたときは、WARNING を出して次の候補を試す。どれもだめなら、画像を付けずに本文だけで
  送る。投稿は失敗にしない。ログには URL を出さない (URL には、ファイルを読める署名が入っている)
- 読み込みは discord.py の `get_from_cdn` で本文を全部読む。読みながら 2 MiB で打ち切ることはしない。
  `get_from_cdn` には上限が無く、その下のセッションは discord.py の内部にあって使えない。別の
  aiohttp のセッションを持つと、プロキシの設定を写し、Bot と一緒に閉じる手間が増える。読むのは
  Discord が 2 MiB 以下と言う添付だけで、読んだ後にも大きさを確かめる
- 画像を付けた送信を Muse が拒否したら (`MuseRejected`)、拒否は送られていないことが確かなので、
  WARNING を出して画像を外し、本文だけで 1 回だけ送り直す。それも拒否されたら `failed` にして ⚠️ を付ける
- 画像を付けると 1 リクエストは base64 で 2.7 MiB ほどになる (サービスの上限は 4 MiB)。クライアントの
  書き込みの時間切れ (`write_timeout_s`、10 秒) は、同じマシンのソケットへの書き込みには十分なので、
  設定にはしない。時間切れになっても、送られていない (`MuseNotSent`) として再試行される
  (最後の改行だけが残ったときは `unknown`)
- 1 枚に選ばれなかった添付も含め、すべての添付は今までどおり本文の「添付:」に並べる (9.3)
- 実機 (2026-12-16) では、JPEG 1 枚を付けた投稿が画像付きで送られ、Muse 側の `message.user` 行に
  送ったバイト数と同じ `bytes_len` の画像として入った。Muse の返答は画像の中身に触れていた (13 章の 13)

ワーカーは、キューが空になったら終わり、次の投稿で作り直す。停止の後に届いた投稿は記録しない。
discord.py は `on_ready` より前にも投稿を届ける。起動の処理 (10 章) より前に受けた投稿は、3 と 4 で
記録するだけで送らず、起動の処理が古い順に積む。先に送ると、送信中の行を起動の処理が中断された
送信と取り違えて `unknown` にしてしまい、前回の残りより新しい投稿が先に送られもする。

`on_thread_create` は使わない。フォーラムの最初の投稿も `on_message` で届くので、
対応表の作成は 3 で一か所にまとめる。スレッドのアーカイブと削除は 9.4 で扱う。

### 9.2 Muse → Discord

1. 購読マネージャは、`status = 'active'` の対応ごとに購読を 1 本持つ。起動時に
   `Store.subscribable_threads` の全件 (`sent` か `unknown` の送信が 1 件以上あり、
   動きが止まってから `BRIDGE_SUBSCRIPTION_IDLE_HOURS` を過ぎていない対応) を開き、
   9.1 の 8 で新しいものを足す。対応表は送信の前に作るので、Muse がまだ知らないサイドチャットの
   対応もありうる。それを購読すると失敗し続けるので開かない。購読を始める時点で対応が
   `active` でなければ (アーカイブの後に送信が終わったときなど) 開かない
2. 購読が終わったら (サービスの再接続、ソケットのエラー)、指数バックオフ (1 秒から 60 秒、ゆらぎ付き) で張り直す。
   開いてから 60 秒以上続いた購読が終わったときは、バックオフを最初の 1 秒に戻す。
   張り直すたびに `ReplyAssembler` を新しく作る。張り直しで過去の返答は再生されない (#64) ので、
   購読が切れていた間に書かれた返答は失われる (同じ返答がもう一度届いたときは 4 で捨てる)。
   ただし、送信がすべて `unknown` のサイドチャットは、Muse 側に無いことがある。その購読を
   サービスが 5 回断り、しかも最初に断られてから 10 分以上たち (`Timing.subscribe_give_up_min_s`)、
   このプロセスで一度も開けていなければ、WARNING を 1 回出してあきらめる。時間の下限は、サービスが
   Muse のクラウド側の障害にも同じ `Muse chat subscription failed` を返し、バックオフ 5 回は
   7.5〜15 秒ほどで終わるため (最初の送信が 502/504 で `unknown` になった後の障害で、返答を取りこぼさない)。
   一度開けたときは、断られた回数と時間の起点を戻す。
   次にそのスレッドの投稿を送れたら (9.1 の 8)、また始める。
   「断った」と数えるのは、サービスにつながり、`ready` の前に汎用のエラー
   (`Muse chat subscription failed`。存在しないサイドチャットへの答え) が返ったとき
   (`MuseSubscriptionError.refused`) だけ。接続できない、`ready` が来ない、
   `not connected to the Muse` など、サービス側の不調は数えず、数をリセットもしない。
   最初の送信の最中にサービスが再起動したり Muse との接続が切れたりすると、送信は `unknown` でも
   Muse には届いていることがあり、不調を数えてあきらめると、その返答を取りこぼすため。
   Muse が受理を確認した (`sent` の) 送信があるサイドチャットと、一度開けた購読はあきらめない
3. 受けたイベントを `muse/events.py` に通し、**確定した返答** (`role` が無いか `assistant` で、
   `delta.message_done` か `message.assistant` を受けたもの) を取り出す。`message.user` は 9 の条件で扱う。
   `ReplyAssembler` は話者とメッセージ ID の組で進捗を管理する。利用者の投稿と返答が同じ ID でも、
   初回の返答を訂正とみなしたり、入力中の返答を利用者の投稿で消したりしない (#87)
4. `Store.accept_outbound` が、同じサイドチャット・話者・受信 ID の行を探し、無ければ本文と
   一緒に `pending` で保存する。照会から記録までを 1 回の書き込みトランザクションで行う (#87)。
   - 通常の保存鍵は返答なら受信 ID、利用者の投稿なら `user:<受信 ID>`。その鍵が既に別の投稿に
     使われているとき、または返答 ID 自体が `user:` で始まるときは、別の鍵 (UUID、利用者なら
     `user:<UUID>`) を割り当て、`event_key` に `assistant:<受信 ID>` または `user:<受信 ID>` を記録する。
     実機での ID の重複は未確認。合成イベントで検証した
   - 再配信と訂正は `Store.find_outbound` が同じセッションに限って照会する。通常の鍵で探すのは
     `event_key` が NULL の行だけ。別の鍵を割り当てた行は `event_key` で探すため、その UUID と
     同じ文字列の ID が届いても混同しない。記録の更新は保存鍵を使う
   - 既にある行は状態によらず捨てる。`pending` の行はワーカーが投稿中かもしれないため、再開は
     起動時 (`Store.pending_outbound`) とワーカー自身の再試行に限る
5. 本文を 2000 字以内に分割してスレッドへ投稿し、`posted` にする。分割した 1 通を投稿するたびに
   その ID を記録する (`Store.record_outbound_chunk`)。途中で止まったら、記録した数の次の 1 通から再開する
   (分割は同じ本文から同じ結果になる)。
   投稿は `allowed_mentions=AllowedMentions.none()` で行い、誰にも通知を飛ばさない。
   `BRIDGE_POST_VIA_WEBHOOK=true` なら、Bot ではなくフォーラムの Webhook から、Muse の名前で投稿する
   (`discord_io/webhook_poster.py` の `WebhookPort`、#19)。Bot が作った `muse-bridge` という名前の
   Webhook を探し、無ければ作って使い回す (名前に `discord` を含む Webhook は Discord が拒む)。
   名前の問い合わせは Webhook を探すのと同時に行い、Webhook を探すのを待たせない。
   `thread=` で対象のスレッドを、`wait=True` で投稿の ID を受け取る。名前は `muse_name` (3.2) で、
   最初の `on_ready` と、その後は 1 時間たった後の投稿で聞き直す。聞けない (5 秒で時間切れ) ときは
   前の名前を、まだ無ければ `Muse` を使う。Discord が拒む名前 (`discord`・`clyde` を含む、
   `everyone`・`here`、80 字を超える分) も `Muse` にする (超える分は切る)。
   Webhook が消されていたら (Unknown Webhook) 作り直して再試行する。
   `WebhookPort` が Bot に任せるのは、読み直し・リアクション・「入力中」・添付の読み込み
   (`BOT_SAFE_METHODS`) だけにする。Bot は Webhook の投稿を編集・削除できないので、
   `DiscordPort` に操作を足したら `WebhookPort` にも書くか、Bot に任せてよいと明示する
   (足し忘れはテストが落とす)。
   訂正の編集と削除 (7) は Webhook から行う (`thread=` 付き、編集は `AllowedMentions.none()`)。
   Webhook が作っていないメッセージ (Webhook を使う設定にする前に Bot が投稿した返答) には、
   Webhook は 404 (10008) を返すので、そのときは Bot から編集・削除し直す。
   「消された」とみなすのは Bot も見つけられなかったときだけにする
   (Webhook の 404 だけで決めると、直していないのにハッシュが進む)。
   Webhook が消されていたら (10015) 一時的な失敗として作り直す。
   消された Webhook が投稿した返答は、作り直した Webhook でも Bot でも編集できず、
   恒久的な失敗になる。
   Webhook で投稿すると、Bot が出した「入力中」(#15) は返答では消えず、10 秒ほど残ることがある。
   実機 (2026-12-16) では、起動時に Webhook を作り、返答は Muse の名前で、人の入力 (9) は
   「Muse アプリ」の名前で、どれも二重にならずに 1 回ずつ投稿された (13 章の 15)
6. サイドチャットごとに投稿は直列に行う (購読 1 本につきワーカー 1 つ)。購読の読み取りは
   投稿を待たない。3 と 4 だけを行って投稿はワーカーのキューに渡すので、Discord が遅くても
   読み取りは止まらない (サービスは、10 秒読まない購読者を切る)
7. 返した返答の後に、同じ ID の `message.assistant` 行が別の本文で届いたら、訂正として
   Discord のメッセージを編集する (#16)。訂正とみなすのは、同じ購読の中で、準備ができた行
   (`display_text_ready` が `false` でない) の整えた本文が空でなく、最後に返した本文と違うときだけ。
   比べるときは空白をそろえる (連続した空白と行頭・行末の空白、続いた空行。`comparable_text`)。
   空白だけの違いで毎回編集が走らないようにするため。`delta.message_done` など行以外は訂正にしない
   - 編集は `BRIDGE_EDIT_CORRECTIONS=true` のときだけ行う (既定は `false`)。13 章の 9 を実機で
     確かめるまでは、訂正を見つけたことを INFO で記録する (ID だけで本文は出さない) だけにして、
     どれくらい起きるかを数える。編集を当てたときも INFO で記録する。2026-12-16 の時点で、
     Muse が自発的に返答を訂正した例は未確認。疑似訂正で Webhook の編集を確認した (13 章の 9、#79)
   - 編集はその返答と同じワーカーのキューに積む。投稿の途中 (分割の一部だけ出ている場合も含む)
     なら、投稿を終えてから編集する。`posted` でない返答と、`text_sha256` が新しい本文と同じ返答は触らない。
     同じ訂正が 2 度届いても、ハッシュが同じなので二度は当てない。
     保存行のセッションが訂正のものと異なる場合や、利用者投稿用の `user:` で始まる鍵の場合は
     WARNING を記録し、Discord の投稿にも DB の記録にも触れない (#87)
   - 新しい本文を分割し直し、i 番目は既存のメッセージを編集する。増えた分は投稿し、余った分は
     後ろから削除する (空にして残すと、スレッドに中身の無いメッセージが残るため)。増えた分の
     nonce はセッション・保存鍵・古いハッシュ・新しいハッシュ・番号の JSON 配列から作る。
     BLAKE2b の `person` に `reply-edit` を指定し、初回の投稿と区別する
   - 編集でも `AllowedMentions.none()` を使う。404 (モデレーターが消した) のメッセージは飛ばし、
     投稿し直さない。一時的な失敗は投稿と同じ回数までやり直し、恒久的な失敗ではあきらめる
   - ID は進むたびに `discord_message_ids` に記録し、ハッシュは最後にだけ更新する。ただし
     `ReplyAssembler` は、編集を当てる前に「最後に返した本文」を訂正の本文に進める。そのため、
     途中で止まった訂正 (失敗であきらめた、停止で中断した) は、同じ購読の中で同じ本文がもう一度
     届いても当て直さない。続きから進むのは、別の本文の訂正が届いたときだけ
   - 購読が切れている間に届いた訂正は拾えない。張り直しても過去の行は再生されない (#64)
   - 訂正で分割の数が増えたとき、増えた分はスレッドの末尾、つまりその後の会話より下に投稿される。
     Discord では既存のメッセージの間に差し込めないので避けられない
   - 編集は投稿と同じワーカーで直列に行う。一時的な失敗のやり直し (最大 5 回、待ちは最長 30 秒) の
     間、同じサイドチャットの新しい返答の投稿は待たされる
8. Muse が返答を作っている間、スレッドに「入力中」を出す (`typing_indicator.py`、#15)。
   受けたイベントはすべて `TypingIndicator.observe` に通し、サイドチャットごとに作業中かを決める。
   - 始まり: `agent.status` の `activity_code` が `idle`・`online`・空・終わりの状態以外
     (`working`・`thinking`・`researching` など。知らないコードも作業中とみなす。上流の SDK と同じ)、
     `task.status` の `status` が `idle`・空・終わりの状態以外 (`running` など)、
     返答のストリーミング (`delta.message_start` / `delta.text_append`、`role` が無いか `assistant`)。
     ただし、始めてよいのは、そのサイドチャットへの送信が `sent` か `unknown` になってから、
     または返答が確定してから 5 分以内だけ。購読を開いたとき (起動時など) に届く状態のスナップショットの
     古い作業中の状態で、
     多くのスレッドに入力中が出るのを防ぐ。すでに入力中のサイドチャットは、5 分を過ぎても作業中の
     イベントが来る限り続ける
   - 終わり: `agent.status` が `idle` / `online`、`task.status` が終わりの状態
     (`completed`・`failed`・`errored`・`cancelled`・`canceled`)、新しい返答の確定 (3 で取り出したとき。
     7 の訂正では止めない。訂正は前の返答の直しで、Muse の今の作業とは関係しないため)、
     購読の終わり (張り直しの前と、アーカイブ・削除・使われない購読で閉じたとき)、Bridge の停止、
     最後の「始まり」のイベントから 120 秒。購読を閉じた直後に同じサイドチャットの購読が張り直された
     (アーカイブが解かれた) ときは、閉じた方は入力中を止めない
   - 作業中は、すぐに 1 回、その後 8 秒ごとに `DiscordPort.typing(thread_id)` を呼ぶ
     (Discord は 1 回で約 10 秒出す)。同じ作業中のイベントが続いても回数は増えない。
     Bot が投稿すると、Discord が入力中を消す
   - 出し直しはサイドチャットごとのタスクで行い、`observe` は待たない。Discord が詰まっても
     購読の読み取りと返答の投稿は止まらない
   - 失敗は DEBUG に出して次の出し直しに任せる。恒久的な失敗 (403 など) のときは、そのサイドチャットで
     「終わり」を受けるまで Discord に聞き直さない。ログに本文は出さない (`thread_id`・`session_id`・理由だけ)
   - 送信や返答から 5 分以内に購読が張り直され、古い作業中の状態がスナップショットで届くと (13 章の 3)、
     最長 120 秒、余計に入力中が出る
9. `BRIDGE_RELAY_MUSE_USER_MESSAGES=true` のときだけ、Muse アプリで人が打った `message.user` 行を
   スレッドへ投稿する (#17。既定は `false`。2026-12-16 に実機で確かめた。13 章の 11)。ループと二重投稿を
   防ぐため、次のどれかに当たる行は自分の送信のエコーとみなして投稿しない (DEBUG で記録する)。
   実機では、自分の送信の `message.user` 行は送信の確認の約 50 ms 後に届き、エコーとして捨てられた。
   人の入力を投稿したメッセージも、Discord 側で Bot 自身の投稿 (`own_message`) として捨てられ、
   Muse へ送り返されなかった
   - `message_id` が、受理の確認で得た `inbound_messages.muse_message_id` と同じ
   - 整えた本文 (`comparable_text`) が、そのサイドチャットへ最近送った本文 (メモリ上に 64 件) と同じ。
     確認の ID と行の ID が食い違う場合の保険
   - 本文が Bot の送信の書き出し (`[Discord] スレッド「`。`format_for_muse` の先頭行) で始まる。
     再起動の後や、確認の ID と行の ID が食い違ったときにも効く (メモリにも DB にも頼らない。
     実機では、Bot の送信の `message.user` 行はこの書き出しで始まり、ID は確認の ID と同じだった。13 章の 11)
     比べる前に、BOM・ゼロ幅の文字を落とし、NBSP や全角などの空白を半角の空白にし、Markdown の
     バックスラッシュのエスケープ (`\[Discord\]`) を外す (Muse が本文を書き換えても効くように。#57)。
     また、1 行目に `(thread_id: <数字>, message_id: <数字>)` があれば、位置に依らずエコーとみなす。
     人の入力が似た形でも捨てる (安全側)
   - そのサイドチャットに、Muse の ID が分からない送信がある。`sending` のもの、と、直近 10 分に
     変わった `unknown` / 確認に ID が無かった `sent` のもの。区別できないので投稿しない。
     止めたときは、サイドチャットごとに 1 回だけ INFO で記録する (ID だけ)
   - Webhook 投稿 (`BRIDGE_POST_VIA_WEBHOOK`) のときは、`DiscordPort.post(..., username="Muse アプリ")` で
     Muse の名前ではなくこの名前で投稿する (Bot 自身のポートは無視する)
   - 投稿は、Muse の返答と同じスレッドごとのワーカーに積む (届いた順)。引用と見出し
     (`format_muse_user_message`) で出どころを示し、メンションは付けない
   - 重複排除と再起動後の再投稿には `user:` で始まる保存鍵を使う (9.2 の 4)。
     `pending` の拾い直しや分割投稿の再開も返答と同じ仕組みを使う。
     返答の訂正 (9.2 の 7) は `user:` の行を対象にしない

10. `BRIDGE_SYNC_THREAD_TITLE=true` のときだけ、スレッドの名前を、Muse が付けたサイドチャットの名前に
    合わせる (#76。既定は `false`。人が付けた名前を上書きするため)。サイドチャットの名前を Bot から付ける
    手段はソケットにも SDK にも無いので、逆向きに合わせる (Issue の方向 3)
    - 名前は、購読に届く `sessions.updated` の `payload.session.title` から読む
      (`muse/events.py` の `session_title`)。`payload.session.session_id` が購読しているサイドチャットで、
      イベントが別のチャットを名指ししていないものだけ。`payload.change` の値には依らない。
      制御文字を除き、改行を含む空白の続きを 1 つの空白にし、前後を詰めて 100 文字 (Discord の
      スレッド名の上限) で切る。読むのは先頭の 1000 文字だけ。
      長さは Unicode コードポイントで数える。Discord API で絵文字を含む 100 文字の作成 (UTF-16 で
      101 単位) と改名 (同 181 単位) が通り、101 文字の改名は 400 (`BASE_TYPE_MAX_LENGTH`) で
      拒否された (2026-12-16、#82)
    - 実機では、名前は `"<絵文字> <名前>"` の形で、`change: "activity"` で届いた。先頭の絵文字は Muse の
      今の状態を示し、作業につれて変わりうる。そこで先頭に続く絵文字と、その後の空白を外し、残りだけを
      名前として比べ、付ける。絵文字だけの名前と空の名前は無視する
    - 絵文字は、キーキャップ (`1️⃣`・`#️⃣`。`0-9#*` + 任意の VS16 + U+20E3)、地域指示子 (国旗の半分)、
      Extended_Pictographic (Unicode の emoji-data の範囲を `muse/events.py` に持つ) のうち絵文字として
      表示されるもの。BMP の外は常に、BMP では既定で絵文字表示のもの (Emoji_Presentation) か VS16 が続く
      もの (`ℹ️`・`‼️`・`⁉️`・`〽️`)。続く肌の色・タグ文字・異体字セレクタと、ZWJ でつないだ絵文字も含める。
      `★`・`㈱`・VS16 の無い `ℹ` のような、文字として使う記号は名前に残す (#82 の指摘。当初は分類 `So` を
      すべて外していた)
    - 同期したアプリのサイドチャット (9.5) のスレッドでは、名前から目印も外して付ける
    - `sessions.updated` はメッセージのたびに (`updated_at`・`unread_count` が変わって) 届くので、
      前回付けた名前と同じなら何もしない。前回の名前は `bridge_state` にハッシュで持ち (8 章)、
      起動し直しても付け直さない。まだ一度も付けていず、名前がスレッドの今の名前 (対応表の
      `thread_title`) と同じなら、変えずに記録だけする
    - 購読の読み取りは待たない。`ThreadTitleSync.offer` は名前を預かるだけで、変更はスレッドごとの
      タスクが行う (6 と同じく、サービスは読まない購読者を切るため)
    - Discord はチャンネル (スレッドも) の名前の変更を 10 分に 2 回ほどに制限する。同じスレッドの変更は
      `Timing.title_rename_interval_s` (10 分) あけ、その間に届いた名前は最新の 1 つだけを残す
      (途中の名前は付けない)。待つ間に前回の名前に戻ったら、何もしない。期限を過ぎた待ち時間の
      記録は 10 分ごとに掃除し、前回のハッシュはメモリにためず DB を引く
    - 変更は `DiscordPort.rename_thread` で行い、`Timing.title_rename_timeout_s` (30 秒) で打ち切る。
      discord.py は 429 を自分で待ち、名前の変更では数分になることがあるため (Bot のアイコンの変更、
      10 章と同じ考え)。Bot が変えるので `WebhookPort` も Bot に任せる (`BOT_SAFE_METHODS`)。
      監査ログの理由は `muse-discord-bridge: BRIDGE_SYNC_THREAD_TITLE`
    - 失敗は 1 回ごとに WARNING を 1 つ出し、転送は止めない。一時的な失敗 (5xx・ネットワーク・429・
      時間切れ) は更新がなければ、間隔をあけて初回を含む合計 3 回まで試す。恒久的な失敗
      (403・404・400) では自動で再試行しない。拒否や上限到達後も `sessions.updated` で名前が届けば
      同じ名前でもまた 1 回目から試す。待機中に同じ名前が届いただけでは回数は変わらない。
      Manage Threads が無いと、更新が続く限り最短 10 分ごとに WARNING が出る。
      ログに名前は出さない (`thread_id` と試した回数だけ)
    - 変える直前に、対応が `active` で、削除されておらず、停止中でないことを確かめる。アーカイブ・ロック・
      削除されたスレッドは変えない。名前は捨て、アーカイブが解けた後の次の `sessions.updated` で付ける
    - 停止時は返答を待つ前に新しい名前の受付を止め、順番待ちの名前を捨てる。通信中の変更は投稿と
      同じ猶予時間内で完了を待ち、成功したらハッシュを残す。停止などで結果が分からなくても、次回
      Discord 側ですでに同じ名前なら編集リクエストを省く。
      検証用スレッドで短時間に 2 回改名した後の変更は 30 秒で時間切れになった。10 分経過後、
      変更開始直後に `ThreadTitleSync.close` を呼ぶと、Discord の名前と記録したハッシュが一致した
      (2026-12-16、#82)
    - Bot が名前を変えると `on_raw_thread_update` が届くが、`active` のままなので何もしない (9.4)
    - 人が手でスレッドの名前を変えても、Muse の名前が次に変わるまでは上書きしない。変わったら上書きする。
      手で付けた名前を守りたいときは、この設定を使わない
    - Bot に Manage Threads (スレッドの管理) が要る。フォーラムのスレッドは人が立てるため

### 9.3 メッセージの書式

Muse へ送る本文 (Muse が読む文脈になる):

```text
[Discord] スレッド「<thread_title>」 (thread_id: <id>, message_id: <id>)
投稿者: <表示名> (<author_id>)

<content>

添付:
- <filename> (<content_type>, <size> bytes): <url>
```

「添付:」には、画像として送った 1 枚も含め、すべての添付を並べる。画像は本文とは別に `image` で送る (9.1)。

スレッドの最初の投稿には、1 行目の後に
「このサイドチャットは Discord のフォーラムスレッドと連携しています。あなたの返答は、そのスレッドへ投稿されます。」
を足す。

Discord へは Muse の返答本文をそのまま投稿する。2000 字を超えたら、段落・行・空白の順に区切りを探して分割する。

### 9.4 スレッドの状態の追従と、使われない購読

スレッドの更新と削除は `on_raw_thread_update` と `on_raw_thread_delete` で受ける。raw の方を使うのは、
アーカイブされたスレッドはキャッシュに無いことが多く、`on_thread_update` が来ないため。どちらも
`guilds` の intent で届く (更新は 2026-12-16 に実機で確かめた。削除はまだ見ていない。13 章の 14)。
設定のフォーラムのスレッド (`parent_id`) だけを扱い、対応表に無い
スレッドは無視する (対応表は 9.1 の 3 と 9.5 でだけ作る)。

| 起きたこと | 対応表 | 購読 | 投稿待ちの返答 |
|---|---|---|---|
| アーカイブ、またはロック | `archived` にする | 閉じる | 投稿を続ける |
| アーカイブ・ロックが解けた | `active` に戻す | 1 の条件に合えば張り直す | — |
| 削除 | `archived` にする | 閉じる | 投稿を試さずに `failed`。まだ送っていない投稿も、Muse へ送らずに `failed` (⚠️ は付けない) |
| アーカイブ中のスレッドに投稿があった (Discord がアーカイブを解く) | `active` に戻す (9.1 の 3) | 送信の後に張り直す (9.1 の 8) | — |

- 実機では、閉じたスレッドへの投稿で、アーカイブの解除 (THREAD_UPDATE) が投稿 (MESSAGE_CREATE) より
  先に届いた。そのため表の 2 行目で購読を張り直し、その後に投稿を送った (購読し直しが送信より前に済む)。
  4 行目は、投稿が先に届いたときの備えになる。張り直した後の返答は、同じサイドチャットの文脈を保っていた
  (13 章の 14)
- モデレーターの投稿でアーカイブは解けてもロックは解けない。投稿の `thread_locked` とスレッド更新の
  `locked` を確認し、ロック中も投稿は Muse へ送るが、購読は開き直さず、名前も変えない (#82)
- 購読を閉じても、既に受け取った返答の投稿は続ける。Discord はアーカイブされたスレッドに
  投稿があるとアーカイブを解くので、その投稿で購読が戻ることがある
- 閉じる時点で Muse がまだ書いている返答 (確定していない返答) は、その購読では受け取れない。
  アーカイブを解くか次の投稿で購読を開き直しても、過去の返答は再生されないので失われる (#64)
- 起動の処理 (10 章) より前に届いたアーカイブの解除では、対応表だけを変えて購読は張らない。
  起動の処理がまとめて張る。先に張ると、起動の処理が投稿し直す返答を購読も拾って、二重に投稿する
- アプリで作ったサイドチャットを同期したスレッド (9.5) は、ロックされていなければ、サイドチャットに次のメッセージが来ると
  対応を `active` に戻して購読を張り直す (Discord の投稿で閉じたスレッドが開くのと同じ扱い)。同期をやめた
  (`unsynced_at` がある) スレッドは、Discord で開いても戻さない。削除したスレッドは二度と戻さない
- 止まっていた間に起きたアーカイブ・ロック・削除は、起動の処理 (10 章) の最初に突き合わせる (#38)。
  削除は `_deleted` に入るので、止まっていた間に削除されたスレッドの返答も、投稿を試さずに `failed` になる

**使われない購読を閉じる**: 最後の動きから `BRIDGE_SUBSCRIPTION_IDLE_HOURS` が過ぎたスレッドの購読を
閉じる。対応が増えても、開いたままの購読が増え続けないようにするための仕組みで、**既定は 0 (閉じない)**。
当初の既定は 168 時間 (7 日) だったが、購読を開き直しても過去の返答は再生されない (#64) ので、
閉じている間に Muse が自分から書いた返答は失われる。購読の数の上限が問題になるまでは閉じない。

- 最後の動きは、そのスレッドの投稿 (`inbound_messages`) と返答 (`outbound_messages`) の
  `updated_at` のうち新しい方 (受けた・送った・投稿した・失敗した時刻)。受けた時刻で数えないのは、
  止まっている間に `pending` で残った投稿を次の起動で送ったとき、送った直後の購読をすぐ閉じないため。
  スキーマは変えない
- 購読マネージャは 10 分おきに `Store.subscribable_threads` を引き直し、入らなくなった購読を閉じる。
  起動時と、アーカイブが解けたときも、動きの無い対応は開かない
- 閉じた購読は、そのスレッドの次の投稿を送ったとき (9.1 の 8) に開き直す
- 引き換え: 購読を閉じた後に Muse が自分から送った返答 (遅れて届いた返答や、Muse が後から
  話しかけたもの) は Discord に届かず、次の投稿で購読を開き直しても再生されない (#64)。
  起動時の ⚠️ (10 章) も付かない (付けるのは Bot が止まっていた間の取りこぼしだけ)

### 9.5 Muse アプリで作ったサイドチャットの同期 (#78)

`BRIDGE_SYNC_MUSE_SIDE_CHATS=true` のときだけ (既定は `false`。アプリの会話を Discord に出すため)、
アプリで作ったサイドチャットのうち、名前に目印 (`BRIDGE_SYNC_SIDE_CHAT_MARKER`、既定は `[discord]`) が
あるものにフォーラムのスレッドを作り、双方向に転送する。決めたことは #78 のコメント (2026-12-16)。

1. **見つける**: `bridge.py` がメインのチャットの購読を 1 本持つ (`_follow_main_chat`)。切れたら
   サイドチャットの購読と同じ間隔で張り直し、停止で閉じる。読むのは `sessions.updated` だけで
   (`muse/events.py` の `side_chat_update`)、`is_primary: true` と `is_thread: false`、名前 (`title`) が
   文字列でないものは捨てる。読み取りは Discord を待たない。生イベントの記録 (`BRIDGE_RECORD_EVENTS_PATH`) にも
   書かない (関係の無いメインのチャットの会話を含むため)
2. **選ぶ**: 名前は `title` から先頭の絵文字を除いたもの (9.2 の 10 と同じ。100 文字では切らない)。
   目印をどこかに含み (大文字小文字を問わない)、`archived` でないものを同期する
3. **始める**: 対応表に無いサイドチャットなら、先にその `session_id` の購読を開き、それからスレッドを作る
   (`DiscordPort.create_thread`)。実機では、見つけるきっかけのメッセージへの返答が購読の約 1 秒後に
   届いたので、作り終えるまで待たない。購読はスレッドの ID が決まるまでイベントを読まずに待ち
   (イベントはソケットに残る)、決まってから読む。スレッドを作ったら、対応表に `origin = 'muse'` で入れる
   (`adopt_session`、8 章の版 7)
   - スレッドの名前は、名前から目印をすべて除き、空白を整えて 100 文字で切ったもの。何も残らなければ
     「Muse のサイドチャット」
   - 最初の投稿は、アプリのサイドチャットから同期したこと、それより前の会話は写せないこと (履歴を取る手段が
     無い。#64)、目印を外すと同期をやめること、`session.snippet` (制御文字を除き 300 文字まで) の引用。
     メンションは付けない (`AllowedMentions.none()`)。Bot が投稿するので、Discord → Muse には戻らない
     (`own_message`。Webhook のときもスレッドは Bot が作る。`BOT_SAFE_METHODS`)
   - 重複を防ぐ: スレッドを作っている間のサイドチャットは `_adopting` に入れ、続けて届いた
     `sessions.updated` では何もしない。作った後は対応表で分かる。再起動しても対応表が残るので、
     もう一度は作らない (起動時に購読を張る)
   - 作れなかったら WARNING を出し、購読を閉じる。やり直しはその場ではせず、そのサイドチャットの
     次の更新で、`Timing.side_chat_retry_s` (60 秒) を過ぎていれば試す。Discord のスレッド作成には
     nonce が無いので、答えを失った作成をやり直すとスレッドが 2 つになりうるため。失敗の記録は、待ちが
     過ぎたものから捨てる
   - 作成は `Timing.side_chat_create_timeout_s` (30 秒) で打ち切る。打ち切ったときは「作られたかもしれない」
     と別の WARNING を出し、ほかの失敗と同じく 60 秒はやり直さない。作れたのに対応表に入れられなかった
     ときも、スレッドの ID を付けた別の WARNING を出す
   - 作っている間に目印が外れた (またはアーカイブされた) 更新が届いたら、それを覚えておき、対応表に
     入れた直後に同期をやめる (5 と同じ。購読は閉じ、何も投稿しない)
   - 停止は、作っている途中のスレッドを送信・投稿と同じ猶予まで待つ (切ると、スレッドだけができて
     対応が残らず、次の起動でもう 1 つ作る)
4. **転送**: 対応表の 1 行なので、Discord → Muse はふだんどおり (許可リストも同じ)。Muse → Discord では、
   アプリで人が打ったメッセージ (`message.user`) を `BRIDGE_RELAY_MUSE_USER_MESSAGES` に関係なく投稿する
   (9.2 の 9 のエコーよけはそのまま。送った本文も覚える)
5. **やめる・戻す**: 同期した対応 (`origin = 'muse'`) だけが目印に従う。Discord から始めたスレッドは、
   サイドチャットの名前に関係なく 9.4 のまま
   - 目印の有無は、メインのチャットの購読と、同期したサイドチャット自身の購読の両方に届く
     `sessions.updated` で見る。2 本のソケットのどちらが先に読まれるか決まらないので、サイドチャット自身の
     購読も、イベントを使う前に `sessions.updated` を同じ処理にかける。どちらかで最後に見た名前に目印が
     無ければ、そのイベントからは何も投稿せず、購読を終える (`_marked`)。購読を開いたときに届く状態の
     スナップショットに `sessions.updated` があれば、同じに扱う
   - 目印が外れたか、アプリでアーカイブされたら、対応を `archived` にして `unsynced_at` を記録し
     (`unsync_thread`)、購読を閉じる。その後のスレッドへの投稿は Muse へ送らず、`failed` にして ⚠️ を付ける。
     Discord でスレッドを開いても戻さない
   - 目印が戻ったら (`archived` でなく)、`active` に戻して `unsynced_at` を消し (`resync_thread`)、購読を張る。
     アーカイブだけなら戻すが、ロック中は戻さない。削除したスレッド
     (`deleted_at`) は戻さない
   - 対応が `active` で購読が止まっている (使われない購読を閉じた、あきらめた) ときも、更新が届けば張り直す
6. **スレッドの名前 (#76)**: `BRIDGE_SYNC_THREAD_TITLE=true` のとき、同期したスレッドにも 9.2 の 10 を使い、
   名前から目印を外して付ける。目印の無い名前は付けない (同期をやめる名前を Discord に出さない)。
   作った時点でスレッドの名前はその名前なので、最初の更新では変えない
7. **設定を切ったとき**: `BRIDGE_SYNC_MUSE_SIDE_CHATS=false` なら、`origin = 'muse'` の対応はどれも
   購読しない (起動時・アーカイブの解除・使われない購読の開き直し・送信の後。`subscribable_threads` の
   `with_synced`)。目印が外れたことを知る手段 (メインのチャットの購読) が無いため。スレッドへの投稿は
   送らず、`failed` にして ⚠️ を付ける。前の実行から `pending` で残った投稿も、送る直前に同じにする
8. **ログ**: ID (`session_id`・`thread_id`) と理由だけを出す。名前・抜粋・本文は出さない

## 10. 非機能要件

**冪等性**: Discord 側は `inbound_messages` の主キー (message_id)、Muse 側はサイドチャット・話者・
受信 ID の組 (9.2 の 4) で二重処理を防ぐ。どちらも「先に行を作ってから処理する」。

**無限ループ防止**: 二重にかける。

- Discord 側: Bot・自分自身・Webhook の投稿は転送しない。Bot が自分で投稿した返答は `own_message` で捨てる。
  Webhook で返答を投稿するとき (9.2 の 5) は、Webhook の投稿も `author.bot` が真なので、`webhook_id` の
  判定より先に `bot_author` で捨てる (実機で確かめた。13 章の 15)。`webhook_id` の判定は、その保険として残す
- Muse 側: 転送するのは `role = assistant` の返答だけ。Bot が送ったメッセージは `message.user` として
  戻ってくる (実機では送信の確認の約 50 ms 後。13 章の 11) が、転送しない。人の入力を転送する設定
  (9.2 の 9) でも、エコーとして捨てる

**リトライ**

| 失敗 | 送られたか | 扱い |
|---|---|---|
| ソケットにつながらない (サービス停止、ファイル無し) | いいえ | バックオフして再試行 |
| `"not connected to the Muse"`、`"…it was not sent"` | いいえ | バックオフして再試行 |
| `{"ok": false, "status": 5xx}` | いいえ | バックオフして再試行 |
| `{"ok": false, "status": 4xx}`、入力の検証エラー | いいえ | 再試行せず `failed` |
| 送った後、確認が来ないまま時間切れ・切断 | 分からない | 再試行せず `unknown` |

再試行は既定で 5 回まで (1 秒から 30 秒の指数バックオフ)。`failed` と `unknown` になったら、
元の Discord メッセージに ⚠️ のリアクションを付けて利用者に知らせる。
送信を始めた後に MuseError 以外の例外が起きたときと、停止で取り消したときは、行を `sending` のまま
残して再試行しない。次の起動で `unknown` になる。送信に外側から時間切れを掛けず、クライアントの
時間切れ (`MUSE_ACK_TIMEOUT_S`) に任せる。外側で取り消すと、送られたかどうかが分からなくなる。

**DB の取り違え** (#68): DB を開いたら、Discord につなぐ前に、DB を今の設定のフォーラム
(`DISCORD_FORUM_CHANNEL_ID`) とインスタンス名 (`BRIDGE_INSTANCE_NAME`、無ければ無し) に結び付ける
(`Store.bind`、記録は 8 章の `bridge_state` の `binding`)。

- 記録が無ければ (新しい DB と、#68 より前の版が作った DB)、今の設定を記録して進む。#68 より前の DB を
  `thread_map` の `forum_channel_id` と突き合わせることはしない。前にフォーラムを変えた DB でも、
  更新の後の最初の起動を止めないため
- 記録と設定のどちらかが違えば、記録を残したまま、記録と設定の値と直し方 (ブリッジごとに
  `BRIDGE_DB_PATH` を分ける、意図した変更なら `BRIDGE_REBIND_FORUM=true` で 1 回起動する) を
  ERROR のログに出し、終了コード 2 で止まる。名前の無いブリッジにあとから名前を付けたときも違いとみなす。
  同じ DB を共有した 2 つのブリッジと、取り違えたまま動くブリッジとを、確かめる手段が無いため
- `BRIDGE_REBIND_FORUM=true` なら、違う記録を今の設定で書き換え、前の記録を WARNING のログに出して進む。
  対応表などの行は消さない。前のフォーラムのスレッドの対応も残り、Bot がそのスレッドを見られる限り
  購読も続く。主な用途は、動いているブリッジにあとから `BRIDGE_INSTANCE_NAME` を付けるときと、
  フォーラムを作り直してスレッドを持ち越さないとき。前の対応を持ち越したくなければ、新しい
  `BRIDGE_DB_PATH` で始める。設定に残したまま起動すると、書き換えるものが無くても毎回 WARNING を出す
- 読み出しと書き込みは 1 つのトランザクションで行う。新しい DB を 2 つのブリッジが同時に開いても、
  両方が「記録が無い」と見て進むことはない

起動時は、Discord の準備ができた最初の `on_ready` で 1 回だけ、次を行う
(再接続で `on_ready` がまた来ても、やり直さない)。

1. `sending` のまま残った行を `unknown` にし (`Store.recover_interrupted`)、元の投稿に ⚠️ を付ける。
   続けて、止まっていた間に返答を取りこぼしたかもしれない投稿にも ⚠️ を付ける
   (`Store.claim_missing_replies`、#64)。購読を開き直しても過去の返答は再生されないので、そのままでは
   利用者が気づけない。決まりは次のとおりで、購読を開く前に調べる
   - `active` のスレッドごとに、最後に `sent` になった投稿だけを見る (続けて送った投稿のすべてには付けない)
   - それが 24 時間以内 (`MISSING_REPLY_WINDOW`) に `sent` になり、その時刻 (`updated_at`) より後に、
     同じサイドチャットの返答が `outbound_messages` に 1 件も無い (Muse アプリで人が打った
     `user:` の行は返答に数えない)
   - `unknown` と `failed` は、そうなったときに ⚠️ を付けているので見ない
   - 付けた投稿は `missing_reply_warnings` (8 章) に記録し、次の起動では付けない。記録はリアクションの
     前に取るので、付けるのに失敗しても (best effort) やり直さない
   - 「取りこぼした可能性」で、確かではない。Muse がもともと返事をしなかった投稿にも付き、起動の直後に
     返答が届いても外さない。止まる前に返答が確定して `outbound_messages` に入っていれば (投稿が済んで
     いなくても) 付かない
2. `inbound_messages` の `pending` の行を、message_id の古い順に送信キューに積む。この起動の後、
   起動の処理より前に受けた投稿 (9.1) は手元の内容で送る。前回の残りは Discord から読み直す。
   読み直した投稿は、`on_message` と同じ判定 (9.1 の 1。許可リストを含む) に通す。REST で読んだ作者は
   ロールを持たない `User` なので、ロールで決まるときだけメンバーを引く (`get_member`、無ければ
   `fetch_member`)。ユーザー ID で通る作者 (`BRIDGE_ALLOW_EVERYONE=true` も) と、許すロールが無いときは
   引かない (members intent が無いので、引くたびに 1 回のリクエストになる)。引いてサーバを抜けていれば
   `author_left` として捨てる。判定に落ちたら `failed` にし、⚠️ は付けず、
   INFO で作者の ID と理由だけをログに出す。消されていれば `failed` にする。読み直しの一時的な失敗は
   送信と同じバックオフで上限まで再試行し、恒久的な失敗か上限で `failed` にして ⚠️ を付ける
3. `Store.subscribable_threads` の全件を購読する
4. `outbound_messages` の `pending` の行を、記録済みの分割の次から投稿し直す

MVP の後、止まっていた間のスレッドの状態の反映 (#38、`ThreadStateSync`) と、
Bot が止まっていた間の投稿の取り込み (#13) を足した (`discord_io/backfill.py`)。
上の 1〜4 より前に、同じ `on_ready` で、スレッドの状態の反映、投稿の取り込みの順に行う。

- スレッドの状態の反映 (#38): `Store.thread_ids_to_check` で、まず `active` なスレッドを調べる。
  アプリからの同期が有効なら、アプリの更新で再開できるスレッドもロックの有無を調べる (#82)。
  設定のフォーラムのスレッドを `get_channel` で引く。`on_ready` の後、動いているスレッドはキャッシュに
  あるので、キャッシュに無いときだけ `fetch_channel` を 1 回引く
  (アプリ由来でアーカイブ中のスレッドも、同期が有効なら起動ごとに確認する)。
  アーカイブかロックなら `Bridge.handle_thread_update(closed=True)`、404 なら
  `Bridge.handle_thread_delete`。403 などの拒否は削除の証拠にならないので何もしない (WARNING)。
  5xx とネットワークの失敗は送信と同じバックオフで再試行し、上限に達したら残りを調べず WARNING で
  先へ進む。時間は `BRIDGE_BACKFILL_TIMEOUT_S` で区切る (取り込みとは別に数えるので、起動の遅れは
  最大でその 2 倍)。落ちても起動は止めない。これを取り込みの前に行うのは、取り込みが削除済みの
  スレッドに触れず、閉じたスレッドを `archived` に先にしておくため

- 読むスレッドは、フォーラムの動いているスレッド (discord.py のキャッシュ) と、
  `BRIDGE_BACKFILL_MAX_AGE_HOURS` の間にアーカイブされたスレッド (`archived_threads` は
  アーカイブの新しい順に返るので、古いものが出たところで止める)。投稿があるとアーカイブは解けるので、
  それより前にアーカイブされたスレッドに新しい投稿は無い
- スレッドごとに、`Store.last_inbound_ids` が返す最後に記録した投稿より後の履歴を、
  新しい方から `BRIDGE_BACKFILL_MAX_MESSAGES` 件まで読む。`BRIDGE_BACKFILL_MAX_AGE_HOURS` より古い投稿は
  渡さず、件数だけをログに出す。記録の無いスレッドは、最初の投稿 (スレッドの ID) がその時間内のものだけを
  読む。導入前からあるスレッドの途中だけを Muse に流さないため
- この「最後に記録した投稿」は Discord につなぐ前に読んでおく。`on_ready` より前に届いた投稿で
  先へ進んでしまうと、止まっていた間の投稿を読み飛ばす
- 読んだ投稿は `BridgeBot.refusal` に通し (9.1 の 1。許可リストを含み、ロールで決まる作者はメンバーとして引き直す。
  1 回の取り込みの中では、作者ごとに 1 回だけ引く)、
  通ったものを `Bridge.handle_message` に渡す。主キーで重複は落ち、起動の処理の前なので記録するだけで
  保留され、2 で前回の残りと一緒に message_id の古い順に積まれる
- 読み残したスレッド (時間切れ、give up、停止) は、読み始めるカーソルを `backfill_unread` (8 章) に残す
  (#48)。カーソルは `backfill_cursors()` が返し、残してあるスレッドはその値、それ以外は
  `MAX(message_id)`。読み残した後に live の投稿でカーソルが進んでも、次の起動は残した値から読む。
  残した値が複数回あれば小さい方を取る。読み切ったスレッドの行は消す。記録から
  `BRIDGE_BACKFILL_MAX_AGE_HOURS` を過ぎた行は、読める投稿がすべて古いので、取得のときに捨てる。
  カーソルのないスレッドは 0 (その時間内の投稿をすべて) で残す。一覧の取得に失敗したときは、
  一覧を取る前に終わったとき (時間切れ、停止、フォーラムが見えない) も、既知のスレッドをすべて残す。カーソル 0 のスレッドは、
  次の起動でも「Bot が知らないスレッド」と同じに扱い、最初の投稿が時間内のものだけを読む。
  `MAX_MESSAGES` で打ち切ったスレッドは読み切った扱いなので、それを超える読み残しには届かない。
  読み残した分は、起動の間に転送した live の投稿より後に Muse へ届く。
  一覧に出なかった既知のスレッドも残す。削除されたスレッドは一覧に出ないので読まれない
- 今アーカイブかロックされているスレッドの投稿も Muse へ送るが、渡した後に `Bridge.handle_thread_update`
  (`closed=True` と現在の `locked`) を呼び、対応を `archived` のままにする。読み取り中に状態が
  変わることがあるため、キャッシュの最新の状態を優先する。閉じたままなら 9.4 と同じく購読しない
- 403・404 はそのスレッドを WARNING で飛ばす。5xx とネットワークの失敗は送信と同じバックオフで
  `BRIDGE_SEND_MAX_ATTEMPTS` 回まで再試行し、超えたら残りのスレッドもあきらめる。停止を始めたら
  待ちを切り上げる。想定外の例外はログに出し、起動の処理は続ける
- 読み終えるまで起動の処理 (購読、返答の投稿し直し、新しい投稿の送信) は始まらない。discord.py は
  レート制限を際限なく待ち、REST の時間切れも長いので、全体に `BRIDGE_BACKFILL_TIMEOUT_S` (既定 90 秒) の
  上限を掛ける。超えたら残りのスレッド数を WARNING に出して進む。それまでに渡した投稿は保留されたまま
  2 で積まれる。1 つのスレッドの投稿はまとめて渡すので、途中で切れても一部だけにはならない

Bot のアイコンと表示名の反映 (#65、`discord_io/profile.py` の `ProfileSync`) は、同じ最初の `on_ready` の
はじめに裏のタスクとして始め、上の処理を待たせない。`BRIDGE_BOT_AVATAR` も
`BRIDGE_BOT_NAME_FROM_MUSE` も無ければ始めない。停止を始めた後の `on_ready` では始めない。
停止では、ブリッジを止める前に取り消す。

- 画像 (`BRIDGE_BOT_AVATAR`) は、ファイルのパスか `https://` の URL。musegadget のソケットは Muse の名前しか
  返さず、Muse のアイコンを取り寄せる手段が無いので、画像は利用者が用意する。マジックナンバーで
  PNG・JPEG・GIF・WebP を確かめ、10 MiB (Discord が受け付ける上限) までに限る。URL は自前の短命な
  aiohttp のセッションで読む (discord.py のセッションは外から使えない)。30 秒で区切る。リダイレクトは
  たどらない (`https://` から `http://` へ落ちると、画像を平文で読むことになる)
- 画像の SHA-256 を、前回反映した値 (`bridge_state`、8 章) と比べ、違うときだけ `client.user.edit(avatar=...)` を
  呼ぶ。Discord はアバターの変更に厳しいレート制限をかけるので、起動のたびには呼ばない。値に Bot の
  ユーザー ID を含めるので、トークンを別の Bot に替えたときも反映する。Developer Portal で手で替えた
  アイコンは知らないので、戻したいときは画像を替える
- `BRIDGE_POST_VIA_WEBHOOK=true` なら、Webhook 自体のアバターにも同じ画像を、同じように違うときだけ設定する
  (値は Webhook の ID を含む)。投稿ごとに `avatar_url` を付ける方式は採らない。ファイルの画像には URL が無く、
  Bot のアバターの URL を借りると、Bot の変更がレート制限で遅れたときに Webhook も古いままになる。
  消された Webhook を作り直すときは、作るときに同じ画像を付ける
- `BRIDGE_BOT_NAME_FROM_MUSE=true` なら、Muse の名前 (`{"op": "muse_name"}`、5 秒で区切る) を
  `bot_username` で Discord が受け付ける形にし (Webhook の名前の規則に加え、`@`・`#`・`:`・```` ``` ```` を除き、
  2〜32 文字。外れたら `Muse`)、今のユーザー名と違うときだけ変える。ユーザー名の変更は 1 時間に 2 回ほどまで
- discord.py は 429 を自分で待つので、1 回の変更を 30 秒で区切る。時間切れ、429、その他の拒否、画像の不備、
  ダウンロードの失敗は WARNING を出してその変更だけをあきらめ、次の起動でやり直す。ログには URL の
  認証情報・クエリ・フラグメントも、トークンも、画像も出さない。転送は止めない

起動の処理が例外で失敗したら、終了コード 1 で止める (discord.py は `on_ready` の例外をログに出して
動き続けるので、そのままだと何も中継しないまま動いて見える)。停止を始めた後の起動の処理は何もしない。

Discord への投稿は discord.py がレート制限 (429) を扱う。5xx とネットワークの失敗は、
1 秒から 30 秒の指数バックオフで 5 回まで再試行し、超えたら `failed`。403 / 404 などの 4xx はすぐ `failed`。
分類できない例外も一時的な失敗として同じように扱う。
時間切れなどで失敗した投稿が実は届いていることがあるので、分割ごとに決まった `nonce`
(返答の保存鍵と分割の番号の BLAKE2b、24 字) を付けて送る。discord.py は nonce を付けると
`enforce_nonce` も付け、Discord は少し前に同じ nonce で作ったメッセージを作り直さずに返す。
Discord が nonce を覚えているのは数分なので、再起動をまたいだ再開では二重になりうる。
Webhook での投稿 (`BRIDGE_POST_VIA_WEBHOOK=true`) は nonce を受け付けないので、この守りが無い。
代わりに `WebhookPort` は、投稿が例外で終わった nonce と最初の試行の時刻を覚えておく。
同じ nonce を再試行するときは、先にスレッドの直近 15 件 (最初の試行の 2 秒前から) を読み、
その Webhook が同じ本文で投稿していれば、送らずにその ID を返す。このポートが最近返した
message_id (64 件まで) は探す相手から外す (同じ本文の別の返答を、失われた返答と取り違えないため)。
投稿者の名前も比べるのは、人の入力用の名前 (`username`) で投稿したときだけにする (Muse の名前は
1 時間ごとに聞き直すので、再試行までに変わりうる)。読めなければ、返答を落とすより
よいので投稿する。起動時の Webhook 探し・作成は 15 秒で区切り、時間切れは一時的な失敗として
最初の投稿でやり直す。次の 2 つは防げず、二重になりうる。

- 再起動をまたいだ再試行 (覚えた nonce はプロセスと一緒に消える)
- discord.py が 1 回の送信の中で行う再送。Webhook の実行は、5xx を受けると最大 5 回まで送り直す
  (macOS・Windows では接続のリセットでも)。Discord が投稿を作ってから 5xx を返していれば、二重になる

**構造化ログ**: 標準ライブラリの `logging` に JSON フォーマッタを付け、1 行 1 レコードで標準出力へ出す
(systemd なら journald が拾う)。`thread_id`、`message_id`、`session_id`、`muse_message_id`、
`attempt`、`state` を項目として持つ。本文は INFO 以上に出さない (文字数だけを出す)。
トークンはどのレベルでも出さない。

**常駐**: systemd のシステムユニットで動かす (`deploy/systemd/`)。`musegadget.service` の後に起動し、
`Restart=on-failure`。Bot 専用のアカウントで動かし、ソケットのグループ (Muse のコマンドを実行する
アカウントのグループ) を `SupplementaryGroups` で足す。状態は `StateDirectory` に置く。
Docker はソケットとグループの受け渡しが増えるので MVP では採らない。
MVP の後、Docker で動かす例を `deploy/docker/` に足した (#20)。ソケットはディレクトリごと読み取り専用で
bind mount し、グループは数値の GID を `group_add` で渡す。Compose は終了コード 2 での再起動を止められない。

**停止**: SIGTERM か SIGINT で、新しい受付と新しい送信を止める。返答を待っているサイドチャットが
あれば、購読を開いたまま、返答が届くまで `BRIDGE_STOP_REPLY_WAIT_S` (既定 60 秒、`0` で待たない、
上限 300 秒。`Timing.reply_wait_on_stop_s`) まで待つ (#64)。購読が閉じた後に書かれた返答は、
次の起動で購読し直しても再生されず失われるため。
実機 (2026-12-16、Docker で `docker restart`) では、返答を書いている最中に止めると、約 6 秒後に返答が
届いた時点で待ちが終わって投稿され、起動し直した後に ⚠️ は付かなかった (13 章の 12)。

- 「返答を待っている」は、このプロセスで送信が `sent` か `unknown` になり (購読があるときだけ)、
  その確認から 10 分以内 (`Timing.reply_wait_window_s`。停止を始めた時点で数える) のもの。
  確認の時刻をサイドチャットごとにメモリに持ち、返答が 1 つ確定するたびに古い方から 1 つ消す。
  同じスレッドで 2 回送れば、返答を 2 つ待つ (実機では 1 回の送信に返答は 1 つだった。13 章の 1)。
  送信中の送信があれば、その結果も待つ
- 10 分で区切るのは、Muse が返事をしない投稿や、確認より先に返答が確定した送信 (起きにくいが、
  あると返答を消せない) があっても、その後の停止が毎回上限まで待たないようにするため。
  10 分より長くかかる返答は待たず、次の起動で ⚠️ が付く
- Muse が 2 つの送信に 1 つの返答でまとめて答えると、2 つ目の分は来ないので上限まで待つ (返答は
  失わない)。`agent.status` が作業の終わりを示したら待つのをやめる手は採らない。購読を開いたときの
  スナップショットや、続けて処理する送信の間の終わりの状態で、まだ来る返答の待ちを消しかねないため
- 購読が無くなった (スレッドが閉じた・消えた、購読をあきらめた) サイドチャットは、待っている途中でも待たない
- 待っている間も、受けた返答は投稿する。返答を待つものが無くなり、受けた返答の投稿も済んだら、
  すぐに先へ進む。キューに残った投稿は送らず、Discord から読み直しも画像の読み込みもしない。
  `pending` のまま次の起動で送る
- 時間切れのときは WARNING を出して先へ進む。その投稿には次の起動で ⚠️ が付く (上の起動時の 1)
- 待っている間に SIGTERM か SIGINT がもう一度来たら (Ctrl-C を 2 回など)、待つのをやめて先へ進む
  (`Bridge.cut_reply_wait_short`)。systemd と Docker は SIGTERM を 1 回しか送らない
- Discord のクライアントが先に終わっていたとき (`_discord_outcome` で終了コードを決める場合) は、
  返答を投稿できないので待たない

そのあと購読を閉じ (閉じかけの購読と、使われない購読を探す処理も止めて待つ)、送信中・投稿中の処理を
10 秒まで待つ。待つのは今の 1 件だけで、キューに残った分は `pending` のまま次の起動で再開する。
バックオフの待ちはすぐ終える。10 秒を過ぎたら取り消す (取り消した送信は `sending` で残る)。そのあと
Discord との接続を閉じ、データベースを閉じて、終了コード 0 で終わる。
systemd のユニット (`TimeoutStopSec=90`) と Compose (`stop_grace_period: 90s`) は、60 + 10 秒に
余裕を足した 90 秒まで停止を待つ。`BRIDGE_STOP_REPLY_WAIT_S` を延ばすときは、こちらも延ばす。

**終了コード**: 0 は正常な停止。2 は再起動しても直らない設定の誤りで、設定の検証に落ちたとき、
DB が別のフォーラムかインスタンス名に結び付いているとき (上の「DB の取り違え」)、
Discord がトークンを拒否したとき (`LoginFailure`)、Message Content Intent が無効なとき
(`PrivilegedIntentsRequired`)。ユニットは 2 では再起動しない (`RestartPreventExitStatus=2`)。
それ以外の失敗 (起動の処理の失敗を含む) は 1 で、ユニットが再起動する。

## 11. 設定 (環境変数)

| 変数 | 必須 | 既定値 | 内容 |
|---|---|---|---|
| `DISCORD_BOT_TOKEN` | ○ | | Discord Bot のトークン |
| `DISCORD_FORUM_CHANNEL_ID` | ○ | | 対象のフォーラムチャンネルの ID |
| `BRIDGE_ALLOWED_USER_IDS` | △ | (空) | 転送してよい投稿者のユーザー ID。カンマ区切り (空白と空の項目は無視) |
| `BRIDGE_ALLOWED_ROLE_IDS` | △ | (空) | 転送してよい投稿者のロール ID。カンマ区切り。どれか 1 つを持つメンバーを通す |
| `BRIDGE_ALLOW_EVERYONE` | △ | `false` | `true` なら全員を通す。`true`/`false`/`1`/`0`/`yes`/`no` (大文字小文字を問わない) |
| `MUSEGADGET_SOCKET` | | `/run/musegadget/musegadget.sock` | `musegadget` サービスのソケット。SDK と同じ変数名 |
| `BRIDGE_DB_PATH` | | `./data/bridge.sqlite3` | SQLite のファイル |
| `BRIDGE_SEND_MAX_ATTEMPTS` | | `5` | Muse への送信の再試行の上限 |
| `MUSE_ACK_TIMEOUT_S` | | `65` | 送信してから受理の確認を待つ時間。サービス側が Muse の応答を待つ上限 (60 秒) より長くする |
| `LOG_LEVEL` | | `INFO` | ログの水準 |
| `BRIDGE_RECORD_EVENTS_PATH` | | (無し) | 設定すると、受けた生イベントをこのファイルに JSONL で追記する (13 章の調査用) |
| `BRIDGE_POST_VIA_WEBHOOK` | | `false` | `true` なら、返答をフォーラムの Webhook から Muse の名前で投稿する (9.2 の 5)。Bot に「ウェブフックの管理」が要る |
| `BRIDGE_BACKFILL_MAX_MESSAGES` | | `50` | 起動時に読み直す投稿の、スレッドごとの上限 (新しい方から)。`0` で読み直さない (10 章、#13) |
| `BRIDGE_BACKFILL_MAX_AGE_HOURS` | | `24` | 起動時に読み直す投稿の古さの上限 (時間)。`720` (30 日) まで |
| `BRIDGE_BACKFILL_TIMEOUT_S` | | `90` | 起動時の読み直しにかける時間の上限 (秒)。超えたら残りを読まずに起動の処理へ進む |
| `BRIDGE_SUBSCRIPTION_IDLE_HOURS` | | `0` | 投稿も返答もこの時間ないスレッドの購読を閉じる (9.4)。小数も書ける。`0` なら閉じない。上限は `8760` (365 日)。閉じている間の返答は失われる (#64) ので、既定は閉じない |
| `BRIDGE_STOP_REPLY_WAIT_S` | | `60` | 止めるとき、返答を待っているサイドチャットの返答を待つ上限 (秒、10 章の「停止」)。`0` なら待たない。上限は `300` |
| `BRIDGE_EDIT_CORRECTIONS` | | `false` | `true` なら、確定後に直された返答を Discord の編集で反映する (9.2 の 7)。`BRIDGE_POST_VIA_WEBHOOK=true` なら Webhook から編集する (9.2 の 5)。13 章の 9 を実機で確かめるまで既定は `false` |
| `BRIDGE_RELAY_MUSE_USER_MESSAGES` | | `false` | `true` なら、Muse アプリで人が打ったメッセージを引用の形でスレッドへ投稿する (9.2 の 9)。エコーと区別できないときは投稿しない。既定は `false` (13 章の 11 で実機で確かめた。既定を変えるかは別に決める) |
| `BRIDGE_INSTANCE_NAME` | | (無し) | 複数のブリッジを並べるときの名前 (#54)。すべてのログの行に `instance` として付く。小文字・数字・`-`・`_` の 1〜32 文字。パスは変えない |
| `BRIDGE_BOT_AVATAR` | | (無し) | Bot のアイコンにする画像。ファイルのパスか `https://` の URL (PNG・JPEG・GIF・WebP、10 MiB まで)。前回反映した画像と違うときだけ反映する (10 章、#65)。Webhook モードでは Webhook のアイコンにもする。無ければアイコンに触れない |
| `BRIDGE_BOT_NAME_FROM_MUSE` | | `false` | `true` なら、Bot のユーザー名を Muse の名前に合わせる (違うときだけ。10 章、#65) |
| `BRIDGE_SYNC_THREAD_TITLE` | | `false` | `true` なら、スレッドの名前を Muse が付けたサイドチャットの名前 (先頭の絵文字を除く) に合わせる (9.2 の 10、#76)。同じスレッドは 10 分に 1 回まで。人が付けた名前を上書きするので既定は `false`。Bot に「スレッドの管理」が要る |
| `BRIDGE_SYNC_MUSE_SIDE_CHATS` | | `false` | `true` なら、Muse アプリで作ったサイドチャットのうち名前に目印があるものにスレッドを作り、双方向に転送する (9.5、#78)。アプリの会話を Discord に出すので既定は `false`。Bot にフォーラムでの「メッセージの送信」(投稿の作成) が要る |
| `BRIDGE_SYNC_SIDE_CHAT_MARKER` | | `[discord]` | 同期するサイドチャットの名前の目印 (9.5)。大文字小文字を問わない。前後の空白は除く。1〜32 文字で、制御文字を含まない。空なら既定値 |
| `BRIDGE_REBIND_FORUM` | | `false` | `true` なら、DB が別のフォーラムかインスタンス名に結び付いていても、今の設定に結び付け直して起動する (10 章の「DB の取り違え」、#68)。1 回の起動のためのもので、起動したら設定から外す |

△ の 3 つは少なくとも 1 つが要る。2 つのリストがどちらも空で、`BRIDGE_ALLOW_EVERYONE` も
`true` でなければ、設定の誤りとして起動しない (終了コード 2)。誰でも通すことは明示したときだけ許す。
ロールで判定できるのは、作者がメンバー (`discord.Member`) として届いたときだけで、
メンバーの情報が無い `discord.User` はユーザー ID でしか通さない。
判定は `discord_io/access.py` の `AccessPolicy` が持つ。

開発時は `.env` を `python-dotenv` で読む。systemd では `EnvironmentFile=` で読む。
`.env` は `.gitignore` に入れ、リポジトリには値を空にした `.env.example` だけを置く。

Discord 側の準備: Developer Portal で Bot を作り、**Message Content Intent** を有効にする。
Gateway の intents は `guilds`、`guild_messages`、`message_content`。スレッドの更新と削除 (9.4) は
`guilds` で届く (更新は実機で確かめた。13 章の 14)。
フォーラムでの権限は「チャンネルを見る」「スレッドでメッセージを送信」「メッセージ履歴を読む」「リアクションの追加」。
`BRIDGE_POST_VIA_WEBHOOK=true` のときは「ウェブフックの管理」(Manage Webhooks) も要る
(Bot のロールに付けて起動できることを実機で確かめた。13 章の 15)。
無ければ、最初の `on_ready` で Webhook を探せず、ヒントをログに出して終了コード 2 で止まる。
フォーラムが見えない・無い (`fetch_channel` の 403・404) ときも、`DISCORD_FORUM_CHANNEL_ID` を
確かめるよう促す別のヒントを出して、終了コード 2 で止まる。
`BRIDGE_SYNC_THREAD_TITLE=true` のときは「スレッドの管理」(Manage Threads) も要る。無くても起動はし、
名前を変えようとするたびに WARNING を出す (9.2 の 10)。
`BRIDGE_SYNC_MUSE_SIDE_CHATS=true` のときは、フォーラムでの「メッセージの送信」(Send Messages。フォーラムでは
投稿の作成) も要る。無ければ、スレッドを作るたびに WARNING を出す (9.5)。タグを必須にしたフォーラムでも作れない。

## 12. テスト方針

- 単体テストはネットワークも実機も使わない。`pytest` と `pytest-asyncio`
- `tests/fakes/fake_musegadget.py`: asyncio の Unix ソケットサーバで 3.2 のプロトコルを模す。
  送信への応答、購読のイベント列、エラー、途中切断を台本で指定できるようにする
- Discord 側は、判定・変換・分割を純粋関数にしてテストする。`bridge` は `DiscordPort` という
  小さな Protocol (`fetch_message`・`post` (nonce 付き)・`add_reaction`・`read_attachment`・`typing`・
  `edit_message`・`delete_message`・`rename_thread`) 越しに Discord を使うので、偽物を
  差し込める。同じく `MusePort` (`send`・`subscribe`) と `StorePort` (`Bridge` が呼ぶ `Store` のメソッドだけ。
  同期のまま) にも依存し、具体クラスの `MuseClient`・`Store` は `app.py` だけが作る (#36)。
  Protocol を `bridge.py` に置くのは、`DiscordPort` と同じ場所で、型を import するだけで循環しないため。
  具体クラスが満たすことは `tests/test_bridge.py` が確かめる。discord.py での実装 (`discord_io/bot.py` の `DiscordClientPort`) は別にテストする
- バックオフや停止の待ち時間、使われない購読を探す間隔は `Timing` で差し替え、テストでは数ミリ秒にする。
  使われない購読の判定は `Store` の時計を差し替えて進める。入力中の出し直しは
  時計と `sleep` を `ManualClock` に差し替え、実時間を待たずに確かめる
- `bridge` の結合テストで、ループ防止、重複排除 (同じ message_id の 2 回目)、
  再試行と `unknown` の扱い、スレッド内の順序を確かめる
- CI (GitHub Actions) で `ruff check`、`ruff format --check`、`pytest` を回す
- 実機での確認は手順書に従って手で行う (13 章、14 章の Issue)

## 13. 実機でしか確かめられないこと

ペアリング済みの `musegadget` サービスと Discord Bot がそろってから確かめる。
結果に応じて `muse/events.py` と `bridge.py` を直す。確かめた結果は各項目の「→」に書く
(#12 と #64。musegadget 0.1.0)。2026-12-16 の確認 (#12 のコメント) で 11 の残りと 12〜16 を確かめた (#77)。
「→」が無い項目と、「まだ」と書いた部分は、まだ確かめていない。
訂正の編集 (9) の確認は #79 に分けた。

1. 返答の確定は `delta.message_done` と `message.assistant` のどちらで (あるいは両方で) 届くか。実イベントの形
   → 差分だけで届いた。`delta.message_start` → `delta.text_append` (差分はフィールド `text`) →
   `delta.message_done` の順で、確定した `message.assistant` 行は見ていない。返答の ID は
   `assistant-msg-<uuid>` の形で、送信の確認の ID とは関係が無い。1 回の送信 (1 ターン) に返答は
   1 つだけだった。複数の返答に分けることや、続けた 2 回の送信に 1 つの返答で答えることがあるかは、
   まだ見ていない (停止のときの待ちは「1 回の送信に返答 1 つ」として数える。10 章の「停止」)
2. 新しいサイドチャットに送った直後に購読したとき、最初の返答を再生で受け取れるか (取りこぼさないか)
   → 再生は無い (3)。サービスは存在しないサイドチャットの購読を断るので、購読は送信の確認の後にしか
   張れない。実機では確認から購読まで約 150 ms、返答の書き出しまで 1 秒以上だったので受け取れたが、
   書き出しがそれより早いと失う。最初の送信の `message.user` 行も、購読より前に書かれるので届かない
3. 購読を開いたときに再生される範囲 (直近だけか、チャット全体か)
   → 何も再生されない。届くのは状態のスナップショット (`model_lock.updated`・`agent.status`・
   `task.status`・`approvals.snapshot`) だけ。Muse が返答を書いている最中に Bot を止め、45 秒後に
   起動し直すと、その返答は Discord に届かず、⚠️ も付かなかった (#64 の前)。`subscribe_chat` に
   続きから受け取る指定は無く、履歴を取る API も無い。そこで、止めるときに返答を待ち (10 章の「停止」)、
   起動時に取りこぼしたかもしれない投稿に ⚠️ を付ける (10 章の起動時の 1) ようにした
4. `session_id` を付けない購読が、サイドチャットのイベントも含むか
   (含むなら、購読をスレッドごとに張らず 1 本にまとめられる)
   → 含まない。メインのチャットのイベントだけ。購読はスレッドごとに張る
5. 受理の確認 (`response`) の実際の形
6. サイドチャットが Muse アプリでどう見えるか (題名は自動で付くか)
   → 名前は Muse が付ける。Bot からは付けられない
7. 存在しないサイドチャットを購読したときに、サービスが返すもの (9.2 の 2 であきらめる根拠。
   偽サーバは `Muse chat subscription failed` を返す)
8. 使われない購読を閉じた後 (9.4) に Muse が送った返答が、開き直したときの再生で届くか (3 と同じ確認)
   → 届かない (3)。`BRIDGE_SUBSCRIPTION_IDLE_HOURS` の既定を 0 (閉じない) にした
9. 確定後に本文が直されることがあるか。あるなら、どのイベントで届くか。`delta.message_done` の
   本文と後の `message.assistant` 行の本文が、直していないのに食い違うことはあるか
   (あると、返答のたびに編集が 1 回走る。9.2 の 7)。確かめるまで `BRIDGE_EDIT_CORRECTIONS` は
   既定で `false` にし、訂正を見つけた INFO のログの数で頻度を見る
   → まだ。2026-12-16 の時点で訂正は見ていない。動かしている Bot で `BRIDGE_EDIT_CORRECTIONS=true` にして、
   訂正が自然に起きるのを待っている。見るのは `a reply already final was corrected` と、続く
   `edited the reply on discord` のログ (#79)。
   別途、検証用のスレッドとメモリ DB で、実際の Muse の返答を Webhook から投稿し、同じ ID で本文だけが
   異なる `message.assistant` 行を作って `ReplyAssembler` に渡した。訂正が適用され、Discord で元の
   投稿 ID のまま本文と編集時刻が変わり、Webhook の投稿は 1 件だった。疑似イベントなので、
   Muse が訂正を送る条件や頻度は判定できない。既定は引き続き `false` とする
10. `agent.status` / `task.status` がサイドチャットの購読に届くか、その `activity_code` / `status` の実際の値と順序
    (入力中が返答の確定や `task.status` の終わりで止まるか。9.2 の 8)
11. Muse アプリで人が打ったメッセージが `message.user` として購読に届くか。受理の確認の `message_id` が、
    同じ送信の `message.user` 行の ID と一致するか (一致しないと本文の一致だけが頼りになる)。
    エコーの本文は送った本文そのままか。人の入力の `role` と本文のキー (`display_text` / `content`)
    → Bot の送信の `message.user` 行は、送信の確認と同じ ID を持ち、本文は `[Discord] スレッド「` で
    始まった (9.2 の 9 のエコーの判定がどちらでも効く)。ただし、新しいサイドチャットへの最初の送信の行は
    届かない (2)。
    → 人の入力も届いた (2026-12-16、`BRIDGE_RELAY_MUSE_USER_MESSAGES=true`)。スレッドにつながった
    サイドチャットへ Muse アプリから打つと、人の入力が見出し付きで投稿され、約 2 秒後に Muse の返答が
    投稿された。どちらの投稿も Discord 側で `own_message` として捨てられ、Muse へ送り返していない。
    同じ設定で Discord から投稿すると、自分の送信の `message.user` 行は送信の確認 (`relayed to muse`) の
    52 ms 後に届き、`not relaying a user message: the echo of our own send` で捨てられた。Discord には
    Muse の返答だけが出た。人の入力の `role` と本文のキーは、まだ記録していない
12. 返答を書いている最中に止めたとき、停止の待ち (10 章の「停止」、#64) で返答を受け取れるか
    → 受け取れた (2026-12-16。`docker restart`、Compose の `stop_grace_period: 90s`)。送信の確認から
    0.6 秒で停止が始まり、返答を待つサイドチャットは 1 つ。6.6 秒で返答が届いてスレッドに投稿され
    (分割 1)、その時点で待ちが終わって止まった。上限 (60 秒) までは待たず、`docker restart` は 6.3 秒で
    戻った。起動し直した後、⚠️ は付かなかった。Bot が落ちたときと、停止が 60 秒を超えたときの
    取りこぼしは残る (15 章)
13. 画像を付けた送信 (#14、9.1) が、Muse に画像として届くか
    → 届いた (2026-12-16)。JPEG 1 枚 (31059 バイト) を付けた投稿が、本文だけへの落とし (WARNING) 無しに
    送られ、約 3 秒後に返答が投稿された。Muse 側の `message.user` 行の `metadata.attachments[0]` は
    `mime_type: image/jpeg`、`bytes_len: 31059` (送ったバイト数と一致)、`width`・`height` を持ち、
    `metadata.parts` は `text` と `file_ref` だった。Muse の返答は画像の中身に触れていた
14. スレッドのアーカイブと再開 (#18、9.4) が `guilds` の intent だけで届くか。届く順序
    → 届いた (2026-12-16)。「投稿を閉じる」で THREAD_UPDATE (閉じた) が届き、対応を `archived` にして
    購読を閉じた。約 16 秒後に閉じたスレッドへ投稿すると、THREAD_UPDATE (開いた) が MESSAGE_CREATE より
    先に届き、対応を `active` に戻して購読を張り直してから送った。返答は約 2.6 秒後に投稿され、同じ
    サイドチャットの文脈を保っていた。スレッドの削除は、まだ確かめていない。
    → ロック中の検証用スレッドに管理権限のある Bot で投稿し、Discord から読み直すと `locked` は
    真のままだった (2026-12-16、#82)。この投稿を検証用の `Bridge.handle_message` に直接渡すと
    対応は `archived` となり、改名も抑止された。確認後にロックを解除した
15. Webhook での投稿 (#19、9.2 の 5) と、その投稿がループしないか
    → 確かめた (2026-12-16)。Bot のロールに「ウェブフックの管理」を付けて起動すると、Webhook を作り、
    権限の不足 (終了コード 2) は起きなかった。返答は Webhook から Muse の名前で、人の入力 (9.2 の 9) は
    「Muse アプリ」の名前で投稿され、3 件とも 1 回ずつで二重にならなかった。Webhook の投稿も
    `author.bot` が真なので、`webhook_id` の判定より先に `bot_author` で捨てられ、Muse へ送り返していない。
    自分の送信のエコーも捨てられた (11)
16. 購読しているサイドチャットに、返答と状態のほかにどんなイベントが届くか
    → `sessions.updated` が届き、`session.session_id`・`session.title` (Muse が付けた名前)・
    `session.snippet`・`session.archived`・`session.updated_at`・`is_thread` などを持つ (3.3)。
    スレッドのタイトルとの対応は #76、アプリで作ったサイドチャットの同期は #78 で扱う。
    メインのチャットの購読に、ほかのサイドチャットの `sessions.updated` が届くかは 17
17. アプリで作ったサイドチャットを見つけて同期できるか (#78、9.5)
    → 見つけられる (2026-12-16。#78 のコメント)。メインのチャットの購読に、アプリで作ったほかのサイドチャットの
    `sessions.updated` が、そのサイドチャットにメッセージが来るたびと、名前を変えたときに届いた (`is_thread: true`、
    `is_primary: false`)。メッセージ本体は届かない。見つけた `session_id` を購読すると、人の入力
    (`message.user`) と返答の両方が届いた。見つけるきっかけになった入力への返答は、購読の約 1 秒後に届いた。
    `session.title` は「絵文字 + 空白 + 名前」だった。
    同期を入れて確かめた (2026-12-16、PR #83 のイメージ): 名前に目印を付けると、メッセージを送る前に
    `sessions.updated` が届いて見つかり、約 1.3 秒でスレッドができた。名前を変えただけでも `sessions.updated` は
    届く。アプリで打った入力と返答は、それぞれ Discord に転送された。Discord の投稿はアプリで作ったサイドチャットへ
    送れて、返答は約 1 秒後に戻った。自分の送信のエコーは送信の約 16 ms 後に届き、捨てられた。目印を外すと、
    名前を変えた時点で同期をやめ (`unmarked`)、その後のメッセージは Discord に出なかった。
    まだ確かめていないこと: 返答が速く、購読より前に書かれたときに取りこぼすか。Bot (や Webhook) の投稿で、
    閉じた同期のスレッドが開くか。アプリでサイドチャットを削除したときに何が届くか。
    同期したサイドチャット自身の購読で、`sessions.updated` が同じメッセージの
    `message.user` より先に届くか。購読を開いたときのスナップショットに、そのサイドチャットの
    `sessions.updated` が入るか (入らなければ、止まっている間に目印を外したとき、起動後の最初の更新までの
    分を転送しうる)

調べるために、受けた生イベントを JSONL に書き出すデバッグ用の設定 (`BRIDGE_RECORD_EVENTS_PATH`) を
用意する。1 行は `{"ts": 受けた時刻, "session_id": 購読したサイドチャット, "event": 生のイベント}`。
ファイルは `0600` で作り (既にあれば開いた後に `0600` にする)、親のディレクトリが無ければ作る。書き出したファイルには会話の中身が入るので、
リポジトリに入れない。

## 14. MVP までの実装ステップ

| # | 内容 | 依存 |
|---|---|---|
| 1 | 土台: `pyproject.toml` (uv)、パッケージの骨組み、`config.py`、`logging_setup.py`、`.env.example`、`.gitignore`、pytest・ruff、CI | なし |
| 2 | `store.py`: スキーマ、マイグレーション、リポジトリの操作とテスト | 1 |
| 3 | `muse/client.py` と偽サーバ: 送信 (失敗の分類つき)、購読、`muse_name` | 1 |
| 4 | `muse/events.py`: イベントの解釈と、確定した返答の取り出し | 1 |
| 5 | `discord_io/` の判定・変換・書式・分割 | 1 |
| 6 | `bridge.py`・`discord_io/bot.py`・`app.py`: 送信キュー、購読マネージャ、投稿、起動と停止 | 2, 3, 4, 5 |
| 7 | 常駐: systemd ユニット、README のセットアップ手順 | 1 (設定名は 11 章で固定) |
| 8 | 実機での E2E 確認と 13 章の確認 | 6, 7、`musegadget` のペアリング、Discord Bot |

2〜5 と 7 は互いに独立なので並行して進める。

## 15. 後回しにするもの

- ~~Bot が止まっていた間のスレッドのアーカイブ・削除の反映~~ → #38 で実装した (10 章)
- Bot が止まっていた間 (クラッシュを含む) に書かれた返答を取り戻す。サービスに履歴の API も
  続きから受け取る指定も無い (#64) ので、今はできない。止めるときに待つことと、起動時の ⚠️ で補う
- 1 ターンに返答が複数あるとき、停止の待ちは最初の返答で 1 つ分を終える。残りが購読を閉じた後に
  書かれると失い、起動時の ⚠️ も付かない (後に返答が 1 つあるため)。実機では 1 ターンに 1 つしか
  見ていない (13 章の 1)
- 新しいサイドチャットの最初の返答の取りこぼし。購読は送信の確認の後にしか張れず (13 章の 2)、
  その前に書き出された返答は失う。サービスが購読の前の分を渡せるようになるまで防げない
- 画像の添付を `image` で送る → #14 で足した (9.1、9.3)。実機で確かめた (13 章の 13)
- ~~Muse が考えている間、Discord に「入力中」を出す (`agent.status`)~~ → #15 で実装した (9.2 の 8)
- ~~Muse アプリから人が打ったメッセージの Discord への転送 (確認の ID でエコーを除く)~~ → #17 で実装した (9.2 の 9)
- Webhook を使い、Muse の名前 (`muse_name`) で投稿する
  (#19 で、`BRIDGE_POST_VIA_WEBHOOK=true` のときだけ行うようにした。9.2 の 5 と 11 章。実機で確かめた。13 章の 15)
