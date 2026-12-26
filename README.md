# Maya ポータブル・レンダーファーム

Windows の Maya 2025 / 2026 / 2027 と Arnold を使う、共有フォルダ型のレンダーファームです。複数PCが同じキューから別々のジョブを取得します。USBに梱包したコピーは、ネットワークのないPCでも独立したキューとして動作します。GUIは日本語、操作用のWebサーバーやデータベースは不要です。

このREADMEは**現行実装の操作手順**です。試験内容と未検証項目は [VALIDATION.md](VALIDATION.md)、GitHub公開時の除外対象と開発手順は [CONTRIBUTING.md](CONTRIBUTING.md) を参照してください。

## 1. 必要なものと起動

- Windows PCに Maya 2025、2026、2027 のいずれかと Arnold（MtoA）をインストールします。ジョブ投入時のMaya版指定は既定で「指定しない」です。未指定なら対応版を持つPCが取得し、初回取得後は途中画像の混在を防ぐため、そのジョブの実行版を維持します。プラグインはインストールと読み込み可否を確認し、バージョンの一致は要求しません。GPUレンダーには対応するGPU・ドライバー・Arnoldの利用環境も必要です。
- ファームのフォルダを、使うPCすべてが読み書きできる共有先に置きます。USB運用ではUSB上の梱包先を使います。ドライブ文字に依存しないよう、プログラムは起動ファイルの場所を基準にパスを解決します。
- [起動.cmd](起動.cmd) をダブルクリックします。[start.cmd](start.cmd) も同じです。通常はインストール済みの最新対応版の `mayapy.exe` と付属PySide6でGUIが開きます。特定版のGUIを使うなら `start.cmd -MayaVersion 2025` のように指定します。非標準のインストール先は「設定」でPCごとに指定できます。
- 「PCの状態 → 環境診断」で利用可能なMaya、Arnold、プラグイン、画像検証ツール、後処理環境を確認します。これはシーンの全レンダリング試験ではありません。診断の実装は [farm/worker.py](farm/worker.py) の `diagnose`、Maya側は [farm/maya_entry.py](farm/maya_entry.py) です。

GUIとワーカーは別プロセスです。**GUIを閉じてもワーカーとレンダリングは続きます。** ワーカーを起動するには「PCの状態 → このPCで処理開始」を押します。2台目以降も同じ共有フォルダから起動し、各PCで同じ操作をします。停止は「このPCをフレーム後に停止」を使い、PC状態に停止が表示されたことを確認します。キューが空でもワーカーは次の投入を待ちます。

プログラムを更新した場合は、ダッシュボードを開き直し、各PCのワーカーも安全に停止して起動し直してください。既に動作中のワーカーは読み込んだ旧コードのまま処理を続けます。

## 2. Mayaプロジェクトの配置と登録

推奨はファームルート内の `projects/<作品名>/` に、`workspace.mel`、`scenes/`、`sourceimages/`、参照シーン、キャッシュ等を**Mayaプロジェクトの構成のまま**配置する方法です。別の共有フォルダの既存プロジェクトを直接登録することもできます。その場合はすべてのワーカーPCから同じ素材へアクセスできるようにしてください。`data/` と `workers/` にプロジェクトを置かないでください。

```text
render_farm/
  起動.cmd
  projects/
    作品A/
      workspace.mel
      scenes/shot071/shot071.mb
      scenes/shot071/History/shot071_20240101.mb
      sourceimages/
      assets/
```

「シーン一覧 → プロジェクトを登録」で **`workspace.mel` のあるフォルダ**とMaya版を選択します。配置や登録だけではシーン一覧の調査・キュー投入は行いません。登録後、「更新を確認」を押してください。プロジェクト外の特殊素材は「素材の梱包 → プロジェクトに追加素材フォルダを登録」で指定できます。登録解除は「シーン一覧 → プロジェクト登録を解除」を使い、元ファイル・画像・ログを消さずに登録と待機ジョブを取り消します。実行中ジョブがある場合は停止を確認してから解除します。

