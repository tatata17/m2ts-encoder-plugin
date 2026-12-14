# テスト結果 — v1.2 preview

| テスト | 結果 | 内容 / 制限 |
|---|---|---|
| Python構文チェック | PASS | プラグイン、ヘルパー、同梱pydtcpip全PythonファイルをAST解析 |
| プラグイン登録処理 | PASS（モック） | `register(host)` がメニュー項目を一件登録し、ログを出すことを確認 |
| メニューから処理終端まで | PASS（モック） | APK選択・方式選択・続行確認・ワーカー・生成結果検証・保存までGUIと外部コマンドをモックして通過 |
| 同梱pydtcpipのimport経路 | PASS（コード確認）/ 実importは依存不足で未完 | 環境検査コマンドに同梱ディレクトリを含む `PYTHONPATH` を明示設定。現在の作業環境では `ecdsa` 等の未導入により実importは失敗 |
| 通常方式 | 未実機検証 | 従来のvenv構築・pip経由の依存導入コードを維持。Windowsでの通常方式実行は未検証 |
| 外部pydtcpipを削除した同梱方式 | 未実機検証 | 同梱ソースパスを使う実装へ変更。ただし、venv依存をpipで導入する必要あり。Windows実行環境での実証なし |
| 生成失敗時に既存credentials.env不変更 | PASS（モック） | helperの失敗を模擬し、既存ファイルの内容が同一であることを確認 |
| 成功時バックアップ後更新 | PASS（モック） | 既存ファイルに対しバックアップが作成され、資格情報の置換後内容を確認 |
| 実APKを用いた資格情報生成 | 未検証 | 実機APK・外部認証サーバーを使う試験は実施できていない |
| 完全オフライン依存導入 | 未達 | wheelを同梱していないため初回セットアップにはネットワークが必要 |

## 依存ライブラリ整理
- `dtcp-keyRegister.py` の直接import：curl-cffi、pyelftools、pydantic、typer、rich、unicorn
- pydtcpipのパッケージimport経路を含めた実行時依存：aiohttp、cryptography、ecdsa、ifaddr、pydantic、pydantic-settings、rich、textual、typer
- `pydantic-settings` は pydtcpipの `pyproject.toml` に実行時依存として宣言されているため、同梱方式venvの依存リストに含めました。通常方式はpydtcpipをpip導入する際の依存解決で入ります。
- 上記依存の実際のwheel取得・Windows上のセットアップ動作は未検証です。

## 追加修正 v1.2-preview 引数エラー
- `diga_keyregen_plugin.py` の `cmd` から余分な `mint` 位置引数を削除しました。
- Python構文チェック（plugin + helper）：PASS。
- コマンド組み立ての静的確認（scriptに続く第2要素が `--method`）：PASS。
- `dtcp-keyRegister.py --help` の実行：未完了。実行環境に `curl_cffi` がなく `ModuleNotFoundError` で停止。Typer helpの実際の表示を確認できていません。
- プラグインからの登録スクリプト起動、同梱モードで外部pydtcpipを除去した実動作、既存資格情報の保持：Windows実機/依存セットアップ環境がなく未検証。既存credentials.envは本テストでは扱っていません。
