# 調査: musegadget をコンテナで動かし、Muse のシェルをコンテナに閉じ込められるか

- 日付: 2026-12-16
- 対象 Issue: #63
- 例: `deploy/docker/musegadget/` (`Dockerfile`、`compose.yaml`、`README.md`)。既存ペアリングの移行 (方法 C) を実機で確認
- 表記: **[確認]** は一次資料 (SDK のコードと文書) で確かめたこと。**[試験]** はコンテナで
  実際に動かして確かめたこと。**[推測]** はそこからの推論。出典は末尾の番号 ([S1] など) で示す

## 結論

1. **既存のペアリングを移して実機に接続できた。** `musegadget run` が実行時に要るのは、状態のディレクトリ・ソケットの
   ディレクトリ・外向きの HTTPS/WSS だけで、Bluetooth (BlueZ と D-Bus) はペアリングのときしか使わない
   [確認]。SDK にはコンテナで PID 1 として動くための処理 (`reaper.py`) がすでにある [確認]。
   ペアリング前に、イメージの作成、`run` の起動、ボットのコンテナからの共有ボリューム越しの
   ソケット接続、`muse` アカウントへの権限の切り替えまでを、権限を絞ったコンテナで確かめた [試験]
2. **閉じ込められるのはファイルとプロセスで、ネットワークは閉じ込められない。** Muse のコマンドは
   コンテナの中の `muse` アカウントで動くので、ホストのファイル・プロセス・アカウントには届かない。
   一方、コマンドは musegadget と同じネットワークを使うので、ホストの LAN や、ホストの公開している
   ポートには、ホストに入れたときと同じように届く [確認・推測]
3. **ペアリングは、Bluetooth のある別のマシンで行い、3 つのファイルをボリュームに移すのが確実。**
   これは SDK の文書にある手順 (Raspberry Pi 2 の例) をそのまま使える [確認]。コンテナからホストの
   BlueZ を D-Bus 越しに使う方法は試していない。D-Bus のソケットを渡すと、そのコンテナの root は
   ホストの system bus に UID 0 としてつながるので、ホストの root と同じになる [推測]
4. **既存の機器なら方法 C で移す。** ホストに入れた
   musegadget から移す場合は、ホスト側を止めてから状態を移す。同じペアリングを使えるのは 1 か所だけ。
   切り戻しが不要になったら、ホスト側の `pairing.json` を消す。新しい機器としてペアリングする場合も、ホストの
   musegadget は止めて外し、Muse のアプリから古い機器を消す。残すと Muse はホストでもシェルを使えるままで、
   閉じ込めの意味が無い (「推奨」)

## 調べたこと

- `facebookincubator/muse-gadget-sdk` の `main` (コミット `5e01115`、2026-12-14) の
  `linux/src/musegadget/` (`cli.py`、`config.py`、`executor.py`、`fileops.py`、`service.py`、`reaper.py`、
  `pair.py`、`ble_server.py`、`doctor.py`、`commands.py`、`data/musegadget.service`)、
  `linux/README.md`、`linux/AGENTS.md`、`linux/docs/raspberry-pi-2-headless.md` [S1]–[S4]
- Gadget SDK Terms [S5]
- ペアリング無しのコンテナでの試験 (「コンテナで確かめたこと」)。資格情報は使っていない。SDK トークンの
  試験には、形式だけ正しい乱数の文字列を使った

## 1. musegadget が実行時に要るもの