異なるPCで保存された古い素材パスは、登録先と同名のプロジェクトルートや `sourceimages` 内の一意な候補を用いて、読み込み中のMaya上で解決します。明示的な対応は**プロジェクト直下**の `asset_paths.json` に書けます。形式は [asset_paths.example.json](asset_paths.example.json) を参照してください。元シーンは上書きしません。解決できないレンダー用テクスチャ等は `asset_paths_report.json` とMayaログに警告を残して続行するため、画像の品質を確認してください。参照シーンの読み込み失敗や画像検証失敗は停止対象です。USB梱包の詳細調査では不足素材を検査し、必要素材が解決できない場合は梱包を完了扱いにしません。

## 3. シーン一覧の更新とジョブ投入

シーン一覧の**シーンファイル調査は自動実行しません**。GUI起動時は保存済み一覧を表示します。「更新を確認」で、`scenes/` 直下と各シーンフォルダ直下の `.ma` / `.mb` を列挙し、`History`（大文字・小文字を区別しない）やその他の下位フォルダは探索しません。同じシーン候補の中から**Windowsのファイル更新日時が最新**のものを選びます。名前に書かれた日付は選択基準ではありません。更新日時・サイズが保存済みと同じ採用ファイルはシーン読み込み結果を再利用します。「シーン情報を強制再取得」は採用シーンを状態にかかわらずMayaで読み直します。調査中の登録・再調査操作は無効になり、進捗・工程・経過時間を表示します。

一覧調査はMaya付属の `mayapy.exe` / `maya.standalone` でシーンを開きます。参照の深い読み込みやシーンのスクリプト実行を抑え、再生・アニメーション全体・Render Settingsの範囲と刻み、時間単位/FPS、解像度、カメラのrenderable属性、レイヤー/AOV、警告を管理データのシーン一覧に保存します。一覧取得ではプロジェクト全ファイルをハッシュしません。参照内だけにあるカメラなど、軽量調査で得られない情報があります。

シーンを選んで「選択シーンを投入」を押します。**投入時はファイル更新を再調査せず、保存済みのシーン情報を使用します。** 元ファイルの変更後は先に「更新を確認」を押してください。設定画面でMaya版（既定は指定しない）、カメラ、レイヤー、AOV、出力形式、解像度、AA、CPU/GPU、OIDN、タイムアウト、後処理を確認します。Maya版を指定しない場合は、シーン調査時の版を優先し、利用できなければ別の対応版を選びます。シーンの互換性は実際の読み込み時にも確認されます。既定のフレーム範囲は**再生範囲**です。整数フレームを指定します。複数シーンを選択すると、シーンごとに設定画面が開きます。投入後は「PCの状態」でワーカーを起動してください。

シーンの更新を検出すると新しい版を「更新あり・未レンダリング」として記録します。最新版は**自動投入されません**。待機中の旧版ジョブは保留し、実行中の旧版はそのまま完了しますが、最新版の完了扱いにはしません。共有運用の通常ジョブは、登録したプロジェクトのシーン・素材を**直接使用**します。投入時のスナップショットやプロジェクトコピーは作りません。レンダリング中に元素材を編集すると、次の読み込み・再開時に変更後の内容が使われ得るため、投入中は元プロジェクトを固定してください。

## 4. キュー、PC状態、停止と再開

### 管理データの分割保存

新規ファームでは分割形式を使用します。既存の単一ファイル形式を移行する場合は全PCのワーカーを停止し、画面を閉じ、プログラムと管理データをバックアップしてから新版で `mayapy -B farm_cli.py migrate-state` を一度実行します。移行済みの場合は何も変更しません。旧版と新版を混在させず、各PCで画面を開き直してください。

キューと履歴は変更された部分だけ新しいファイルに保存し、最後に索引を一括で切り替えます。完了、失敗、削除済みのジョブも履歴に残ります。読み取りには `Store(root).read()` または `farm_cli.py status` を使ってください。バックアップは停止状態で `data/` と `workers/` をまとめて取得し、索引だけを単独で復元しないでください。

