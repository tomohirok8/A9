# テンプレート

`assets/templates/` のJSONがノートの形を決める。`-t 名前` で選ぶか、`-t /path/to/file.json` で直接指定する。形式はObsidian Web Clipperのテンプレートの一部に対応しており、書き出したJSONを置けば使えるものが多い。

| 名前 | 内容 |
| --- | --- |
| `default` | 標準。title、source、author、published、created、description、tags と本文 |
| `obsidian` | `default` の著者を `[[著者]]` リンクにしたもの |
| `research` | ファイル名に日付を付け、要約・ハイライト・本文に分ける |

## 例

```json
{
  "name": "tech-blog",
  "noteNameFormat": "{{date|date:\"YYYYMMDD\"}} {{title}}",
  "path": "Clippings/{{domain}}",
  "noteContentFormat": "> {{description}}\n\n{{content}}",
  "properties": [
    { "name": "title", "value": "{{title}}", "type": "text" },
    { "name": "source", "value": "{{url}}", "type": "text" },
    { "name": "published", "value": "{{published}}", "type": "date" },
    { "name": "tags", "value": "clippings, tech", "type": "multitext" }
  ],
  "triggers": ["https://zenn.dev/", "/^https:\\/\\/qiita\\.com\\/.+\\/items\\//"]
}
```

- `path` は保存先フォルダの中のサブフォルダ。保存先の外には出られない。
- `type` は `text` `multitext` `number` `checkbox` `date` `datetime`。
- `triggers` はURLの先頭一致、または `/正規表現/`。`-t` を指定しないとき、一致したテンプレートが自動で選ばれる。一致がなければ `default`。

## 変数

| 変数 | 内容 |
| --- | --- |
| `title` `url` `domain` `site` | タイトル、URL、ドメイン、サイト名 |
| `author` `published` `description` `image` `language` | ページのメタデータ |
| `content` | 本文のMarkdown（選択範囲があればその部分） |
| `selection` `highlights` | 選択範囲、`--highlight` で渡した文 |
| `date` `time` | クリップした日時 |
| `words` | 語数（日本語は1文字を1語と数える） |
| `meta:名前` | `<meta>` の値。例 `meta:og:image`、`meta:property:og:type` |
| `schema:名前` | JSON-LDの値。例 `schema:publisher.name` |
| 任意の名前 | `--set 名前=値` で渡した値。同名なら標準の変数より優先する |

## フィルター

`{{title|lower|replace:" ":"-"}}` のようにつなげる。

`date:"YYYY-MM-DD"` `lower` `upper` `capitalize` `title` `trim` `safe_name` `kebab` `snake` `wikilink` `blockquote` `list` `first` `split:","` `join:", "` `replace:"a":"b"` `slice:0,100`

## 対応していない機能

`{% if %}` などの制御構文、`selector:` 変数、`schema:` トリガー、`behavior`（代わりに `--on-exist`）、`{{"指示文"}}` のようなAIへの指示。対応していない変数やフィルターは `warnings` に出る。AIへの指示は通常の変数に置き換え、AIが書いた内容を `--set` で渡す。