| 項目 | 内容 | 根拠 |
|---|---|---|
| 動かすアカウント | root。資格情報を持つのはサービスで、コマンドは `--run-as` (`MUSEGADGET_RUN_AS`) のアカウントに切り替えて動かす。root で動かすときは `--run-as` が必須。root 以外で動かすと、コマンドはサービスと同じアカウントで動き、資格情報も読めてしまう | [確認] `cli.py` の `cmd_run`、`executor.py` の `_child_options`、`data/musegadget.service` |
| 状態 (`MUSEGADGET_STATE_DIR`、既定 `/var/lib/musegadget`) | `identity.json` (機器の識別子。ペアリングを外しても残る)、`pairing.json` (機器のトークン)、`sdk_token`、ほかに `error_report.json` と `.owner.lock` など。サービスが書き込む (トークンの更新、実行の記録) ので書き込みできること。ファイルは 0600、ディレクトリは 0700 | [確認] `config.py`、[S3] の Run and debug |
| ソケット (`MUSEGADGET_SOCKET`、既定 `/run/musegadget/musegadget.sock`) | 起動のたびに消して作り直し、`root:<run-as の主グループ>`、0660 にする。親ディレクトリは無ければ 0755 で作る | [確認] `service.py` の `serve_local` |
| SDK トークン | ペアリングのときに要る。実行中もトークンの更新 (`refresh`) で送るので、`run` にも要る。`MUSEGADGET_SDK_TOKEN` か状態の `sdk_token` から読む | [確認] `config.sdk_token`、`service.py`、`muse_api.py` |
| ネットワーク | ペアリングした後は `https://api.muse.ai` (VM の一覧、トークンの更新) と `wss://<noise_host>/v1/noise` だけ。HTTP の CONNECT プロキシも使える。ペアリングしていない間は外に出ず、30 秒ごとに `pairing.json` を見直すだけ | [確認] `service.py` の `Service.run`、[S2] の Behind a proxy、[S4] |
| TLS | システムの信頼ストアを使う。侵害された 2 つのルート CA を信頼していると、起動しない (終了コード 78)。退役した 2 つは警告だけ | [確認] `tls.py`、[S2] の Root CAs |
| Bluetooth (BlueZ、D-Bus) | `pair` のときだけ。`dbus` と `gi` は `pair` の中でしか import しないので、`run` には要らない | [確認] `pair.py` (`ble_server` を関数の中で import)、`doctor.py` (Bluetooth は WARN 止まり) |
| PID 1 | PID 1 で動いていると、孤児になった子プロセスを回収するスレッドを動かす。`exec musegadget run` をコンテナの入口にする前提で書かれている | [確認] `reaper.py`、[試験] ログに `running as PID 1` |
| サービス管理 | 要らない。`musegadget doctor` の「Service」は systemd・OpenRC・dinit を前提にしているので、コンテナでは必ず FAIL になり、`doctor` の終了コードは 1 になる。ヘルスチェックには使えない | [確認] `doctor.py`、[試験] |

## 2. `system.run` などのコマンドの動き方

- **アカウント**: `--run-as` のアカウントの UID・GID・補助グループに切り替えてから動かす。サービスが root で、
  `--run-as` が root 以外のときだけ切り替える [確認] `executor.py`
- **環境変数**: 次の 5 つだけを渡し、サービスの環境は引き継がない。`HOME` (アカウントのホーム)、`USER`、
  `LOGNAME`、`PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`、`LANG`
  (サービスの `LANG`、無ければ `C.UTF-8`)。だから `MUSEGADGET_SDK_TOKEN` を環境変数で渡しても、
  コマンドからは見えない [確認・試験]
- **実行のしかた**: `/bin/bash -c <コマンド>`。作業ディレクトリは指定が無ければアカウントのホーム。
  新しいセッションで動かし、時間切れ (既定 120 秒、最大 600 秒) ならプロセスグループごと SIGKILL する。
  出力は 96 KiB まで。同時に 4 つまで [確認] `executor.py`、[S2]
- **`file.read` / `file.write`**: 同じアカウント・同じ環境の子プロセス (`python -m musegadget.fileops`) で行う
  [確認]。だから、そのアカウントが読めないファイルは読めない [試験]
- **持ち主のコマンド** (`/etc/musegadget/commands.d/*.json`): `system.run` と同じアカウントで、シェル無しで動く
  [確認] [S2]
- **作業ディレクトリへの移動は、切り替えの前に root で行う。** Python の `subprocess` は `cwd` への移動を
  UID の切り替えより先に行う。CAP_DAC_OVERRIDE などを外したコンテナでは、root が `muse` の 0700 の
  ホームに入れず、すべてのコマンドが `Permission denied: '/home/muse'` で失敗した。0755 なら動いた [試験]。
  例のイメージはホームを 0755 にしている。Muse が `cwd` に自分で作った 0700 のディレクトリを指定した
  ときも、同じ理由で始まらなかった [試験]。コマンドの中で `cd` すれば入れる [試験]