PCの定期通知と実行中の進捗は個別に保存します。画面は変更のない履歴・シーンを再利用し、実行中のみMayaの状態を読みます。管理ロックは60秒待機し、ワーカーは取得できなければ「管理ロック待ち」として再試行します。待機と占有の合計が5秒以上の場合は解放後に `data/state_lock_<PC名>.log` に秒数を記録します。ロックファイルは手動で削除しないでください。

「ジョブキュー」で順序変更、保留/停止、再開、再試行、削除、作業領域・画像フォルダの表示ができます。待機ジョブの削除はすぐ反映され、実行中のジョブは担当Mayaを停止した後に除外されます。記録と既存画像は残ります。「再開」は保留/停止したジョブ、「再試行」は失敗ジョブ等を待機へ戻す操作で、再試行では自動再起動回数も初期化します。旧版シーンのジョブは再開せず、最新版を投入します。

「PCの状態」は担当ジョブ、工程、完了数/総数、現在のフレーム、経過時間、シーン読込時間、最長フレーム時間を表示します。画面上の状態は約5秒ごとに更新します。ワーカーも待機中のキュー確認とレンダリング中の進捗・停止指示の確認を、通常は各処理後に5秒待って繰り返します。別スレッドのハートビートは10秒間隔です。1台が1ジョブ全体を担当し、所有トークン・共有ロックで重複処理を防ぎます。監督プロセスがMayaと別にハートビートを送ります。所有権が無効になればそのジョブを離れてキューを読み直します。ハートビート期限切れだけでは別PCへ割り当てません。

最後のハートビートから45秒を超えたPCは「更新なし（最終記録: …）」と表示します。そのPCが所有する実行中ジョブも「更新なし（最終記録: …）」として数え、現在動いているレンダリング件数には含めません。通信断や長い環境診断中にもこの表示になり得るため、「更新なし」はプロセス停止の確定ではありません。実際のPC・Maya・ワーカーロックを確認してから復旧操作を行ってください。画面表示だけを変え、所有権・ジョブ状態を自動変更しません。

フレーム画像一式が完成しない時間の既定上限は**90分**、同一フレームのMaya再起動は**3回**です。ログ更新や不完全画像では時間をリセットしません。シーン起動・読み込みの上限は**60分**で、画像未生成の判定とは別です。タイムアウト時はそのジョブのMayaと子プロセスを止め、検証済みフレームを再利用して続行します。画像を再利用するときは、再びMayaでシーンを読み込み、記録された設定・画像の内容を検証します。通信・保存先障害は回復を待ちます。

再開時の画像検証はシーン読み込みと分けて監視します。再検証全体の時間制限はありません。1ファイルの検証が5分を超えると、対象画像をエラーに記録し、ジョブを失敗として停止します。「ジョブキュー」「PCの状態」では再検証中の進捗をファイル数で表示します。レンダリング済み件数は別に保持します。公開用の画像コピーやコピー先のハッシュ確認でアクセスを拒否された場合は、その操作だけを1秒、2秒、4秒の待機後に再試行し、解消しなければ保存先の回復待ちに移ります。

ワーカーPCが異常終了した場合は、まずそのPCのMayaとワーカーの停止状況を確認し、同じPCで再起動してください。別PCで続ける場合は元PCのワーカー・Mayaが停止したことを確認してから「停止済みPCのジョブを回収」を使い、保留に戻して「再開」します。別PCへ自動横取りしません。コードを更新した場合、動作中のワーカーは古いコードを保持するので、安全に停止してから再起動します。GUIだけの変更はGUIを閉じて `start.cmd` で開き直します。

### 失敗ジョブの後処理だけを変更する

ジョブキューで**1件**選び「後処理設定を変更」を押します。「FastDVDnet sigma 10でデノイズ」と「FFV1動画を作成」は個別に切り替えられます。FastDVDnetで失敗した場合は、FastDVDnetを解除して保存し、次に「再試行」を押してください。設定の保存だけでは実行しません。待機・保留・停止・エラーのジョブだけ変更できます。実行中なら先に停止完了を確認してください。保存済みの検証済み画像は保持します。完了済みジョブへの追加処理には「後から動画化・デノイズ」を使います。

## 5. 作業領域、画像、動画の保存先

