# mpd_receipt: MPD218 で duck の気分を変えて、にっき (レシート) を持ち帰る

展示用 (W57 仕様、W58 実装)。体験者は 60 秒 MPD218 を叩く。duck は、その気分で首を振り、耳を動かし、目を変え、係が許可していればゆっくり歩く。終わると「duck の にっき」(レシート案 B) が出る。

```mermaid
flowchart LR
  MPD[MPD218] -->|USB MIDI| R
  subgraph L[ブースの Linux ラップトップ]
    R[mpd_receipt<br/>気分のエンジン・記録] --> W[画面 :8094]
    R --> S[(スプール)] --> P[印刷係]
  end
  P -->|HTTP| SV[phomemo serve :8095] -->|BLE| T02
  P -.->|serve が無いとき| CLI[phomemo print] -.-> T02
  W -->|kiosk| MON[1920x720 の 2 枚目]
  R -->|UDP 20 Hz :8093| PI[duck: walk loop<br/>network_commands]
  PI -->|telemetry| PS[pi_stream :8091] -->|state.json + 64x64| R
```

- 体験者は直接操縦しない。パッドは気分・仕草・表情、ノブはパラメータ。安全の要は duck 側 (`mini_bdx_runtime/network_commands.py`) にある。
- 印刷は体験と切り離している。終わった体験はディスクの行列に入り、印刷係が順に出す。体験は印刷の終わりを待たない。
- ラップトップ側は Python と uv だけ (Runtime の依存は入れない)。画面のサーバは標準ライブラリだけ。

## duck 側 (Runtime) の設定

`~/duck_config.json` に足す。既定はオフで、オフなら今までと何も変わらない。

```json
"network_commands": {"enabled": true, "port": 8093, "max_head_rate": 1.0}
```

歩行スクリプトは `--telemetry 127.0.0.1:8092` 付きで動かし、`pi_stream` も動かす (duck_vision の README)。

| 項目 | 内容 |
| --- | --- |
| 体験者用の上限 | 前進 0〜0.08 m/s、後退・横移動は 0、旋回 ±0.5 rad/s、頭はゲームパッドの範囲の 60% (neck_pitch はゲームパッドも動かさないので 0)、`phase_frequency_factor` 1.0〜1.15 |
| 頭の速さ | 各軸 `max_head_rate` rad/s まで (`command_ramp` は頭を素通しするため) |
| watchdog | 0.5 秒届かなければ中立。歩行は減速ランプで止まる |
| 係の優先 | ゲームパッドに中立でない入力 (スティック・トリガ・ボタン) があれば、その後 2 秒はゲームパッドだけ。A (一時停止) はゲームパッドだけ |
| 歩行の許可 | ゲームパッドの Y。有効にすると首モードで始まり (体験者は首だけ)、Y で歩行モードにすると体験者の歩き方も効く。ネットワークからは許可できない |
| コントローラが切れたとき | 切断 (電池・電波) か watchdog の発火で、首モードに戻して歩行の許可を落とし、ネットワークの指令とイベントも無視する (一時停止できる人がいないため)。つながり直しても、係がもう一度 Y を押すまで歩かない。コントローラ無し (`--no-commands`) で動かしたときも、ネットワークの指令は首も含めて完全に無視する |
| 一時停止 | A (ゲームパッド) だけ。ネットワークからは一時停止も解除もできない |
| 壊れた・大量のパケット | seq・イベントの id は有限の整数、指令・耳・イベントの数値は有限のものだけ受ける。それ以外は捨てる。1 周期に読むのは 64 個まで (解析は新しい 8 個)。内部で例外が起きても中立 (歩行 0、頭はその場) で歩行ループを続ける |
| イベント | 目 (blink/on/off と間隔)・光・鳴く・仕草 (仕草は頭の指令で動き、イベントは記録だけ)。同じ種類は 1 秒に 1 回 |
| telemetry | `source` (gamepad / network / idle)・`walk_allowed`・`events` (直近 8 件、id 付き) を足す |

送る中身 (UDP、20 Hz):

```json
{"v": 1, "seq": 812, "cmd": [0.05, 0, 0.1, 0, 0.04, -0.2, 0],
 "pff": 1.05, "ears": [0.2, 0.8], "events": [{"id": 17, "type": "eyes", "mode": "on"}]}
```

イベントは 0.3 秒のあいだ毎回の送信に載せ (UDP の取りこぼし対策)、duck は id で 1 回だけ実行する。

## ブース側 (ccity: Ubuntu 22.04)

```sh
cd ~/w58/runtime                       # このリポジトリ (v2_iji) の作業コピー
tools/mpd_receipt/run.sh --duck ducktronics.local --printer-device 08:B1:63:AD:C5:CD \
    --phomemo ~/phomemo-w58/phomemo --pet ~/.codex/pets/ducktronics
tools/mpd_receipt/kiosk.sh             # 2 枚目 (+1920+0) に全画面
```