## 3. ペアリングと状態の移し方

SDK の文書が示している事実 [S4]:

- Bluetooth LE はペアリングの最初のやりとりにしか使わない。`pairing.json` ができた後は
  `wss://<noise_host>/v1/noise` でつながる
- ペアリングは `identity.json` の機器に結び付き、BLE のやりとりをしたマシンには結び付かない
- だから、Bluetooth のあるマシンでペアリングし、`identity.json`・`pairing.json`・`sdk_token` を
  別のマシンに移せば、そちらで動く
- 同じペアリングを同時に持てるのは 1 か所だけ。ペアリングしたマシンのサービスを動かしたままにすると、
  同じ機器の制御のセッションが 2 つになる
- ペアリングに使うマシンは、すでに Muse のガジェットになっていないものを使う (識別子を上書きすると、
  そのガジェットの識別子が置き換わり、古いペアリングが残る)
- 移した先で登録できたら、ペアリングしたマシンで `musegadget unpair` を実行して `pairing.json` を消す。
  Muse には知らせないので、移した先はペアリングされたまま
- ペアリングし直すときは、またそのマシンが要る

これに沿った 3 つの方法を `deploy/docker/musegadget/README.md` に書いた。

| 方法 | 内容 | 状態 |
|---|---|---|
| A. 別のマシンでペアリングして移す | ボリュームで作った `identity.json` と `sdk_token` をペアリング用のマシンに渡し、そこで `install.sh` を実行してペアリングし、止めてから 3 つのファイルをボリュームに戻す | SDK の文書どおり。この構成では試していない |
| B. コンテナからホストの BlueZ を使う | `docker compose run` のときだけ `/run/dbus/system_bus_socket` を渡して `musegadget pair` | 試していない。下の注意を参照 |
| C. ホストに入れた musegadget のペアリングを移す | ホストのサービスを止めて無効にしてから、3 つのファイルをボリュームに移す | 登録・送受信・再起動を実機で確認 (4 章) |

方法 B について分かっていること:

- `pair` は D-Bus の system bus で BlueZ の既定のアダプタを探し、`Powered` を true にし、GATT サーバと
  広告を登録する。rfkill のブロックは解除しない (解除の方法を表示して `BluetoothUnavailable` で終わる)
  [確認] `ble_server.py`
- ホストの BlueZ に `[GATT] ExchangeMTU = 256` が要る。無いと Android のアプリが Wi-Fi の段で失敗する。
  ふだんは `install.sh` がこれを設定するが、コンテナでは誰も設定しない [確認] [S3] の Pairing、`install.sh`
- ペアリングの間はネットワークにつながっている必要がある (`network.is_online`) [確認]
- 渡した D-Bus のソケットは、rootful の Docker では、コンテナの root を UID 0 として system bus につなぐ。
  system bus は UID 0 にほぼすべてを許すので、BlueZ のほかに systemd も操作でき、たとえば
  `StartTransientUnit` でホストの root として任意のコマンドを動かせる。そのコンテナはホストの root と
  同じになる [推測]。`pair` の 1 回だけに限り、`run` には渡さない
- rootless の Docker や userns-remap では、コンテナの root はホストの root ではないので、BlueZ の
  D-Bus の権限 (root か `bluetooth` グループ) に当たらず、失敗すると見ている [推測]。AppArmor が D-Bus を
  制御しているホストでは、Docker の既定のプロファイルが system bus への接続を止めることがある [推測]

## 4. コンテナで確かめたこと

### ペアリング無し

`deploy/docker/musegadget/` の `Dockerfile` と `compose.yaml` を、別のプロジェクト名とイメージ名、
`network_mode: none` で動かした。試したあと、コンテナ・ボリューム・イメージは消した。

- **イメージ**: Debian trixie の Python 3.13 に、SDK のコミット `5e01115` を入れた (`websockets` は
  SDK の `requirements.lock` でハッシュを固定、`cryptography`・`dbus`・`gi` は Debian のもの)。224 MB
- **`musegadget --help` と `info`**: 動く。`info` は `paired: no`。最初の `info` か `run` で
  `identity.json` ができる