```text
render_farm/
  farm/                         実装
  farm_cli.py                   GUI/CLI入口
  launch.ps1, 起動.cmd, start.cmd
  projects/                     任意のプロジェクト置き場
  data/state.json               管理データの索引・世代参照・登録PC
  data/sections/                キュー、履歴、シーン、プロジェクト、設定の世代別JSON
  data/progress/                実行中ジョブの進捗（担当権ごと）
  data/history_metrics.json     移行前のジョブの表示用計測値（任意）
  workers/<PC名_ID>/heartbeat.json  PCごとの稼働情報
  data/state.lock               複数PC操作の排他
  data/blobs/                   USB梱包用の内容ハッシュ付き素材キャッシュ
  workers/<PC名_一意ID>/
    config.json                  このPCの設定
    capabilities.json            このPCの環境診断結果
    probes/                      mayapyによるシーン調査ログ等
    jobs/<ジョブID>/
      request.json               Mayaへの実行指示
      frames.json                検証済みフレーム記録
      raw/                       検証済み途中画像
      rendering/                 生成・検証中の画像
      quarantine/                不完全・破損画像の隔離
      maya_status.json           Mayaからの進捗
      logs/                      Mayaログ
      processed/                 公開前の後処理成果物
    postprocess/                 完了後の追加処理の作業領域
    dashboard/                   HTML/連結動画作成中の作業領域
    tmp/                         Maya・Python等の一時ファイル
  staging/                       公開前の検証領域
  results/
    <シーン名>/raw/<カメラ>/<レイヤー>/<パス>/  Beauty・AOVの個別連番
    <シーン名>/raw/<カメラ>/masterLayer/<パス名>/  Mayaのシーンレイヤーの画像
    <シーン名>/raw/<カメラ>/masterLayer/OCIO_PNG/  表示用Beauty PNG連番
    <シーン名>/processed/        投入時の後処理結果
    <シーン名>/postprocess/      完了後に追加した後処理結果
    dashboard.html               サムネイル・動画ページ
    dashboard/<日時>/            ページ用MP4、サムネイル、連結MP4
      OCIO_PNG/<動画番号>/       EXRをMayaの表示色に変換したPNG連番
  bin/ffmpeg.exe                 任意の動画化ツール
  bin/WinPython/                 任意のFastDVDnet用Python
  tools/fastdvdnet/              任意のFastDVDnetコード・モデル
  tests/runtime/                 テスト用データ・過去の検証結果
```

PC名にMachineGuid由来のIDを付け、同名PCの衝突を防ぎます。ツール管理の作業領域、Maya用一時ディレクトリ、後処理キャッシュはこのルート内です。Maya本体やライセンス機構の既存管理領域は対象外です。`workers/.../jobs/<ジョブID>` は中断再開に必要なので、処理中は移動・削除しないでください。

新規ジョブID、追加後処理ID、Maya起動回ID、シーン調査ID、公開前の一時IDは16桁の16進数です。既存の32桁IDは変更しません。後処理の作業用グループ名は `g01` 等に短縮し、レイヤー・カメラ名は結果の検証記録に保持します。Windows/UNCのパス文字数を抑えるため、JSON・素材コピーの一時ファイル名も短縮しています。所有権トークン、内容ハッシュ、フレーム識別子は検証・再開の整合性に必要なため、長さを変更しません。変更をワーカーに適用する際は、進行中ジョブの安全な停止とワーカーの再起動が必要です。

レンダーのBeautyはPNG/EXR、AOVはEXRを使います。作業領域では検証済み画像を `raw/` 直下に置きます。途中画像は`rendering/`、破損・中断画像は`quarantine/`です。公開時に再検証し、カメラシェイプ名・レイヤー名・パス名で分けて `raw/shot134_Cam1Shape/defaultRenderLayer/beauty/shot134_shot134_Cam1Shape_beauty.000030.png` のように保存します。同名のカメラは識別子で区別します。

