# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 目的

Discord のフォーラムチャンネルと、Meta のパーソナル AI エージェント「Muse」の
サイドチャットを、リアルタイム (イベント駆動) で双方向に連携させる常駐 Bot。
ポーリングではなく、片側で起きたイベントを受けて反対側へ転送する。

## 公開範囲: 個人の開発情報を書かない

このリポジトリは GitHub で公開 (PUBLIC) している。push したものは誰でも読める。後から消しても、
fork やキャッシュに残り、コミット SHA を指定すれば GitHub 上で読めることがある。
だから個人の開発情報は最初から入れない。人が書く場合も、Claude や Muse などのエージェントが
書く場合も同じ。

書かないもの:

- ローカルの絶対パス、ホームディレクトリ配下の構成、ホスト名、手元のマシンやツールの構成
- 個人・組織のアカウント名やメールアドレス、組織名、非公開のプロジェクト・リポジトリ・
  ノート (Obsidian vault など) の名前と中身
- 実際に動かしている Bot・エージェントの個体名と、その接続先 (URL、Discord のサーバ・
  チャンネル・ユーザーの ID など)
- トークン、API キー、Webhook URL などの資格情報

ファイルの中身 (コード、コメント、テストデータ、ログ) だけでなく、コミットメッセージ、
コミットの author/committer、ブランチ名、Issue・PR の本文も対象にする。

代わりにこうする:

- 実行時の設定値と資格情報は、環境変数か、`.gitignore` に入れたローカル設定ファイルから読む。
  リポジトリには値を空にした例 (`.env.example` など) だけを置く。ローカル設定ファイルは、
  作る前に `.gitignore` に入れる
- 作業の前提として必要な個人の情報は、リポジトリの外 (各自のホームの `CLAUDE.md` や
  Claude Code の memory) に置く
- 例には `example.com`、`/path/to/...`、`<GUILD_ID>` のようなプレースホルダを使う
- コミットのメールアドレスは GitHub の noreply アドレス
  (`<ID>+<ユーザー名>@users.noreply.github.com`) にする。この設定は clone しても引き継がれないので、
  clone したら `git config --local user.email` で設定する
- コミットの前に `git diff --cached` と `git log -1 --format='%an <%ae>'` を見て、
  上に挙げたものが入っていないことを確かめる
- push 済みの履歴にこれらが入っているのを見つけたら、利用者に知らせる。main など共有済みの
  履歴を書き換えるかどうかは利用者が決める

## main への変更の入れ方: PR を作ってマージする

`main` には直接 commit・push しない。作業用のブランチを切って push し、PR を作ってから
マージする。PR の本文にも「公開範囲」の規則が当てはまる。

マージはマージコミットで行い、マージ済みのブランチは GitHub と手元の両方から消す。
`gh pr merge <番号> --merge --delete-branch` で両方が消え、手元は `main` に戻って最新になる。
手元に残るリモート追跡ブランチは `git fetch --prune` で消す。

## 構成 (2026-12-15 決定)

正本は設計書 `docs/superpowers/specs/2026-12-15-muse-discord-bridge-design.md`。
ここには決めたことと理由だけを置く。

- **言語**: Python (asyncio、discord.py、標準ライブラリの sqlite3)。依存は uv で管理する。
  Muse Gadget SDK の Linux 版が Python で、Muse とのやりとりも JSON 行なので、asyncio でそのまま書ける
- **Muse との接続**: `musegadget` サービス (Muse Gadget SDK の Linux 版) のローカル Unix ソケットを
  直接使う。送信は `{"message", "session_id"}`、受信は `{"op": "subscribe_chat"}` の NDJSON。
  イベント駆動になり、Bot は SDK トークンを持たずに済む。CLI (`musegadget send-user-msg --wait`) は
  後から届く返答を受け取れず、SDK の直接利用は別のペアリングが要るので採らない
- **接続先の Muse**: `musegadget` サービスがペアリングした Muse に決まる。Bot 側の設定はソケットのパスだけ
- **対応付け**: スレッドとサイドチャットを 1 対 1 で結ぶ。`session_id` は Bot が UUID v4 で作り、
  対応表は SQLite に持つ。Muse が知らない `session_id` に送るとサイドチャットが作られるので、
  Muse 側の準備が要らない。Muse 側で振り分ける方式は、振り分けを LLM の判断に頼るので採らない
- **無限ループの防止**: 二重にかける。Discord 側は Bot・Webhook の投稿を無視し、Muse 側は
  `role = assistant` の返答だけを転送する
- **常駐**: systemd。`musegadget` のソケットのグループに入れた専用アカウントで動かす
- **処理の分担**: 中心は `bridge.py`。スレッドごとの送信ワーカー (スレッド内は順に、スレッド間は並行)、
  サイドチャットごとの購読タスクと投稿ワーカーを持つ。購読の読み取りは投稿を待たない
  (サービスは読まない購読者を切る)。discord.py に触るのは `discord_io/` だけで、bridge は
  `DiscordPort` 越しに Discord を使う。`app.py` が組み立てと停止を受け持つ。
  テストは `tests/fakes/` の偽サーバ (本物の Unix ソケット) と偽の Discord で回す

手元のマシンに固有の前提 (ランタイムの管理方法やシェルの癖など) は、各自のホームの
`CLAUDE.md` に書く。ここには書き写さない。

## コマンド (2026-12-15 確認)

uv で管理する。Python の版は `.python-version` (3.13)。

```sh
uv sync                      # 依存を入れる (CI は uv sync --locked)
uv run pytest                # テスト。1 つだけなら uv run pytest tests/test_config.py::test_名前
uv run ruff check            # lint (CI と同じ)
uv run ruff format --check   # 整形の確認 (CI と同じ)。直すときは --check を外す
uv run muse-discord-bridge   # 起動 (python -m muse_discord_bridge でも同じ)
```

設定が足りないと、起動は JSON のログに足りない項目を並べて終了コード 2 で終わる。
Discord がトークンを拒んだときと、Message Content Intent が無効なときも終了コード 2 で終わる。
`.env` は作業ディレクトリ (とその上) にあるものだけを読む。

## まだ決まっていないこと

- 実機でしか確かめられない Muse のイベントの振る舞い (設計書の 13 章)。確かめたら設計書と実装を直す

## Muse について分かっていること

- superpowers プラグインの Muse 用対応表 (`references/muse-tools.md`) によれば、Muse は
  `bash`・`read_file`・`subagent_spawn` などのツールを持ち、CLI は `muse`、プロジェクト直下の
  `CLAUDE.md` / `AGENTS.md` を読む。このファイルは Muse にも読まれうる
- `musegadget` サービスを入れたマシンでは、Muse がインストール時に選んだアカウントの権限で
  シェルを実行できる (`system.run`)。Bot を置くホストでは、sudo を持たない専用アカウントを選ぶ
