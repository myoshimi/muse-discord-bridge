# musegadget もコンテナで動かす (例)

> **実機の Muse では試していません。** ペアリングしていない状態で、イメージの作成、`musegadget run` の
> 起動、ボットのコンテナからのソケット接続、コマンドの権限 (`muse` アカウントへの切り替え) までを
> 確かめただけです。ペアリングと Muse との接続は、利用者が試すことになります。理由と、確かめた範囲は
> `docs/research/2026-12-16-musegadget-in-docker.md` にあります。

musegadget (Muse Gadget SDK の Linux 版) とボットを、どちらもコンテナで動かします。Muse がコマンド
(`system.run`・`file.read`・`file.write`) を実行できる範囲が、musegadget のコンテナの中に限られます。

- **閉じ込められるもの**: ホストのファイル・プロセス・アカウント。Muse のコマンドはコンテナの中の
  `muse` アカウント (sudo 無し) で動きます
- **閉じ込められないもの**: ネットワーク。Muse のコマンドは、ホストの LAN や、ホストが開いている
  ポートに届きます。絞るならホストのファイアウォールで絞ります

## ファイル

- `Dockerfile`: musegadget のイメージ。SDK はコミットで固定 (`MUSEGADGET_COMMIT`)。資格情報は入れません
- `compose.yaml`: musegadget とボットの 2 つのサービス。ソケットは名前付きボリューム
  (`musegadget-socket`) で共有し、ホストのディレクトリは使いません

## 始める前に

- このディレクトリの `compose.yaml` は、`deploy/docker/compose.yaml` (ホストの musegadget を使う版) の
  **代わり**です。同時に動かしません。動かしていたら、そちらのディレクトリで `sudo docker compose down`
  します (`-v` は付けません。データベースのボリュームはこちらでも使います)
- **同じペアリングを同時に使えるのは 1 か所だけです。** ホストに musegadget を入れているなら、
  下の「方法 C」で移すか、ホスト側を止めたままにします