ジョブ投入時の「レイヤー」タブで「masterLayer（defaultRenderLayer・シーン全体）」を選択すると、Mayaのシーンレイヤーを単独でレンダリングします。シーン全体だけを出力する場合は、他のレイヤーのチェックを外してください。出力先は `masterLayer/beauty/` と選択した各AOVのフォルダです。Beautyは指定した形式、AOVはEXRです。シーン情報を再調査するとMaya側のレンダリング有効設定を反映します。以前の調査でシーンレイヤーが含まれていなかった場合も未選択の状態で追加表示します。

通常ジョブでmasterLayerのBeautyをEXRにした場合、レンダリング終了後、公開前にワーカーが自動で `masterLayer/OCIO_PNG/` に同名の8ビットRGB PNG連番を作成します。元解像度・テロップなしで、Mayaに記録された表示設定を使用します。設定の記録がない場合はMaya2022-defaultのACEScg → sRGB / ACES 1.0 SDR-videoを使用します。元のEXRは保持し、AOV、カスタムレイヤー、PNG入力は対象外です。変換にはFFmpegとMaya付属のPyOpenColorIO、NumPy、PySide6が必要です。変換結果は `manifest.json` の `ocio_png` に記録し、結果HTMLの連番収集から除外します。

公開時はコピー元のSHA256を再計算せず、コピー先の各画像のSHA256をレンダリング直後に `frames.json` に保存した値と照合します。不一致の場合は公開を中止します。各レイヤーのパス別画像は `manifest.json` の `frames` に記録します。結合EXRの生成・検証は行わず、`multiLayer` は空配列にします。過去の公開結果の `multiLayer` はそのまま残ります。

再レンダリング等で同名結果がある場合は日時・連番付きの別シーンフォルダに保存します。画像名は再公開時も「シーン名_カメラ名_パス名.6桁のフレーム番号.拡張子」です。ジョブキューの「画像フォルダを開く」で、完了時は公開先、実行中・停止・失敗時は作業領域の画像を開けます。

`data/state.json` は手で編集せず、GUIかCLI/APIで操作してください。共有フォルダからの同時操作は排他下で処理し、古い画面のrevisionからの変更を拒否します。`tests/runtime` は本番処理から参照されません。削除すると通常運用には影響しませんが、手動で作ったテスト用スクリプト・素材・過去の検証記録は自動再作成されません。削除はテストや移行スクリプトが動いていない時に行ってください。`projects/`、`data/`、`workers/`、`results/`、`staging/` は運用データです。

## 6. 任意の後処理と結果HTML

単独スクリプト `tools/export_fastdvd.py` は、EXRジョブでは公開時に `manifest.json` の `ocio_png` に記録された `raw/<カメラ>/masterLayer/OCIO_PNG/` をカメラ別に使用します。個別レイヤーのEXRは処理しません。OCIO変換や欠落したPNGの再生成は行いません。従来のPNGジョブは各レイヤーのBeauty連番を使用します。出力は `raw_FastDVDnet/` のデノイズ済みPNG連番と `processed_FastDVDnet/` のProRes 4444 MOVです。`--scene shot257 --dry-run` で対象の出力名と枚数を確認できます。実行にはFastDVDnet環境を設定してください。

既定は追加処理なしです。投入時にFFV1動画化やFastDVDnet sigma 10を選べます。PNG Beauty連番が対象で、AOV原本を残します。FFmpegを `bin/ffmpeg.exe` に置くと未指定時に自動検出します。FastDVDnetはMaya付属Pythonとは別の `bin/WinPython/<展開フォルダ>/python/python.exe` と `tools/fastdvdnet/models.py`、`fastdvdnet.py`、`model.pth` を使用します。[tools/setup_fastdvdnet.py](tools/setup_fastdvdnet.py) が導入用です。大容量のPython・モデル・実行ファイルはGitHub公開対象から除外されています。USB梱包ではこの任意環境を自動収録しないため、USB側に別途配置して環境診断してください。

後処理依存環境が不足すると後処理は失敗し、元画像とログは残ります。FastDVDnetの依存環境読み込みが60秒を超えた場合は診断結果に記録します。動画だけを指定したジョブではFastDVDnetの依存環境を診断しません。完了ジョブは「後から動画化・デノイズ」で公開済みPNG Beautyから処理でき、Maya再レンダリングは不要です。追加結果は同じシーン結果フォルダの `postprocess/<日時>/` に保存し、「後処理結果を開く」で表示できます。投入時の結果は `processed/<日時>/` に保存します。EXR Beautyの追加後処理は未対応です。

