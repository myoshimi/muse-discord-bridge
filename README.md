# muse-discord-bridge

Discord のフォーラムチャンネルのスレッドと、Meta のパーソナル AI エージェント「Muse」の
サイドチャットを、1 スレッド対 1 サイドチャットで結び、イベント駆動で双方向に転送する常駐 Bot です。

- フォーラムにスレッドが立つ・投稿が来ると、対応するサイドチャットへ送ります
- サイドチャットで Muse が返答すると、元のスレッドへ投稿します
- Muse とは、同じマシンで動く [Muse Gadget SDK](https://github.com/facebookincubator/muse-gadget-sdk)
  の `musegadget` サービスのローカルソケットでやりとりします。中継サーバは挟みません

設計は [`docs/superpowers/specs/2026-12-15-muse-discord-bridge-design.md`](docs/superpowers/specs/2026-12-15-muse-discord-bridge-design.md) にあります。

> 開発中です。常駐のさせ方とセットアップ手順は #11 で書きます。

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