- `run.sh` は `uv run --no-project` で mido・python-rtmidi・pillow・numpy だけを入れて動かす。
- `kiosk.sh` は Chrome を `/tmp/mpd-receipt-kiosk` の使い捨てプロファイルで開く。ユーザーの Chrome の設定は変えない。ssh からでも動く。位置は `KIOSK_X`/`KIOSK_Y` (既定 1920,0。`xrandr` で確かめる)。
- 印刷は `--serve` (既定 `http://127.0.0.1:8095`、`phomemo serve`) を優先する。答えなければ `phomemo print --device` を、5 秒・15 秒あけて最大 3 回試す。`--printer file:DIR` で紙を使わずにリハーサルできる (DIR にレイアウト JSON と PNG)。
- データは `--data-dir` (既定 `~/mpd_receipt`): `spool/`、`midi.jsonl`、`booth.log`。
- カメラは横向きに付いているので、フレームを時計回りに `--camera-rotate` 度 (0/90/180/270、既定 90。duck_vision の `rot` と同じ) 回してから、画面とレシートに使う。点の並びはフレームの実際の大きさ (一辺 64 まで) で決め、引き伸ばさない。実機のカメラは 64×64 を送る (pi_stream は 64×48 を頼むが、MJPEG は正方形で出てくる): 画面は 7 px の点で 448×448、レシートは 320×320。64×48 なら画面 576×432・レシート 320×240、48×64 なら 336×448・240×320。

### 画面と係のキー

左: duck から見た 64×48 と今の気分。中央: 叩いた記録 (7 段)・残り時間・回数。右: パッドの割り当て (叩いたパッドが光る。一番上の段は許可が無いと暗い)。下の 1 行は係向け (duck・MIDI・プリンタの状態と警告)。

| キー | 動作 |
| --- | --- |
| M | MIDI モニタ。届いた note/CC をそのまま、意味と一緒に出す (`midi.jsonl` にも全部残る) |
| R | 印刷に失敗した番号を印刷し直す (失敗した番号は 3 分ごとにも自動で再試行する) |
| E | 今の演奏をここで終える |
| F | 全画面の切り替え |

警告 (下の行の右、オレンジ): プリンタにつながらない、電池 20% 未満、紙が無い、ふたが開いている、熱い、あとで渡す番号、duck の状態が来ない、MPD218 が無い。

### 体験の流れ

待機 (首をゆっくり見回す) → 最初のパッドで演奏 60 秒 (残り 10 秒で目を速く点滅) → 60 秒か 10 秒無操作で終わり → レシートを行列に入れておじぎ → 8 秒の受け渡し表示 → 待機。

- 受け渡し表示: すぐ出せるときは「No.0042 の にっきを かいてるよ」。前に行列があるか失敗したときは「No.0042 は あとで わたすね」。
- duck が一時停止・転倒中 (加速度が 55° 以上傾いて 0.3 秒) は縮退: 目・耳・音のパッドだけ効く。演奏は続き、レシートも出る。
- 歩いた距離は、duck が実行した指令 (telemetry の `cmd`) を積分した推定値。

## パッドとノブ (`mpd218.json`)

| パッド (下の段から) | 1 | 2 | 3 | 4 |
| --- | --- | --- | --- | --- |
| 4 段目 歩き方 (許可時) | てくてく | くるくる | じっと | きまぐれ |
| 3 段目 表情 | め (blink→on→off) | みみ (ぴょこ) | ひかり | なく |
| 2 段目 仕草 (2 秒) | うなずく | みまわす | かしげる | おじぎ |
| 1 段目 気分 (8 秒で戻る) | うれしい | ねむい | きょうみ | びっくり |

ノブ: 元気 (CC 3、前進の上限)・好奇心 (CC 9、首の振り)・気まぐれ (CC 12、旋回のゆらぎ)・仕草の大きさ (CC 13)・テンポ (CC 14、pff)・まばたき (CC 15、1〜4 秒)。同じパッドは 1 秒のクールダウン。

番号は electroworld の midi-map.json と同じ初期値。12-04 に ccity の実機で、パッドは ch10 の note 36〜51 (36・37・40・41・43〜51 を確認)、ノブは CC 14 (ch1) が届いた。残りは M のモニタで確かめ、違えば `mpd218.json` を直す。

## レシート (案 B)

`receipt.py` が phomemo のレイアウト JSON を作る。画像は `base64://` の PNG で埋め込むので、JSON 1 つで serve にも CLI にも渡せる。見本はハブの `local/mpd-receipt-20261204/b-diary.json`。

- 1 コマは `pi_stream` の 64×48 (演奏の真ん中に近いもの)。メモリにだけ持ち、行列の JSON に入るのは印刷するまで。印刷した後の `spool/done/` には回数・距離などの数字だけを残す (画像は消す)。カメラが無いときは pet の顔 (`--pet`、無ければ描いた顔) で、見出しは「きょうの duck」になる。
- 番号は通し番号だけ。個人の情報は載せない。

## リハーサル (duck もプリンタも無しで)

```sh
tools/mpd_receipt/run.sh fake_runtime --walk --script "pause@40-50"   # 偽の duck (本物の CommandArbiter)
tools/mpd_receipt/run.sh --duck 127.0.0.1 --pi http://127.0.0.1:8091 --serve "" \
    --printer file:/tmp/receipts --midi-port MPD218,mpd-fake
tools/mpd_receipt/run.sh fake_midi --seconds 40                      # 偽の MPD218 (仮想 MIDI ポート)
```

`--midi-port` はカンマ区切りで複数のポートを同時に聞ける (実機を挿したまま偽の演奏を流せる)。

## テスト

```sh
uv run pytest tests/mpd_receipt tests/runtime/test_network_commands.py tests/runtime/test_walk_network_commands.py
```