シーン一覧の「結果HTML・全動画を連結」は、`results/dashboard.html` と `results/dashboard/<日時>/` のH.264 MP4・サムネイル・連結動画 `combined.mp4` を**手動で作成**します。HTMLでは過去の動画も確認できます。連結動画には、動画化できる結果のうち各シーンの最新フォルダの全カメラをシーン名の自然順で収録します。テロップは `shot039_20240101_100000 / shot039_CamShape` のように実際の結果フォルダ名とカメラ名を表示します。

末尾の `_YYYYMMDD_HHMMSS` と同一秒の連番を比較し、日付なしのフォルダには完了ジョブの公開時刻を使います。公開記録のない日付なしフォルダは初回分として扱います。`shot118` と `shot118_a` などは別シーンです。連結順は出力先の `manifest.json` の `combined_sources` で確認できます。元画像・元動画・ジョブ記録は変更しません。HTML内の相対パスで動画を再生するので、移動時は `results/` 全体を保ってください。FFmpegと日本語表示用フォントが必要です。

階層化された結果は公開フォルダ・カメラごとに1本の動画にします。`raw/<カメラ>/masterLayer/OCIO_PNG/` のPNGを優先し、欠けたフレームだけ同じカメラの `masterLayer/beauty/` のEXRを表示色に変換します。BeautyをPNGでレンダリングした場合も使用できます。個別レイヤーや同じ公開フォルダの処理済み動画は連結しません。個別レイヤーしかない場合はそのカメラをスキップします。旧形式のフラットな結果や外部素材では従来どおり既存動画を優先します。

EXR連番を使う場合は、FFmpegで浮動小数点RGBを読み、Maya付属のPyOpenColorIOでレンダリング時に記録した色空間・ディスプレイ・ビューを適用します。設定記録のない旧結果や外部EXRは、Maya2022-defaultのACEScg → sRGB / ACES 1.0 SDR-videoを使用します。カラーマネジメント無効の記録がある場合は変換を省きます。独自OCIO設定を使う場合はHTML作成PCからも設定とLUTを参照できるようにしてください。

HTML作成時は入力画像・動画のSHA256を初回に計算し、`data/results_dashboard_hashes.json` に記録します。次回はパス、サイズ、更新日時、作成日時が同じ場合に記録を再利用し、公開直前にはファイルの有無とこれらの属性を再確認します。同じ属性を保ったまま内容だけが変わると検出できない場合があります。全件の再検証が必要な場合は作成停止中にこの記録を退避してから再実行してください。ワーカーの公開時の照合は従来どおりです。

前回の `results/dashboard.html` が参照する日時フォルダと、中断した処理の作業フォルダから、入力・テロップ・変換設定が一致する個別MP4とサムネイルを新しい日時フォルダにコピーし、コピー後にハッシュを照合します。1組完成するごとに `workers/<PC>/dashboard/<日時>/clips.jsonl` に記録します。再開するまでは同じ場所の `output` と記録を残してください。ファイルが欠けている場合や照合に失敗した場合は再変換します。連結動画とHTMLは毎回作成します。

旧形式で `masterLayer` に格納された結合EXRは、公開記録のレイヤーとチャンネル情報から識別して動画化の対象から除外します。通常のRGBを持つmasterLayerのBeautyは引き続き使用します。

完了後は `results/dashboard.html` と、UIの完了欄に表示された `results/dashboard/<日時>/` を残せば、古い日時フォルダを整理できます。処理中は整理を避けてください。原本リンクと次回作成には各シーンの元データが必要です。EXRから今回変換した中間PNGは `results/dashboard/<日時>/OCIO_PNG/0001/` などに保存します。再利用時は過去の中間PNGをコピーしないため、保存したい中間PNGがある場合は整理前に退避してください。

