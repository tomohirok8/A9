# 環境別の導入と使い方

## 導入

このスキルは `web-clipper` フォルダだけで完結する。フォルダごとコピーするか、シンボリックリンクを張る。

| 環境 | 置き場所 |
| --- | --- |
| Claude Code | `~/.claude/skills/web-clipper`（全プロジェクト）または `.claude/skills/web-clipper` |
| Claudeアプリ / claude.ai | フォルダをZIPにして、スキルの管理画面からアップロード |
| `.agents/skills` に対応するツール（Codexなど） | `~/.agents/skills/web-clipper` または `.agents/skills/web-clipper` |
| スキル機能のないAI | `AGENTS.md` や `GEMINI.md` などの指示ファイルに下の1行を書く |

```
Webページの保存を頼まれたら、/path/to/web-clipper/SKILL.md を読んで手順に従う。
```

スキルの置き場所はツールの更新で変わることがある。認識されないときは、そのツールの最新の説明書を確認する。AIを使わず、`clip.py` を直接実行することもできる。

## 使える方法は環境で変わる

| 環境にあるもの | 使える方法 |
| --- | --- |
| シェルとネットワーク | URLから直接取得。Chromeがあれば `--render` も |
| ブラウザ操作ツール（Claude in Chrome、Playwright MCP、Chrome DevTools MCPなど） | `extract_page.js` によるブラウザからの取得 |
| シェルはあるがネットワークがない | ユーザーが保存したHTML、またはブラウザから取得したJSONを `--input` で読む |
| シェルがない | このスキルは使えない。ユーザーに伝える |

Windowsで `python3` が見つからない場合は `python` または `py -3` を使う。

## ブラウザから取得するとき

### 実行方法

`extract_page.js` は、最後に評価した式の値としてJSON文字列を返す。関数を渡す形式のツール（Playwright MCPの `browser_evaluate` など）では、次のように包む。

```
() => { return <extract_page.js のコメントを除いた中身。末尾のセミコロンは外す> }
```

### 結果が途中で切れるとき

ツールの出力には上限がある。取得結果はページ内の `globalThis.__webClip` にも残るので、分割して読み、順につないで1つのファイルにする。

```js
globalThis.__webClip.length
globalThis.__webClip.slice(0, 20000)
globalThis.__webClip.slice(20000, 40000)
```

長いページはこの方法だとトークンを多く使う。必要な部分をユーザーに選択してもらうか、次のHTML保存を勧める。

### ブラウザ操作ツールがないとき

次のどちらかをユーザーに頼み、できたファイルを `--input` で読む。

- ブラウザの「ページを別名で保存」でHTMLとして保存する。
- 開発者ツールのコンソールで `extract_page.js` を実行し、続けて `copy(__webClip)` を実行して、クリップボードの内容をファイルに保存する。

## うまくいかないとき

| 症状 | 対処 |
| --- | --- |
| `Very little text was extracted` | `--render`、それでも駄目ならブラウザから取得 |
| HTTP 401 / 403 | ブラウザから取得 |
| HTTP 429 | 時間を空ける。繰り返し試さない |
| 証明書エラー | `SSL_CERT_FILE` にCA証明書を指定する。検証は無効にしない |
| 本文に余計な部分が混ざる | `--selector` で範囲を指定（`article`、`#content`、`div.post`、`[role=main]` の形） |
| `--render` でブラウザが見つからない | `CHROME_PATH` に実行ファイルのパスを指定 |

PDFや動画の文字起こしは対象外。`--render` は空のプロファイルで動くため、ログイン状態は引き継がない。
