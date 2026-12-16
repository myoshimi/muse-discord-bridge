# 2 組目の Muse を起動する前の設定検査 (#54)

同じフォーラムを 2 つの Bot に割り当てると、人の投稿が両方の Muse に転送されます。
[複数の Muse を動かす](README.md#複数の-muse-を動かす) の手順で設定ファイルと Bot イメージを
用意したら、ペアリングや起動の前に、同時に使う全組を指定して検査します。設定変更時も繰り返します。

このディレクトリで実行します。Bash、Docker、`config --no-env-resolution` を使える Compose、
この検査機能を含むローカルの `muse-discord-bridge:local` イメージが必要です。

```bash
# 名前付きの 2 組。設定ファイルは /etc/muse-discord-bridge/a.env と b.env
sudo bash check-instances.sh a b

# 既存の単体構成 (/etc/muse-discord-bridge/env) に名前付きの b を加える場合
sudo bash check-instances.sh --include-default b
```

名前は英小文字・数字で始め、英小文字・数字・ハイフンで 32 文字以内とします。
`--include-default` は先頭だけに指定できます。設定ファイルは root 所有、0600 または 0400 の
通常ファイルにします。シンボリックリンクやハードリンクを使わず、各組に専用のファイルを用意します。
検査は作業ディレクトリの `.env` や `COMPOSE_ENV_FILES` を読みません。各設定ファイルには
シェル変数の展開に依存しない値を直接設定してください。

## 結果の読み方

成功すると `OK` と組数を表示し、終了コードは 0 になります。失敗時には設定を直して再検査します。
`project 1` は最初の引数で、`--include-default` がある場合は単体構成です。
設定値・トークン・名前は表示しません。

| 表示 | 確認すること |
|---|---|
| `duplicate instance`、`duplicate forum`、`duplicate bot token` | それぞれ別の名前・フォーラム・Bot を割り当てます。許可リストは同じ人を含めても構いません |
| `env_file`、`permissions` | 読み込む設定ファイルの場所と所有者・権限・リンクを確認します |
| `check project` | 単体用と複数用の Compose、DB、ソケット、ペアリング状態、ホームの各ボリュームを照合します |
| `BRIDGE_REBIND_FORUM` | DB 取り違えを防ぐため、一時的な紐付け変更が済んだらこの指定を外します |
| `WARNING` | `BRIDGE_ALLOW_EVERYONE` が有効です。検査は続きます。全投稿者に Muse の操作を許す設定か確認します |
| `check Compose version` | Compose の版、設定ファイルの有無と構文、イメージの版を確認します。Compose 自身の診断には設定値が含まれることがあるため、検査では表示を抑えています |

## 検査する範囲

Compose のテンプレートと展開結果を既存の Bot 設定検査に渡します。トークンを含むデータは
パイプから一時コンテナの標準入力に渡し、ファイルや引数に残しません。このコンテナは
外部通信なし、読み取り専用、ホストのボリュームをマウントせずに動きます。検証用の別タグを
使う場合は `sudo env BRIDGE_CHECK_IMAGE=muse-discord-bridge:test bash check-instances.sh a b`
のように、自分でビルドした信頼できるイメージを指定します。

稼働中の Bot や DB、ペアリングは変更しません。指定しなかった組、実際の Bot の身元・権限、
フォーラムの所属、ペアリングの相手、既存 DB の中身は検査できません。起動後は各フォーラムから
テスト投稿し、返信が元のスレッドにだけ 1 件届くことを確認します。