他ファームの連番は `results/shot020/raw/beauty.000001.png`、`beauty.000002.png` のように置き、連番FPSを設定して作成ボタンを押します。EXRも対応します。シーン別FPSは `results/shot020/sequence.json` の `{"fps":"24"}` を優先します。既存動画があれば同じシーンのrawから重複して動画化しません。HTML用の `results/dashboard/` に原本は置かないでください。未検証・検証失敗と明記された成果物は対象外です。初回生成後に結果が増えたらボタンを再度押してください。

## シーン調査

ファームのルートで、Maya付属のPythonから以下を順に実行します。

```powershell
mayapy tools/audit_scene_ranges.py .
mayapy tools/audit_camera_keys.py .
mayapy tools/build_all_scene_frame_report.py
```

CSVは `data/all_scene_frame_audit.csv` に出力されます。プレビューは各シーンの登録プロジェクトの `movies/` から探します。シーン名と同名のAVIを優先し、末尾にアンダースコアと識別子が付いたAVIも対象にします。

目視確認の結果は任意で `data/scene_review_notes.json` に保存します。キーは調査結果の `scene_id` です。このファイルはGit管理外です。

```json
{
  "<scene_id>": {"visual_tail_estimate": "目視で推定した終了位置", "assessment": "確認内容"}
}
```

次の調査には `--scene` で対象を指定します。シーン名が重複するときはIDを使います。複数指定する場合はオプションを繰り返します。

```powershell
mayapy tools/check_outside_camera_motion.py --scene "<scene_id>" --frame 1 --frame 2
mayapy tools/inspect_post_range_curves.py --scene "<scene_id>"
```

`--frame` を省略すると、開始直前・開始・終了・終了直後の4点でジョブの先頭カメラを調べます。

## 7. USBへ梱包

「素材の梱包」で持ち出すシーンを選び、**空の保存先フォルダ**を指定します。開始時は選択シーンだけをMayaで詳細調査し、必要な外部素材・不足素材・プラグインを確認します。その後、梱包用素材をハッシュ付きキャッシュに取り込み、プロジェクト全体と検出された外部素材をコピーします。つまり、シーン詳細の調査だけで梱包する素材を最小限に限定するわけではありません。コピー中の変更、保存先容量、FAT32の4GiB制限を検査します。警告と旧パス対応表を画面および保存先の `package_warnings.json`・`package_mappings.json` に記録します。

保存先の `package_status.json` が `"ready": true` になってから、USB側の `起動.cmd` を実行します。USB側には別のファームIDと待機キューが作られます。結果・途中画像・作業領域もUSB側に保存します。ドライブ文字の変更に対応しますが、共有側との自動同期・結果返却はありません。移動前はワーカーを安全に停止し、Mayaの終了を確認してください。

## 8. プログラム構成とCLI/API

| ファイル | 主な役割 |
|---|---|
| [farm_cli.py](farm_cli.py) / [launch.ps1](launch.ps1) | CLI・GUI入口、Maya付属Pythonの選択 |
| [farm/gui.py](farm/gui.py) | 日本語ダッシュボードと画面上の操作・進捗 |
| [farm/store.py](farm/store.py) | 共有状態、キュー、所有トークン、排他、revision検査 |
| [farm/catalog.py](farm/catalog.py) / [farm/assets.py](farm/assets.py) | 最新シーン候補、一覧更新、調査、投入、USB素材収集 |
| [farm/maya_entry.py](farm/maya_entry.py) / [farm/images.py](farm/images.py) | Maya内での調査・レンダー、画像と再開記録の検証 |
| [farm/worker.py](farm/worker.py) / [farm/process.py](farm/process.py) | ジョブ取得、Maya監督、タイムアウト、成果物公開、子プロセス管理 |
| [farm/asset_paths.py](farm/asset_paths.py) | 旧素材パスの読み替えと未解決警告 |
| [farm/post.py](farm/post.py) / [farm/post_entry.py](farm/post_entry.py) / [farm/late_post.py](farm/late_post.py) | 投入時・完了後の動画化とデノイズ |
| [farm/results.py](farm/results.py) / [farm/results_dashboard.py](farm/results_dashboard.py) | 読みやすい結果フォルダ、旧結果移行、HTMLと連結動画 |
| [farm/package.py](farm/package.py) | 独立したUSBファームの作成 |

