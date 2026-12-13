"""Run from the skill folder: python3 -m unittest discover tests"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import clip  # noqa: E402

URL = "https://example.com/blog/post"
PROSE = "<p>" + "これは本文の段落です。十分な長さの文章を用意しています。" * 8 + "</p>"


def md(html):
    return clip.MarkdownConverter(URL).convert(clip.parse_html(html))


class Markdown(unittest.TestCase):
    def check(self, html, expected):
        self.assertEqual(md(html), expected)

    def test_inline(self):
        self.check("<p>a <strong> b </strong>c <em>d</em> <code>x`y</code></p>", "a  **b** c *d* ``x`y``".replace("  ", " "))

    def test_links_are_absolute(self):
        self.check('<a href="../x (1)">t</a>', "[t](https://example.com/x%20%281%29)")

    def test_script_links_lose_their_target(self):
        self.check('<a href="java\nscript:alert(1)">t</a>', "t")

    def test_nested_list(self):
        self.check("<ol start=3><li>a<ul><li>b<li>c</ul><li>d</ol>", "3. a\n   - b\n   - c\n4. d")

    def test_task_list(self):
        self.check("<ul><li><input type=checkbox checked> a<li><input type=checkbox> b</ul>", "- [x] a\n- [ ] b")

    def test_code(self):
        self.check('<pre><code class="language-py">a = 1\n\n\n\nb</code></pre>', "```py\na = 1\n\n\n\nb\n```")

    def test_code_containing_fence(self):
        self.assertTrue(md("<pre>```\nx\n```</pre>").startswith("````\n"))

    def test_table_spans(self):
        self.check("<table><tr><th>a<th colspan=2>b<tr><td rowspan=2>1<td>2<td>x|y<tr><td>3<td>4</table>",
                   "| a | b |  |\n| --- | --- | --- |\n| 1 | 2 | x\\|y |\n|  | 3 | 4 |")

    def test_table_without_header(self):
        self.check("<table><tr><td>1<td>2</table>", "|  |  |\n| --- | --- |\n| 1 | 2 |")

    def test_quote(self):
        self.check("<blockquote><p>a</p><p>b</p></blockquote>", "> a\n>\n> b")

    def test_japanese_line_wrap_and_ruby(self):
        self.check("<p>日本\n  語の<ruby>漢字<rt>かんじ</rt></ruby></p>", "日本語の漢字(かんじ)")

    def test_math(self):
        self.check('<p>x <span class=katex><math><annotation encoding="application/x-tex">a_1*b</annotation>'
                   "</math><span aria-hidden=true>junk</span></span></p>", "x $a_1*b$")

    def test_math_without_tex_annotation(self):
        self.check('<math data-mw=\'{"body":{"extsrc":"x^2"}}\'><mi>x</mi></math>', "$x^2$")
        self.check("<math><mfrac><mi>a</mi><msup><mi>b</mi><mn>2</mn></msup></mfrac></math>", r"$\frac{a}{b^{2}}$")

    def test_heading_self_link(self):
        self.check('<h2><a href="#a">A</a><a href="#a">¶</a></h2>', "## A")

    def test_escaping(self):
        self.check("<p>1. *a* [b] &lt;i> snake_case</p>", r"1\. \*a\* \[b\] \<i> snake_case")

    def test_lazy_image(self):
        self.check('<img src="data:image/gif;base64,x" data-src="/a.png" alt="A">', "![A](https://example.com/a.png)")


class Notes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_clip(self, html, *args, selection="", code=0):
        source = self.dir / "in.json"
        source.write_text(json.dumps({"url": URL, "html": html, "selectionHtml": selection}), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = clip.main(["-i", str(source), "-o", str(self.dir / "out"), *args])
        self.assertEqual(result, code, err.getvalue())
        if code:
            return json.loads(err.getvalue()), ""
        report = json.loads(out.getvalue())
        return report, Path(report["path"]).read_text(encoding="utf-8")

    def test_article(self):
        html = f"""<html><head><title>T: "x" | Site</title><meta property="og:site_name" content="Site">
          <script type="application/ld+json">{{"@type":"BlogPosting","author":[{{"name":"A"}},{{"name":"B"}}],
          "datePublished":"2026-01-02T03:04:05Z"}}</script></head><body><nav>NAV</nav>
          <article><h1>T: "x"</h1>{PROSE}<div class="share-buttons">SHARE</div></article>
          <aside>SIDE</aside><footer>FOOT</footer></body></html>"""
        report, note = self.run_clip(html, "--tags", "web,#ai")
        self.assertEqual(Path(report["path"]).name, "T x.md")
        self.assertIn('title: "T: \\"x\\""\n', note)
        self.assertIn('author:\n  - "A"\n  - "B"\npublished: 2026-01-02\n', note)
        self.assertIn('tags:\n  - "clippings"\n  - "web"\n  - "ai"\n---', note)
        for junk in ("NAV", "SHARE", "SIDE", "FOOT", "# T"):
            self.assertNotIn(junk, note)

    def test_modified_time_is_not_published(self):
        report, _ = self.run_clip(f"<article>{PROSE}<p>更新日 <time datetime=2026-05-05>x</time></p></article>")
        self.assertEqual(report["published"], "")

    def test_known_content_container(self):
        _, note = self.run_clip(f"<main><ul><li>LANG</ul><div class=mw-parser-output>{PROSE}</div></main>")
        self.assertNotIn("LANG", note)

    def test_page_wrapped_in_form_is_kept(self):
        _, note = self.run_clip(f"<body><form><div id=sidebar>{PROSE}</div></form></body>")
        self.assertIn("これは本文", note)

    def test_selection_wins(self):
        _, note = self.run_clip(f"<article>{PROSE}</article>", selection="<p>選択</p>")
        self.assertTrue(note.endswith("---\n\n選択\n"))

    def test_existing_note_is_not_overwritten(self):
        html = f"<title>a</title><article>{PROSE}</article>"
        self.run_clip(html)
        self.assertTrue(self.run_clip(html)[0]["path"].endswith("a 2.md"))
        self.assertEqual(self.run_clip(html, "--on-exist", "skip")[0]["action"], "skipped")

    def test_path_cannot_escape(self):
        template = self.dir / "t.json"
        template.write_text(json.dumps({"path": "x/{{title}}/../..", "noteNameFormat": "{{title}}"}))
        report, _ = self.run_clip(f"<title>../../../evil</title><article>{PROSE}</article>", "-t", str(template))
        self.assertIn((self.dir / "out").resolve(), Path(report["path"]).parents)

    def test_research_template(self):
        report, note = self.run_clip(f"<article>{PROSE}</article>", "-t", "research",
                                     "--set", "summary=要点", "--highlight", "十分な長さ")
        self.assertIn("## 要約\n\n要点", note)
        self.assertIn("- 十分な長さ", note)
        self.assertIn("==十分な長さ==", note)
        self.assertEqual(report["warnings"], [])

    def test_page_text_is_not_treated_as_template(self):
        _, note = self.run_clip(f"<article>{PROSE}<p>{{{{title}}}}</p></article>")
        self.assertIn("{{title}}", note)

    def test_bad_selector(self):
        report, _ = self.run_clip(f"<article>{PROSE}</article>", "--selector", "#none", code=1)
        self.assertIn("#none", report["error"])


class Fetching(unittest.TestCase):
    def test_encodings(self):
        self.assertIn("日本語", clip.decode_html('<meta charset="Shift_JIS">日本語'.encode("cp932")))
        self.assertIn("日本語", clip.decode_html("日本語".encode("euc_jp"), "euc-jp"))

    def test_urls(self):
        self.assertEqual(clip.normalize_url("ja.wikipedia.org/wiki/日本"),
                         "https://ja.wikipedia.org/wiki/%E6%97%A5%E6%9C%AC")
        for bad in ("file:///etc/passwd", "ftp://x.com/"):
            with self.assertRaises(clip.ClipError):
                clip.normalize_url(bad)

    def test_private_hosts(self):
        self.assertFalse(clip.is_public_host("127.0.0.1"))
        self.assertFalse(clip.is_public_host("169.254.169.254"))


if __name__ == "__main__":
    unittest.main()