- 用意するもの: [gadgets.muse.ai](https://gadgets.muse.ai) の SDK トークン、Muse のアプリ、
  ボットの設定 (リポジトリの README の「設定」。`/etc/muse-discord-bridge/env` に置きます)、rootful の Docker
- ペアリングには Bluetooth LE が要ります。方法 A では、まだ Muse のガジェットになっていない、
  Bluetooth のある Linux マシンを 1 台使います

コマンドはすべてこのディレクトリで、管理用のアカウントから実行します。

## 1. イメージを作る

```sh
sudo docker compose build
```

## 2. SDK トークンを状態のボリュームに入れる

画面に出さず、イメージにも環境変数にも入れずに、ボリュームの `sdk_token` (root だけが読める) に書きます。

```sh
read -rs SDK_TOKEN    # 貼り付けて Enter
printf '%s\n' "$SDK_TOKEN" | sudo docker compose run --rm -T --no-deps --entrypoint sh \
    musegadget -c 'umask 077 && cat > /var/lib/musegadget/sdk_token'
unset SDK_TOKEN
sudo docker compose run --rm --no-deps musegadget info
```

`info` は `SDK token: 48 chars, sha256 ...` と `paired: no` を表示します。このときに機器の識別子
(`identity.json`) ができます。BLE 名 (`MuseGadgetXXXXXX`) を控えておきます。

## 3. ペアリングする

どれか 1 つを選びます。

### 方法 A: Bluetooth のある別のマシンでペアリングして、状態を移す (勧める方法)

SDK の文書 `linux/docs/raspberry-pi-2-headless.md` の手順を、「Pi」をこのコンテナに置き換えて行います。

1. ペアリング用のマシンで、コンテナの識別子と SDK トークンを受け取ります。ペアリング用のマシンに
   `/var/lib/musegadget` があってはいけません (`mkdir` が失敗して止まります)

   ```sh
   sudo mkdir -m 0700 /var/lib/musegadget &&
   ssh USER@DOCKER-HOST 'cd /path/to/muse-discord-bridge/deploy/docker/musegadget &&
       sudo docker compose run --rm -T --no-deps --entrypoint tar musegadget \
           -C /var/lib/musegadget -cf - identity.json sdk_token' \
     | sudo tar -C /var/lib/musegadget -xf -
   ```

2. ペアリング用のマシンで SDK を入れ、アプリでペアリングします (SDK の文書の
   「Pair on the machine with Bluetooth」)。`sudo musegadget info` が `paired: yes` になったら、
   そのマシンのサービスを止めます

   ```sh
   sudo systemctl disable --now musegadget
   ```

3. Docker のホストで、3 つのファイルをボリュームに戻します

   ```sh
   ssh USER@PAIRING-HOST 'sudo tar -C /var/lib/musegadget -cf - identity.json pairing.json sdk_token' \
     | sudo docker compose run --rm -T --no-deps --entrypoint tar musegadget -C /var/lib/musegadget -xf -
   ```

4. 「4. 起動する」で `registered with the Muse` を確かめてから、ペアリング用のマシンでペアリングを
   消します (Muse には知らせないので、コンテナはペアリングされたままです)

   ```sh
   sudo musegadget unpair
   ```

ペアリングし直すときは、ペアリング用のマシンでもう一度 `sudo musegadget pair` を実行し、2〜4 を
繰り返します。

### 方法 B: コンテナからホストの Bluetooth を使う (試していない)

ホストの BlueZ を D-Bus 越しに使います。**D-Bus のソケットを渡したコンテナは、ホストの root とほぼ
同じことができます。** この 1 回だけに限り、ふだんの `run` には渡しません。

- ホストの `/etc/bluetooth/main.conf` に `[GATT] ExchangeMTU = 256` が要ります (SDK のインストーラが
  ふだん設定するもの)。変えたら bluetoothd を再起動します
- アダプタが rfkill でブロックされていると失敗します。`pair` はアダプタの電源を入れますが、
  rfkill は解除しません
- ホストで別の `musegadget pair` を同時に動かしません

```sh
sudo docker compose run --rm --no-deps \
    -v /run/dbus/system_bus_socket:/run/dbus/system_bus_socket \
    musegadget pair
```

AppArmor のホストで D-Bus につながらないときは `--security-opt apparmor=unconfined` が要るかもしれません。
rootless の Docker では、BlueZ がコンテナの root を root と認めないので、この方法は使えない見込みです。

### 方法 C: ホストに入れた musegadget のペアリングを移す

ホストの musegadget を止めてから、その 3 つのファイルをボリュームに移します。

```sh
sudo systemctl disable --now musegadget
sudo tar -C /var/lib/musegadget -cf - identity.json pairing.json sdk_token \
  | sudo docker compose run --rm -T --no-deps --entrypoint tar musegadget -C /var/lib/musegadget -xf -
```

2 で作った識別子は、このとき上書きされます (2 は飛ばしてもかまいません)。「4. 起動する」で
`registered with the Muse` を確かめてから、ホスト側のペアリングを消します。

```sh
sudo musegadget unpair      # ホストの pairing.json だけを消す。Muse には知らせない
```

ホストから musegadget を外すなら、SDK のインストーラで `bash install.sh --uninstall --purge` を
実行します。`--purge` で、ホストに残った識別子と SDK トークンも消えます (コンテナのボリュームに
写してあるので困りません)。

## 4. 起動する

```sh
sudo docker compose up -d
sudo docker compose logs -f musegadget
```

うまくいけば、`commands run as muse`、`Noise session established`、`sent link.register`、
`registered with the Muse` が出ます。`not paired` のままなら、3 に戻ります。

## 5. 確かめる

- Muse のアプリで「`hostname` と `id` を実行して」と頼みます。`hostname` はコンテナの ID
  (ホストの名前ではない)、`id` は `uid=10002(muse)` を返すはずです
- フォーラムに投稿して、ボットがサイドチャットに転送し、返事が戻ることを確かめます
  (ボットのログは `sudo docker compose logs -f bridge`)

`musegadget doctor` は、コンテナでは「Service」が必ず FAIL になります (systemd を前提にしているため)。
ヘルスチェックには使わず、ログで判断します。

## 運用

- **ボリュームを消さない。** `musegadget-state` を消すと、ペアリングし直しになります。`docker compose down`
  に `-v` を付けません
- **SDK を上げる**: `Dockerfile` の `MUSEGADGET_COMMIT` を変え、SDK の変更を読んでから
  `sudo docker compose up -d --build`。再起動で、そのとき実行中のコマンドは止まります
- **Muse に使わせたいコマンドを足す**: `Dockerfile` の 2 つ目の `apt-get install` に足して作り直します。
  `muse` はパッケージを入れられません。Muse が作ったファイルは `muse-home` ボリュームに残ります
- **持ち主のコマンド** (`/etc/musegadget/commands.d/*.json`): イメージに入れるか、root が持ち主で
  グループと他人が書けないファイルを読み取り専用でマウントします (SDK の README の
  「Add your own commands」)