CLIは対応するMayaの `mayapy.exe` で実行します。以下の例では `mayapy.exe` が PATH に登録されている前提です。未登録の場合は `$mayaPython` に実際の実行ファイルのパスを指定してください。`farm_cli.py` は省略時に自身の置かれたフォルダをルートにします。別ルートを操作する場合はサブコマンドより前に `--root <フォルダ>` を付けてください。

```powershell
$mayaPython = (Get-Command mayapy.exe -ErrorAction Stop).Source
& $mayaPython -B .\farm_cli.py status
& $mayaPython -B .\farm_cli.py diagnose
& $mayaPython -B .\farm_cli.py add-project '.\projects\作品A' --maya 2027
& $mayaPython -B .\farm_cli.py scan
& $mayaPython -B .\farm_cli.py scan --force
& $mayaPython -B .\farm_cli.py enqueue <scene-id>
& $mayaPython -B .\farm_cli.py enqueue <scene-id> --maya-version 2027
& $mayaPython -B .\farm_cli.py worker
& $mayaPython -B .\farm_cli.py job <job-id> retry --revision <現在のrevision>
& $mayaPython -B .\farm_cli.py job-post <job-id> --revision <現在のrevision> --video on --fastdvdnet off
& $mayaPython -B .\farm_cli.py postprocess <完了job-id> --video
& $mayaPython -B .\farm_cli.py results-dashboard --fps 24
```

テストで使う `oiiotool` は `MTOA_LOCATION`、使用中のMayaに対応するArnold、標準インストール先の対応版（新しい順）、PATH の順で探します。見つからない場合は、そのツールを必要とするテストだけをスキップします。

主なPython APIは `Store`、`refresh_scene_list`、`enqueue`、`Supervisor`、`export_package`、`run_late_postprocess`、`build_dashboard` です。CLIの `job` と `job-post` は現在のrevisionが必須です。`status` でID・revision・状態を読み、変更後は再読込してください。共有状態のschemaは1です。開発者は `mayapy.exe -B -m unittest discover -s tests -p 'test_*.py'` で独立した自動テストを実行できます。実Maya/複数PC/USBの実機試験は別途必要で、2026実機試験も未完了です。実施済みの範囲は [VALIDATION.md](VALIDATION.md) を参照してください。

## 9. 困ったときの確認先

| 現象 | 確認するもの |
|---|---|
| シーンが一覧にない・古い | 登録先の `scenes/` と各シーンフォルダ直下のファイル更新日時、「更新を確認」の進捗。必要なら「シーン情報を強制再取得」 |
| ジョブが待機したまま | 「PCの状態」のワーカー起動状態、ジョブ指定のMaya版・必要プラグイン、「環境診断」の結果。FastDVDnet/FFmpegを選択したジョブは対応する後処理環境も必要 |
| レンダー中に画像が増えない | ジョブの `work` が示す `workers/<PC名_ID>/jobs/<ジョブID>/maya_status.json`、`logs/`、`rendering/`。タイムアウト判定は完成画像一式の生成を対象にする |
| エラーで停止した | ジョブキューの「詳細」、`data/state.json` の `jobs[ID].error`、作業領域の `failure.json` と `logs/`。原因を解消後に「再試行」 |
| PCが落ちた・共有先が切れた | 元PCのMaya・ワーカーの生存状況と最後のハートビート。元PCの停止を確認せず他PCに回収しない |
| 結果を探したい | ジョブキューの「画像フォルダを開く」。ジョブの `publication` は公開先、`work` は途中画像・ログの保存先 |
| 動画だけ失敗した | `post_manifest.json`、作業領域の `processed/`、後処理ログ、環境診断。失敗ジョブなら後処理設定の変更後に再試行、完了済みなら追加後処理 |

トラブル調査でも、他PCが所有しているジョブのトークンや `data/state.json` を直接編集しないでください。古いGUIやワーカーのコードを使っている可能性がある場合は、それぞれ安全に停止して起動し直します。
