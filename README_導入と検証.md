# 資格情報再生成プラグイン v1.2 preview

## 納品物・配置
- `diga_keyregen_plugin.py` — 方式選択に対応した再生成専用プラグイン
- `diga_keyregen_bundle/pydtcpip/` — 提供された pydtcpip 1.0.3 ソース
- `diga_support/dtcp-keyRegister.py` — 元ファイルを維持（SHA-256検証あり）
- `diga_plugin_v3.15.py` — 取得プラグイン。今回変更なし
- `original/diga_keyregen_plugin.py` — 修正前の再生成プラグイン
- `TEST_RESULTS.md` — 実施した検証と未検証項目

ZIP内の上記プラグイン・フォルダ構成を、m2ts-encoderのpluginsフォルダに配置してください。

## 方式と依存関係
メニューからAPKを選択後、同梱方式（はい）か通常方式（いいえ）を選択します。

通常方式は従来通り、専用venvへ `pydtcpip>=1.0.0,<2.0.0` をpipで導入します。pydtcpipの公開依存関係に含まれる `pydantic-settings` もパッケージ側の依存解決で導入されます。

同梱方式ではプラグイン直下の `diga_keyregen_bundle` を `PYTHONPATH` に加え、環境準備段階のimport検査にも同じ環境変数を渡します。pydtcpipのパッケージルートをimportするため、同梱方式venvにはpydtcpipの実行時依存（aiohttp, cryptography, ecdsa, ifaddr, pydantic, pydantic-settings, rich, textual, typer）とヘルパーの直接依存（curl-cffi, pyelftools, unicorn）を用意します。pydtcpip自体はpipからインストールしません。

なお、venvへの依存ライブラリの導入にはネットワーク接続が必要です。このpreview ZIPにはwheelファイルは含まれておらず、完全なオフライン初回セットアップはできません。

## 保存の安全性
生成物を一時ファイルに作成し、証明書・秘密鍵の両方を検証します。生成失敗時は既存 `credentials.env` を更新しません。既存ファイルがある場合は、更新前にタイムスタンプ付きバックアップを作成し、バックアップ作成が成功してから置換します。

## 実機に関する制限
Windows実機・実APK・認証サーバーを使う資格情報の生成と保存は未検証です。previewであり、実機動作を保証する完成品ではありません。

## v1.2-preview 引数エラー修正
`dtcp-keyRegister.py` がTyper単一コマンド形式であることに合わせ、プラグインが生成するコマンド配列から余分な `mint` 引数を削除しました。構文チェックとコマンド組み立て確認は完了。`--help` 実行は作業環境に `curl_cffi` が未導入のため未確認です。実機起動や外部pydtcpipを除去した動作も未検証です。