- **`musegadget doctor`**: Pairing と SDK token と Service が FAIL、Bluetooth が WARN
  (`bluetoothctl` が無い)、Muse API TCP が OK (TCP の接続だけで、資格情報は使わない)。
  Root CAs は、Debian の信頼ストアに退役した 2 つが残っているので WARN だった。SDK の README の
  手順でその 2 つを外すと OK になった (イメージに入れた)
- **`musegadget run`**: root で、`cap_drop: ALL` に CHOWN・SETUID・SETGID・KILL だけを足し、
  `no-new-privileges` と読み取り専用のルートで起動できた。ログは `commands run as muse`、
  `running as PID 1; reaping adopted orphan processes`、`accepting messages on ...`、`not paired`
- **ソケット**: `root:10002` (`muse`)、0660 で、共有のボリュームにできた。ボットのコンテナ
  (`group_add: ["10002"]`) からつなぐと、`{"op": "muse_name"}`・`subscribe_chat`・送信のどれにも
  `not connected to the Muse` が返った (ペアリングしていないので正しい)。`group_add` の無いコンテナからは
  `Permission denied`。musegadget のコンテナを再起動しても、ボットのコンテナはそのまま新しいソケットに
  つながった (#20 の bind mount の問題は起きない)
- **コマンドの権限** (`Executor` を直接呼んだ。Muse からは呼んでいない):
  - `system.run` の `id` は `uid=10002(muse) gid=10002(muse) groups=10002(muse)`。環境変数は上の 5 つ
    (と bash が足すもの) だけ。実効ケーパビリティは 0
  - `/var/lib/musegadget` は `system.run` でも `file.read` でも `Permission denied`
  - `/run/musegadget` に書けない。ルートの FS は読み取り専用。ホームと `/tmp` には書ける
  - 時間切れのコマンド (`sleep 30 & sleep 30`、1.5 秒) は、プロセスグループごと止まった
    (`exit_code: -9`、`timed_out: true`)。CAP_KILL があれば足りる
  - コンテナの中で見えるプロセスは musegadget とそのコマンドだけ
- **ホームの権限**: 0700 だとすべてのコマンドが失敗し、0755 だと動いた (2 章)

### 共有ソケットの再現試験 (#54、#63、#86)

`bash deploy/docker/musegadget/test-containers.sh` で、実際の 2 種のイメージを使い、外部通信を
無効にした 2 組を起動した。サービスの代わりに `FakeMusegadget` を動かした。ボットの UID 10001、
補助 GID 10002 で読み取り専用のボリューム越しに接続し、名前の取得、送信の受理、購読を確認した。
片方のサービスだけ再起動しても、同じボットのコンテナから作り直されたソケットに接続できた。

### 既存ペアリングを移した実機試験 (方法 C、2026-12-16)

- DB をバックアップし、旧ボットを停止した。ホストのサービスを停止・無効化してから状態の 3 ファイルを
  名前付きボリュームへコピーした。ホスト側の元の状態は復旧用に残し、サービスは起動していない。
- D-Bus、Docker ソケット、ホストのホームを渡さずに `registered with the Muse` を確認した。
  DB の `quick_check` が成功し、移行前のスレッドとチャットの対応 2 件が一致した。
  本体は Discord Gateway に接続し、メインを含む 3 件を購読した。
- Discord API でテスト用の投稿を作り、一時 DB のブリッジに直接渡した。移行先のソケットから
  実機に送信し、購読した返答 1 件が Webhook から元のスレッドに届いた。通常の Bot 投稿は
  ループ防止のため無視されるので、この試験には人の投稿の Gateway 受信処理は含まない。
- musegadget だけを再起動した。再登録後に、ボットの起動時刻が変わらず 3 件の購読が再開し、
  同じ Muse の名前を取得できた。
- 稼働中に musegadget が機器のトークンを自動更新した。ログで更新を確認してから約 4 秒後に
  Muse への再登録が完了し、約 10 秒後までにメインを含む 3 件の購読が再開した。
  この間、musegadget とボットのどちらも再起動していない。
- コンテナ内の `muse` で UID/GID 10002、有効な capability がゼロ、ペアリング情報を読めないことを
  確認した。Discord 経由のコマンド依頼は本人確認ができず実行されなかった。
  所有者が Muse アプリから依頼したところ、`id -u` が `10002` を返し、`/.dockerenv` の存在も確認できた。

## 5. リスク

### 資格情報をボリュームに置くこと

- `pairing.json` (機器のトークン) と `sdk_token` は、Docker のボリュームの中にある。コンテナの中では
  root だけが読めるが、ホストでは、Docker を使える人 (`docker` グループを含む) と root が読める。
  `docker` グループは root と同じ権限なので、ホストに入れたとき (`/var/lib/musegadget` を root だけが
  読める) と比べて、読める人は実質的に増えない [推測]。ただし、ボリュームのバックアップや
  `docker cp` で、思わぬ場所に写りやすい
- `docker compose down -v` でボリュームを消すと、ペアリングも消える。ペアリングし直すには、
  Bluetooth のあるマシンがまた要る
- SDK トークンを環境変数で渡すと、`docker inspect` で見える。例では状態のボリュームに置く
  (コマンドの子プロセスには環境変数は渡らないので、Muse から見えないことは同じ)
- 規約上、SDK トークンは本人に限られ、ほかの人と共有・公開してはいけない。1 つのトークンに
  結び付けられる機器は 50 台まで [S5]。コンテナで新しい識別子を作ると、Muse からは新しい機器に見え、
  この数に入る [推測]

### 同じペアリングを 2 か所で使うこと

- ホストの musegadget とコンテナの musegadget に同じ `identity.json`・`pairing.json` を置いて両方を
  動かすと、同じ機器のセッションが 2 つになる [S4]。トークンの更新で古いほうのトークンが使えなくなる
  ことも考えられる [推測]
- だから、移すときは先にホスト側を `systemctl disable --now` で止め、移した先で登録できたのを
  確かめ、復旧用のコピーが不要になってからホスト側で `musegadget unpair` を実行する。`deploy/docker/compose.yaml` (ホストの
  ソケットを使う版) とも同時に動かさない
- コンテナを作り直すたびに状態を初期化する作りにすると、そのたびに新しい識別子ができる。状態は
  名前付きボリュームに置き、イメージには入れない

### 閉じ込めで守れるもの

- ホストのファイル: Muse のコマンドに見えるのは、コンテナのイメージ (読み取り専用)、`muse` のホームの
  ボリューム、`/tmp` だけ [試験]
- ホストのプロセスとアカウント: PID 名前空間が別で、ホストのプロセスは見えない。`muse` には sudo が無く、
  実効ケーパビリティも無い [試験]
- 資格情報: コンテナの中でも、`muse` は状態のディレクトリを読めない。ホストに入れたときと同じ [試験]
- ボットの資格情報とデータベース: 別のコンテナにあり、共有するのはソケットのボリュームだけ
- 暴走: `pids_limit`・`mem_limit`・`cpus` で、ホスト全体を巻き込まないようにできる。この制限は
  コンテナ全体 (musegadget と Muse のコマンドの合計) にかかるので、コマンドが使いすぎると musegadget
  自身が止まることもある

### 閉じ込めで守れないもの

- **ネットワーク**: コマンドは musegadget と同じネットワーク名前空間で動く。musegadget が外に
  つながる必要があるので、`network_mode: none` にはできない。Muse は LAN の機器、ホストが Docker の
  ブリッジ側に開いているポート、クラウドのメタデータのエンドポイントなどに届く。絞るなら、
  ホストのファイアウォール (Docker の `DOCKER-USER` チェイン) で、Muse の API とプロキシ以外への
  通信を止める [推測、試していない]
- **カーネル**: コンテナはホストのカーネルを共有する。カーネルの脆弱性を突かれれば出られる。
  `no-new-privileges`、ケーパビリティの削減、読み取り専用のルートで面を減らしている。rootless の
  Docker なら、コンテナの root はホストの root ではなくなる [推測]
- **Muse への送信**: ソケットは `muse` グループに開いているので、Muse のコマンドもソケットにつなぎ、
  Muse に自分でメッセージを送ったり、チャットを購読したりできる。ホストに入れたときと同じ [確認]
- **ペアリングのとき (方法 B)**: D-Bus を渡したコンテナは、ホストの root と同じになる [推測]
- **ホストに残した musegadget**: 方法 A・B は新しい機器を作るので、ホストの musegadget を止めて外さないと、
  Muse はホストでもシェルを使えるまま。どの方法でも、ホストのサービスを止めて無効にし、ペアリングを消し、
  (A・B では) アプリから古い機器を消す
- **SDK を信じること**: musegadget のサービス自体は、コンテナの中で root として動く。SDK に問題があれば
  コンテナの中は守れない。SDK の版はコミットで固定し、上げる前に変更を読む

### 規約

Gadget SDK Terms [S5] (2026-12-16 に読んだ版) には、コンテナや仮想マシンでの利用を許す・禁じる
文言は無かった。上に書いたトークンの扱いと台数の制限はある。利用者自身が読んで判断すること。

## 6. 推奨

1. **ファイルへのアクセスを制限する場合は `deploy/docker/musegadget/` の構成を使う。**
   ファイルの範囲を閉じ込めたいなら、ホストに専用のアカウントを作るより強い。ネットワークは
   閉じ込められないので、LAN の機器を Muse から守りたいなら、ファイアウォールを足す
2. **ペアリングは方法 A か C を使う。** SDK の文書にある形で、ホストの D-Bus を渡さずに済む。
   方法 B は、ペアリングの 1 回だけで、ホストの root を一時的に渡すことを受け入れられるときだけ
3. **ホストの musegadget から移すときは方法 C。** ホスト側を止めて無効にし、3 つのファイルを移し、
   コンテナで `registered with the Muse` を確かめ、復旧用のコピーが不要になってからホスト側で `musegadget unpair` を実行する。
   ホストのボットは止め、このディレクトリの `compose.yaml` に切り替える。データベースのボリュームは
   同じものを使うので、ボットが持つスレッドとサイドチャットの対応は残る。機器が同じなので、前の
   サイドチャットにもそのまま送れる見込み [推測]。方法 A・B で新しい機器にした場合に、前のサイドチャットに
   送れるかは確かめていない
4. **方法 A・B でも、ホストの musegadget は外す。** `systemctl disable --now musegadget`、
   `musegadget unpair` (か `install.sh --uninstall --purge`)、アプリからホストの機器を消す。
   残すと、閉じ込めた意味が無い
5. **同じアカウントの旧ボットと新ボットを同時に動かさない。** 例のボットのコンテナ名は、`deploy/docker/compose.yaml` と同じ
   `muse-discord-bridge` にしてあるので、あちらのコンテナが残っている間は Docker がこちらを作らない

## 確かめていないこと

- 新しいペアリング (方法 A・B、[#100](https://github.com/myoshimi/muse-discord-bridge/issues/100))、方法 C で移行した既存のサイドチャットへの追送
- コンテナからホストの BlueZ で BLE の広告ができるか (方法 B)。AppArmor と rootless Docker での振る舞い
- 新しい機器 (方法 A・B) から、前の機器で作ったサイドチャットに送れるか
- Muse が `system.run` で使いたがるコマンドが、最小のイメージにそろっているか。足りなければ
  `Dockerfile` の `apt-get install` に足す (`muse` はパッケージを入れられない)
- 音声・ビデオ通話 (`voice-call`) はこの例の対象外

## 出典

- [S1] facebookincubator/muse-gadget-sdk、コミット `5e01115` (2026-12-14)、`linux/src/musegadget/`
  <https://github.com/facebookincubator/muse-gadget-sdk/tree/5e011153dca517d7f75ac530ab868f083f38880d/linux/src/musegadget>
- [S2] 同 `linux/README.md` (Install、Behind a proxy、What Muse can do、Hack and extend it、
  Add your own commands、Manage it、Root CAs)
- [S3] 同 `linux/AGENTS.md` (What this is、Run and debug、Pairing、Building a gadget)
- [S4] 同 `linux/docs/raspberry-pi-2-headless.md` (Why a board without Bluetooth works、
  Pair on the machine with Bluetooth、Move the pairing to the Pi、Limitations)
- [S5] Gadget SDK Terms <https://gadgets.muse.ai/sdk-terms> (2026-12-16 閲覧)
