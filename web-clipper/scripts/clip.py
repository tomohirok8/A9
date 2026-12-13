#!/usr/bin/env python3
"""Clip a web page to a Markdown note with YAML frontmatter.

Python 3.9+ standard library only. Run `python3 clip.py --help` for usage.
Prints a JSON report to stdout; errors go to stderr as JSON with exit code 1.
"""
from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import gzip
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html.parser import HTMLParser
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = SKILL_DIR / "assets" / "templates"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0 Safari/537.36"
)
MAX_HTML = 30 * 1024 * 1024
MAX_IMAGE = 20 * 1024 * 1024
MAX_DEPTH = 400


class ClipError(Exception):
    """An error the caller can act on; `hint` says how."""

    def __init__(self, message, hint=""):
        super().__init__(message)
        self.hint = hint


# --------------------------------------------------------------------------
# DOM
# --------------------------------------------------------------------------

VOID = set("area base br col embed hr img input link meta param source track wbr".split())
BLOCK = set(
    "address article aside blockquote body center dd details dialog div dl dt fieldset "
    "figcaption figure footer form h1 h2 h3 h4 h5 h6 header hr html iframe li main nav ol p "
    "pre section summary table tbody td tfoot th thead tr ul video audio".split()
)
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
CLOSES_P = BLOCK - {"td", "th", "tr", "tbody", "thead", "tfoot", "body", "html", "iframe", "video", "audio"}
# start tag -> (tags it implicitly closes, tags that bound the search)
IMPLIED_END = {
    "li": ({"li"}, {"ul", "ol"}),
    "dt": ({"dt", "dd"}, {"dl"}),
    "dd": ({"dt", "dd"}, {"dl"}),
    "tr": ({"tr"}, {"table"}),
    "td": ({"td", "th"}, {"table", "tr"}),
    "th": ({"td", "th"}, {"table", "tr"}),
    "tbody": ({"thead", "tbody", "tfoot"}, {"table"}),
    "tfoot": ({"thead", "tbody", "tfoot"}, {"table"}),
    "option": ({"option"}, {"select"}),
    "rt": ({"rt", "rp"}, {"ruby"}),
    "rp": ({"rt", "rp"}, {"ruby"}),
}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs=None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.parent = parent

    def get(self, name, default=""):
        return self.attrs.get(name) or default

    def elements(self):
        return [c for c in self.children if isinstance(c, Node)]

    def walk(self):
        """Yield self and all descendant elements in document order."""
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(node.elements()))

    def find_all(self, *tags):
        return [n for n in self.walk() if n.tag in tags and n is not self]

    def text(self):
        out, stack = [], [self]
        while stack:
            item = stack.pop()
            if isinstance(item, str):
                out.append(item)
            elif item.tag == "br":
                out.append("\n")
            elif item.tag not in ("script", "style", "template"):
                stack.extend(reversed(item.children))
        return "".join(out)

    def ancestors(self):
        node = self.parent
        while node:
            yield node
            node = node.parent

    def tokens(self):
        """Lower-cased class and id words, including the parts of hyphenated names."""
        raw = (self.get("class") + " " + self.get("id")).split()
        out = set()
        for word in raw:
            word = re.sub(r"([a-z])([A-Z])", r"\1-\2", word).lower()
            out.add(word)
            out.update(re.split(r"[-_]+", word))
        return out


class TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self.stack = [self.root]

    def _close_implied(self, closes, bounds):
        for i in range(len(self.stack) - 1, 0, -1):
            tag = self.stack[i].tag
            if tag in closes:
                del self.stack[i:]
                return
            if tag in bounds:
                return

    def handle_starttag(self, tag, attrs):
        if tag in IMPLIED_END:
            self._close_implied(*IMPLIED_END[tag])
        elif tag in CLOSES_P:
            self._close_implied({"p"}, BLOCK - {"p"} | {"button", "object"})
        parent = self.stack[-1]
        node = Node(tag, {k: v or "" for k, v in attrs}, parent)
        # Valueless attributes such as `hidden` or `checked` stay detectable by key.
        parent.children.append(node)
        if tag not in VOID and len(self.stack) < MAX_DEPTH:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        # In HTML `<div/>` is just `<div>`; only foreign (SVG/MathML) tags self-close.
        if tag not in VOID and any(n.tag in ("svg", "math") for n in self.stack):
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return
            # A stray inline end tag must not close the table cell around it.
            if self.stack[i].tag in ("td", "th") and tag not in BLOCK:
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def parse_html(html):
    builder = TreeBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------


def ssl_context():
    ctx = ssl.create_default_context()
    if not ctx.get_ca_certs() and not os.environ.get("SSL_CERT_FILE"):
        # python.org builds on macOS ship without CA certificates configured.
        for bundle in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.exists(bundle):
                ctx.load_verify_locations(bundle)
                break
        keychain = "/System/Library/Keychains/SystemRootCertificates.keychain"
        if sys.platform == "darwin" and os.path.exists(keychain):
            roots = subprocess.run(["/usr/bin/security", "find-certificate", "-a", "-p", keychain],
                                   capture_output=True, text=True, check=False).stdout
            if roots:
                ctx.load_verify_locations(cadata=roots)
    return ctx


def normalize_url(url):
    """Percent-encode non-ASCII URLs, and reject anything but http(s)."""
    url = url.strip()
    if re.match(r"^[\w-]+(\.[\w-]+)+(:\d+)?([/?#]|$)", url):
        url = "https://" + url
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ClipError(f"Not an http(s) URL: {url}", "For a saved page use --input FILE.")
    host = parts.hostname
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        host = host.encode("idna").decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    if parts.port:
        host += f":{parts.port}"
    safe = "%/:=&?~#+!$,;'@()*[]"
    return urllib.parse.urlunsplit(
        (parts.scheme, host, urllib.parse.quote(parts.path, safe),
         urllib.parse.quote(parts.query, safe), urllib.parse.quote(parts.fragment, safe))
    )


def is_public_host(host):
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    return all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


class PublicOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_public_host(urllib.parse.urlsplit(newurl).hostname or ""):
            raise urllib.error.URLError("redirect to a non-public address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get(url, limit, accept, timeout=30, public_only=False, referer=""):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": "ja,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
    }
    if referer:
        headers["Referer"] = referer
    handlers = [urllib.request.HTTPSHandler(context=ssl_context())]
    if public_only:
        handlers.append(PublicOnlyRedirect())
    opener = urllib.request.build_opener(*handlers)
    with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as res:
        body = res.read(limit + 1)
        if len(body) > limit:
            raise ClipError(f"Response is larger than {limit // 1024 // 1024} MB: {url}")
        encoding = (res.headers.get("Content-Encoding") or "").lower()
        if encoding == "gzip":
            body = gzip.decompress(body)
        elif encoding == "deflate":
            try:
                body = zlib.decompress(body)
            except zlib.error:
                body = zlib.decompress(body, -zlib.MAX_WBITS)
        return body, res.headers, res.geturl()


def decode_html(raw, header_charset=None):
    candidates = []
    if raw.startswith(b"\xef\xbb\xbf"):
        candidates.append("utf-8-sig")
    if header_charset:
        candidates.append(header_charset)
    match = re.search(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([\w-]+)", raw[:8192], re.I)
    if match:
        candidates.append(match.group(1).decode("ascii"))
    candidates += ["utf-8", "cp932", "euc_jp"]
    for name in candidates:
        if name.lower().replace("-", "_") in ("shift_jis", "x_sjis", "sjis"):
            name = "cp932"  # what browsers actually use for Shift_JIS
        try:
            return raw.decode(name)
        except (UnicodeDecodeError, LookupError):
            continue
    for name in candidates:
        try:
            return raw.decode(name, "replace")
        except LookupError:
            continue
    return raw.decode("utf-8", "replace")


def fetch_page(url):
    try:
        raw, headers, final = http_get(url, MAX_HTML, "text/html,application/xhtml+xml,*/*;q=0.5")
    except urllib.error.HTTPError as exc:
        hint = {
            401: "The page needs a sign-in: capture it from the browser with extract_page.js.",
            403: "The site refuses scripted access: capture it from a browser the user has open.",
            404: "Check the URL.",
            429: "Rate limited: wait before trying again.",
        }.get(exc.code, "Try again later, or capture it from the browser.")
        raise ClipError(f"HTTP {exc.code} for {url}", hint)
    except (urllib.error.URLError, OSError) as exc:
        if "CERTIFICATE" in str(exc):
            raise ClipError(f"Could not verify the certificate of {url}: {getattr(exc, 'reason', exc)}",
                            "Point SSL_CERT_FILE at a CA bundle, or use --render or --input. "
                            "Do not turn verification off.")
        raise ClipError(f"Could not fetch {url}: {getattr(exc, 'reason', exc)}",
                        "Check network access. In a sandbox without network, use --input FILE.")
    ctype = headers.get_content_type()
    if ctype not in ("text/html", "application/xhtml+xml", "text/plain", "application/xml", "text/xml"):
        raise ClipError(f"{url} is {ctype}, not a web page", "Use a tool meant for that file type.")
    html = decode_html(raw, headers.get_content_charset())
    if ctype == "text/plain":
        html = "<pre>" + html.replace("&", "&amp;").replace("<", "&lt;") + "</pre>"
    return html, final


def find_chrome():
    if os.environ.get("CHROME_PATH"):
        return os.environ["CHROME_PATH"]
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                 "microsoft-edge", "chrome", "msedge"):
        if shutil.which(name):
            return shutil.which(name)
    paths = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    ]
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                 os.environ.get("LOCALAPPDATA")):
        if base:
            paths += [base + r"\Google\Chrome\Application\chrome.exe",
                      base + r"\Microsoft\Edge\Application\msedge.exe"]
    return next((p for p in paths if os.path.exists(p)), None)


def render_page(url):
    """Let a headless browser run the page's JavaScript. Uses a blank profile: no sign-ins."""
    chrome = find_chrome()
    if not chrome:
        raise ClipError("--render needs Chrome, Chromium or Edge, and none was found",
                        "Set CHROME_PATH, or capture the page with extract_page.js.")
    profile = tempfile.mkdtemp(prefix="web-clipper-")
    out_path = os.path.join(profile, "dom.html")
    cmd = [chrome, "--headless=new", "--disable-gpu", "--no-first-run", "--mute-audio",
           "--disable-extensions", f"--user-data-dir={os.path.join(profile, 'profile')}",
           f"--user-agent={USER_AGENT}", "--virtual-time-budget=10000", "--dump-dom", url]
    try:
        # A file, not a pipe: Chrome helpers can hold a pipe open after the DOM is written.
        with open(out_path, "wb") as out:
            proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.DEVNULL)
            try:
                proc.wait(timeout=45)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        raw = Path(out_path).read_bytes()
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    if len(raw) < 100:
        raise ClipError(f"The headless browser returned no page for {url}",
                        "Capture the page with extract_page.js instead.")
    return decode_html(raw, "utf-8")


# --------------------------------------------------------------------------
# Metadata
# --------------------------------------------------------------------------


def squash(text):
    return re.sub(r"\s+", " ", text or "").strip()


def json_ld_items(doc):
    items = []

    def visit(value):
        if isinstance(value, list):
            for v in value:
                visit(v)
        elif isinstance(value, dict):
            items.append(value)
            visit(value.get("@graph"))
            visit(value.get("mainEntity"))

    for node in doc.find_all("script"):
        if "ld+json" in node.get("type"):
            try:
                visit(json.loads("".join(c for c in node.children if isinstance(c, str)), strict=False))
            except (ValueError, RecursionError):
                continue
    return items


def names_of(value):
    """Person/Organization names out of the many shapes JSON-LD allows."""
    if isinstance(value, str):
        return [] if value.startswith("http") else [squash(value)]
    if isinstance(value, dict):
        return names_of(value.get("name") or "")
    if isinstance(value, list):
        return [n for v in value for n in names_of(v)]
    return []


def normalize_date(value):
    value = squash(value)
    match = re.search(r"(\d{4})[-/.年]\s?(\d{1,2})[-/.月]\s?(\d{1,2})", value)
    if match:
        try:
            return dt.date(*map(int, match.groups())).isoformat()
        except ValueError:
            return value
    match = re.match(r"^(\d{4})(\d{2})(\d{2})(?:T|$)", value)
    if match:
        return "-".join(match.groups())
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return dt.datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    try:
        return email.utils.parsedate_to_datetime(value).date().isoformat()
    except (TypeError, ValueError, IndexError):
        return value


ARTICLE_TYPES = re.compile(r"Article|BlogPosting|Report|Recipe|Review|VideoObject|WebPage|QAPage|Product|Book")


def extract_metadata(doc, url):
    meta = {}
    for node in doc.find_all("meta"):
        key = (node.get("property") or node.get("name") or node.get("itemprop")).lower()
        if key and node.get("content"):
            meta.setdefault(key, node.get("content").strip())
    schema = {}
    items = [i for i in json_ld_items(doc) if ARTICLE_TYPES.search(str(i.get("@type", "")))]
    items.sort(key=lambda i: "WebPage" in str(i.get("@type")))  # specific types win
    for item in items:
        for key, value in item.items():
            schema.setdefault(key, value)

    def first(*keys):
        return next((squash(meta[k]) for k in keys if meta.get(k)), "")

    def schema_text(key):
        value = schema.get(key)
        return squash(value) if isinstance(value, str) else ""

    doc_title = next((squash(n.text()) for n in doc.find_all("title")
                      if not any(a.tag == "svg" for a in n.ancestors())), "")
    h1 = next((squash(n.text()) for n in doc.find_all("h1") if squash(n.text())), "")
    domain = re.sub(r"^www\.", "", urllib.parse.urlsplit(url).hostname or "")
    site = first("og:site_name", "application-name") or next(iter(names_of(schema.get("publisher"))), "")
    title = first("og:title", "twitter:title") or schema_text("headline") or doc_title or h1
    if site:
        title = re.sub(r"\s*[|\-–—:｜]\s*" + re.escape(site) + r"\s*$", "", title) or title
    else:  # "Topic - Wikipedia" on wikipedia.org
        head, sep, tail = title.rpartition(" - ")
        if sep and tail.lower() in domain.split("."):
            title = head

    authors = names_of(schema.get("author"))
    if not authors:
        authors = [a for a in [first("author", "article:author", "dc.creator", "citation_author")]
                   if a and not a.startswith("http")]
    if not authors:
        for node in doc.walk():
            if "author" in node.get("rel").split() or node.get("itemprop") == "author":
                text = squash(node.text())
                if 0 < len(text) <= 60:
                    authors = [text]
                    break

    published = (first("article:published_time", "datepublished", "date", "dc.date", "citation_publication_date",
                       "pubdate") or schema_text("datePublished") or schema_text("uploadDate"))
    if not published:
        scope = next(iter(doc.find_all("article", "main")), doc)
        published = next((n.get("datetime") for n in scope.find_all("time") if n.get("datetime")
                          and not re.search(r"modif|updat|更新", n.parent.text()[:200], re.I)), "")

    image = first("og:image", "og:image:url", "twitter:image")
    html = next(iter(doc.find_all("html")), None)
    return {
        "title": title or domain or "Untitled",
        "url": url,
        "domain": domain,
        "site": site or domain,
        "author": list(dict.fromkeys(a for a in authors if a)),
        "published": normalize_date(published) if published else "",
        "description": first("og:description", "description", "twitter:description")
        or schema_text("description"),
        "image": urllib.parse.urljoin(url, image) if image else "",
        "language": (html.get("lang") if html else "") or first("og:locale"),
        "_meta": meta,
        "_schema": schema,
    }


# --------------------------------------------------------------------------
# Main-content extraction
# --------------------------------------------------------------------------

DROP_ALWAYS = {"script", "style", "template", "noscript", "svg", "canvas", "object", "embed",
               "link", "meta", "head", "base"}
DROP_TAGS = {"nav", "footer", "form", "button", "select", "textarea", "dialog", "menu"}
DROP_ROLES = {"navigation", "banner", "contentinfo", "complementary", "search", "dialog", "menu",
              "menubar", "toolbar", "tooltip"}
DROP_TOKENS = {
    "ad", "ads", "advert", "advertisement", "adsbygoogle", "banner-ad", "breadcrumb", "breadcrumbs",
    "comments", "comment-list", "cookie", "consent", "disqus", "editsection", "mw-editsection",
    "modal", "navbar", "navbox", "newsletter", "noprint", "pager", "pagination", "popup", "promo",
    "recommend", "recommendation", "recommendations", "related", "screen-reader-text", "share",
    "sharing", "sidebar", "site-footer", "site-header", "skip-link", "social", "sns", "sponsored",
    "sr-only", "subscribe", "toc", "visually-hidden", "visuallyhidden", "widget",
}
# Class names that blog engines, wikis and docs tools give to the article body itself.
CONTENT_CLASSES = {"mw-parser-output", "markdown-body", "entry-content", "post-content", "post-body",
                   "article-body", "article-content", "article__body", "articlebody", "td-post-content",
                   "znc", "theme-doc-markdown", "story-body"}
CALLOUT_TOKENS = {"note", "msg", "message", "callout", "admonition", "warning", "tip", "info",
                  "important", "caution", "alert", "hint", "notice"}
CONTAINERS = {"div", "section", "article", "main", "td", "body", "center"}


def is_junk(node):
    if node.tag in DROP_TAGS:
        return True
    if "hidden" in node.attrs or node.get("aria-hidden") == "true":
        return True
    if re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", node.get("style"), re.I):
        return True
    if node.get("role") in DROP_ROLES:
        return True
    if node.tag in ("body", "html", "main", "article", "pre", "code"):
        return False
    tokens = node.tokens()
    if node.tag == "aside" and not tokens & CALLOUT_TOKENS:
        return True
    return bool(tokens & DROP_TOKENS)


def is_math(node):
    tokens = node.get("class").split()
    return node.tag == "math" or "katex" in tokens or "katex-display" in tokens or \
        "mwe-math-element" in tokens or node.tag == "mjx-container"


def text_len(node):
    return len(re.sub(r"\s+", "", node.text()))


def clean(root):
    """Drop page furniture. Never drops an element that holds most of the page's text:
    some sites wrap everything in a <form> or an unluckily named <div>."""
    total = None

    def visit(node):
        nonlocal total
        kept = []
        for child in node.children:
            if isinstance(child, Node):
                if child.tag in DROP_ALWAYS:
                    continue
                if is_math(child):
                    kept.append(child)
                    continue
                if is_junk(child):
                    if total is None:
                        total = text_len(root)
                    if text_len(child) * 2 < total or not total:
                        continue
                if child.tag != "pre":
                    visit(child)
            kept.append(child)
        node.children = kept

    visit(root)


def prose_score(root):
    """Readability-style scoring: text counts for its container and, halved, the one above,
    discounted by how much of it is links."""
    scores = {}

    def credit(node, amount):
        if node is not None:
            scores[id(node)] = (node, scores.get(id(node), (node, 0))[1] + amount)

    for node in root.walk():
        if node.tag not in BLOCK or node.tag in ("ul", "ol", "dl", "table", "tr", "tbody", "thead"):
            continue
        own = link = 0
        stack = [(c, False) for c in node.children]
        while stack:
            item, in_link = stack.pop()
            if isinstance(item, str):
                n = len(re.sub(r"\s+", "", item))
                own += n
                link += n if in_link else 0
            elif item.tag not in BLOCK:
                stack.extend((c, in_link or item.tag == "a") for c in item.children)
        amount = own - link * 1.5
        if own < 20 or amount <= 0:
            continue
        boxes = ([node] if node.tag in CONTAINERS else []) + \
            [a for a in node.ancestors() if a.tag in CONTAINERS]
        for box, weight in zip(boxes, (1, 0.5, 0.25)):
            credit(box, amount * weight)
    return sorted(scores.values(), key=lambda pair: -pair[1])


def match_selector(node, selector):
    """One compound selector: tag, #id, .class and [attr=value] parts."""
    match = re.match(r"^([\w-]*)((?:[#.][\w-]+|\[[\w-]+(?:=[^\]]+)?\])*)$", selector)
    if not match or not selector:
        raise ClipError(f"Unsupported selector: {selector}",
                        "Use a simple selector such as article, #content, div.post or [role=main].")
    if match.group(1) and node.tag != match.group(1).lower():
        return False
    for part in re.findall(r"[#.][\w-]+|\[[^\]]+\]", match.group(2)):
        if part[0] == "#" and node.get("id") != part[1:]:
            return False
        if part[0] == "." and part[1:] not in node.get("class").split():
            return False
        if part[0] == "[":
            name, _, value = part[1:-1].partition("=")
            if name not in node.attrs or (value and node.attrs[name] != value.strip("\"'")):
                return False
    return True


def find_main(doc, selector=None):
    root = find_root(doc, selector)
    if not selector:
        bodies = [n for n in root.walk() if set(n.get("class").lower().split()) & CONTENT_CLASSES]
        best = max(bodies, key=text_len, default=None)
        if best is not None and text_len(best) >= max(140, text_len(root) * 0.5):
            return best
    return root


def find_root(doc, selector=None):
    if selector:
        found = [n for n in doc.walk() if match_selector(n, selector)]
        if not found:
            raise ClipError(f"Nothing on the page matches the selector {selector}",
                            "Check the page's HTML, or leave --selector out.")
        root = found[0]
        for child in list(root.walk()):
            child.children = [c for c in child.children
                              if not (isinstance(c, Node) and c.tag in DROP_ALWAYS and not is_math(c))]
        return root

    body = next(iter(doc.find_all("body")), doc)
    clean(body)
    total = text_len(body)
    bodies = [n for n in body.walk() if n.get("itemprop") == "articleBody"]
    if len(bodies) == 1 and text_len(bodies[0]) >= 200:
        return bodies[0]
    mains = [n for n in body.walk() if n.tag == "main" or n.get("role") == "main"]
    main = max(mains, key=text_len, default=None)
    articles = [n for n in body.find_all("article") if not any(a.tag == "article" for a in n.ancestors())]
    if articles:
        best = max(articles, key=text_len)
        others = sum(text_len(a) for a in articles) - text_len(best)
        if text_len(best) >= 140 and others < text_len(best) * 0.5 and \
                (main is None or text_len(best) >= text_len(main) * 0.4):
            return best
    if main is not None and text_len(main) >= max(140, total * 0.3):
        return main
    ranked = prose_score(body)
    if ranked:
        best, score = ranked[0]
        # Text split over sibling sections: step up to the box that holds them all.
        while best.parent is not None and best.parent.tag in CONTAINERS and \
                text_len(best) < total * 0.4 and \
                any(n is best.parent and s >= score * 0.6 for n, s in ranked):
            best = best.parent
        if text_len(best) >= max(140, total * 0.25):
            return best
    return body


# --------------------------------------------------------------------------
# HTML -> Markdown
# --------------------------------------------------------------------------

CJK = "\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef"
BR = "\x00"  # placeholder for a hard line break while whitespace is collapsed


def escape_text(text):
    text = re.sub(r"([\\`*\[\]])", r"\\\1", text)
    text = re.sub(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])", r"\\_", text)
    text = re.sub(r"<(?=[A-Za-z/!?])", r"\\<", text)
    return text.replace("~~", r"\~\~").replace("==", r"\=\=")


def escape_line_start(line):
    line = re.sub(r"^(#{1,6})(?=\s|$)", r"\\\1", line)
    line = re.sub(r"^([>+-])(?=\s|$)", r"\\\1", line)
    line = re.sub(r"^(>)", r"\\\1", line)
    line = re.sub(r"^(-{3,}|={3,})\s*$", r"\\\1", line)
    return re.sub(r"^(\d{1,9})([.)])(?=\s|$)", r"\1\\\2", line)


def fence_for(text, char="`", minimum=3):
    longest = max((len(m) for m in re.findall(re.escape(char) + "+", text)), default=0)
    return char * max(minimum, longest + 1)


def mathml_to_tex(node):
    """Rough TeX for MathML that carries no TeX source: scripts, fractions, roots, symbols."""
    parts = []
    for child in node.children:
        text = mathml_to_tex(child) if isinstance(child, Node) else child.strip()
        if text or (isinstance(child, Node) and node.tag in ("msub", "msup", "msubsup", "mfrac")):
            parts.append(text)
    shapes = {"msub": "{0}_{{{1}}}", "msup": "{0}^{{{1}}}", "msubsup": "{0}_{{{1}}}^{{{2}}}",
              "munder": "{0}_{{{1}}}", "mover": "{0}^{{{1}}}", "munderover": "{0}_{{{1}}}^{{{2}}}",
              "mfrac": r"\frac{{{0}}}{{{1}}}", "mroot": r"\sqrt[{1}]{{{0}}}"}
    if node.tag in shapes and len(parts) == shapes[node.tag].count("{{{") + (node.tag not in ("mfrac",)):
        return shapes[node.tag].format(*parts)
    text = " ".join(parts)
    if node.tag == "msqrt":
        return r"\sqrt{" + text + "}"
    if node.tag == "mtext" and text:
        return r"\text{" + text + "}"
    return text


class MarkdownConverter:
    def __init__(self, base_url):
        self.base = base_url
        self.images = []

    def convert(self, node):
        blocks = [b for b in self.blocks(node) if b.strip()]
        text = "\n\n".join(blocks)
        return re.sub(r"\n{3,}", "\n\n", text) if "```" not in text else text

    # -- URLs ---------------------------------------------------------------

    def url(self, value):
        value = re.sub(r"[\t\r\n]", "", value or "").strip()
        if not value:
            return ""
        try:
            absolute = urllib.parse.urljoin(self.base, value)
            scheme = urllib.parse.urlsplit(absolute).scheme.lower()
        except ValueError:
            return ""
        if scheme and scheme not in ("http", "https", "mailto", "tel"):
            return ""  # javascript:, data:, blob: have no meaning in a note
        for char, code in ((" ", "%20"), ("(", "%28"), (")", "%29"), ("<", "%3C"), (">", "%3E")):
            absolute = absolute.replace(char, code)
        return absolute

    def image_source(self, node):
        candidates = [node.get(a) for a in ("data-src", "data-original", "data-lazy-src", "src")]
        srcset = node.get("srcset") or node.get("data-srcset")
        if not srcset and node.parent is not None and node.parent.tag == "picture":
            srcset = next((s.get("srcset") for s in node.parent.find_all("source") if s.get("srcset")), "")
        if srcset:
            candidates.append(re.split(r",\s+", srcset.strip())[-1].split()[0])
        return next((u for u in map(self.url, candidates) if u), "")

    def image(self, node):
        if node.get("width") in ("0", "1") and node.get("height") in ("0", "1"):
            return ""  # tracking pixel
        src = self.image_source(node)
        if not src:
            return ""
        if src not in self.images:
            self.images.append(src)
        alt = re.sub(r"([\[\]|\\])", r"\\\1", squash(node.get("alt")))
        return f"![{alt}]({src})"

    # -- Inline -------------------------------------------------------------

    def inline(self, node):
        """Inline Markdown for a node's children, whitespace not yet collapsed."""
        return "".join(self.inline_item(c) for c in node.children)

    def wrap(self, inner, mark):
        core = inner.strip(" \t\r\n" + BR)
        if not core:
            return inner
        lead = inner[: len(inner) - len(inner.lstrip(" \t\r\n" + BR))]
        tail = inner[len(inner.rstrip(" \t\r\n" + BR)):]
        if core.startswith(mark) and core.endswith(mark):
            return inner  # <b><strong>…
        return f"{lead}{mark}{core}{mark}{tail}"

    def inline_item(self, item):
        if isinstance(item, str):
            return escape_text(item.replace(BR, ""))
        tag = item.tag
        if is_math(item):
            return self.math(item)
        if tag in DROP_ALWAYS or tag in ("rp", "input", "button"):
            return ""
        if tag == "br":
            return BR
        if tag == "img":
            return self.image(item)
        if tag in ("strong", "b"):
            return self.wrap(self.inline(item), "**")
        if tag in ("em", "i"):
            return self.wrap(self.inline(item), "*")
        if tag in ("del", "s", "strike"):
            return self.wrap(self.inline(item), "~~")
        if tag == "mark":
            return self.wrap(self.inline(item), "==")
        if tag in ("code", "kbd", "samp", "tt"):
            text = squash(item.text())
            if not text:
                return ""
            mark = fence_for(text, minimum=1) if "`" in text else "`"
            pad = " " if text.startswith("`") or text.endswith("`") else ""
            return f"{mark}{pad}{text}{pad}{mark}"
        if tag in ("sup", "sub"):
            inner = self.inline(item)
            return f"<{tag}>{inner.strip()}</{tag}>" if inner.strip() else ""
        if tag == "rt":
            inner = self.inline(item).strip()
            return f"({inner})" if inner else ""
        if tag == "a":
            return self.link(item)
        if tag in ("iframe", "video", "audio"):
            return self.media(item)
        inner = self.inline(item)
        return f" {inner} " if tag in BLOCK else inner

    def link(self, node):
        inner = self.inline(node)
        core = re.sub(rf"[\s{BR}]+", " ", inner).strip()
        if not core or core in ("#", "¶", "§", "🔗"):
            return "" if core else inner
        href = self.url(node.get("href"))
        in_heading = any(a.tag in HEADINGS for a in node.ancestors())
        if not href or (in_heading and href.partition("#")[0] == self.url(self.base).partition("#")[0]):
            return inner  # headings often link to themselves
        lead = " " if inner[:1].isspace() else ""
        tail = " " if inner[-1:].isspace() else ""
        return f"{lead}[{core}]({href}){tail}"

    def math(self, node):
        annotation = next((n for n in node.walk() if n.tag == "annotation"
                           and "tex" in n.get("encoding").lower()), None)
        tex = annotation.text() if annotation else ""
        if not tex:
            mathnode = next((n for n in node.walk() if n.tag == "math"), node)
            tex = mathnode.get("alttext") or self.mediawiki_tex(mathnode)
            if not tex and mathnode.tag == "math":
                tex = mathml_to_tex(mathnode)
        if not tex:
            return escape_text(squash(node.text()))
        tex = squash(tex)
        wrapped = re.match(r"^\{\\displaystyle (.*)\}$", tex)  # MediaWiki
        tex = wrapped.group(1).strip() if wrapped else tex
        return f"$${tex}$$" if self.is_display_math(node) else f"${tex}$"

    @staticmethod
    def mediawiki_tex(node):
        try:
            return json.loads(node.get("data-mw"))["body"]["extsrc"]
        except (ValueError, KeyError, TypeError):
            return ""

    @staticmethod
    def is_display_math(node):
        return bool({"katex-display", "mwe-math-element-block"} & set(node.get("class").split())) or \
            node.get("display") in ("block", "true")

    def media(self, node):
        src = node.get("src") or node.get("data-src") or \
            next((s.get("src") for s in node.find_all("source") if s.get("src")), "")
        src = self.url(src)
        if not src:
            return ""
        match = re.search(r"youtube(?:-nocookie)?\.com/embed/([\w-]+)", src)
        if match:
            return f"![](https://www.youtube.com/watch?v={match.group(1)})"
        label = escape_text(squash(node.get("title"))) or {"iframe": "Embedded content", "video": "Video",
                                                          "audio": "Audio"}[node.tag]
        return f"[{label}]({src})"

    def finish_inline(self, text, hard_break="  \n"):
        text = re.sub(rf"(?<=[{CJK}])[ \t]*[\r\n]\s*(?=[{CJK}])", "", text)
        text = re.sub(r"[ \t\r\n\f\v]+", " ", text)
        lines = [line.strip() for line in text.split(BR)]
        while lines and not lines[0]:
            lines.pop(0)
        while lines and not lines[-1]:
            lines.pop()
        # Two or more <br> in a row are how older pages separate paragraphs.
        paragraphs, current = [], []
        for line in lines + [""]:
            if line:
                current.append(escape_line_start(line))
            elif current:
                paragraphs.append(hard_break.join(current))
                current = []
        return paragraphs

    def inline_line(self, node):
        """A node's inline content on a single line (headings, captions)."""
        return re.sub(r"\s+", " ", " ".join(self.finish_inline(self.inline(node), " "))).strip()

    # -- Blocks -------------------------------------------------------------

    @staticmethod
    def has_block(node):
        return any(n.tag in BLOCK or (is_math(n) and MarkdownConverter.is_display_math(n))
                   for n in node.walk() if n is not node)

    def blocks(self, node):
        out, run = [], []

        def flush():
            if run:
                out.extend(self.finish_inline("".join(run)))
                run.clear()

        for child in node.children:
            if isinstance(child, Node):
                if is_math(child):
                    if self.is_display_math(child):
                        flush()
                        out.append(self.math(child))
                    else:
                        run.append(self.math(child))
                    continue
                if child.tag in BLOCK:
                    flush()
                    out.extend(self.block(child))
                    continue
                if child.tag == "a" and self.has_block(child):
                    flush()
                    out.extend(self.block_link(child))
                    continue
                if child.tag not in DROP_ALWAYS and self.has_block(child):
                    flush()
                    out.extend(self.blocks(child))
                    continue
            run.append(self.inline_item(child))
        flush()
        return out

    def block_link(self, node):
        heading = next((n for n in node.walk() if n.tag in HEADINGS), None)
        if heading is None:
            return self.finish_inline(self.link(node))
        out, href = [], self.url(node.get("href"))
        for text in self.blocks(node):
            match = re.match(r"^(#+) (.*)$", text)
            out.append(f"{match.group(1)} [{match.group(2)}]({href})"
                       if match and href and "](" not in text else text)
        return out

    def block(self, node):
        tag = node.tag
        if tag in HEADINGS:
            text = self.inline_line(node)
            return [f"{'#' * int(tag[1])} {text}"] if text else []
        if tag == "hr":
            return ["---"]
        if tag == "pre":
            return self.code_block(node)
        if tag in ("ul", "ol"):
            text = self.list(node)
            return [text] if text else []
        if tag == "blockquote" or (tag in ("aside", "div") and "alert" == node.get("role")) or tag == "aside":
            parts = self.blocks(node)
            return self.quote(parts[1:] if parts[:1] == ["!"] else parts)  # "!" is a callout's icon
        if tag == "table":
            return self.table(node)
        if tag == "dl":
            return self.definition_list(node)
        if tag == "figcaption":
            text = self.inline_line(node)
            return [self.wrap(text, "*")] if text else []
        if tag == "summary":
            text = self.inline_line(node)
            return [self.wrap(text, "**")] if text else []
        if tag in ("iframe", "video", "audio"):
            text = self.media(node)
            return [text] if text else []
        return self.blocks(node)

    @staticmethod
    def quote(blocks):
        text = "\n\n".join(b for b in blocks if b.strip())
        if not text:
            return []
        return ["\n".join("> " + line if line else ">" for line in text.split("\n"))]

    @staticmethod
    def code_text(node):
        out = []

        def visit(item):
            if isinstance(item, str):
                out.append(item)
                return
            if item.tag in ("button", "script", "style") or item.tokens() & {"gutter", "lineno", "linenos"}:
                return
            if item.tag == "br":
                out.append("\n")
                return
            for child in item.children:
                visit(child)
            if item.tag in ("div", "p", "li", "tr") and "".join(out[-1:])[-1:] != "\n":
                out.append("\n")

        visit(node)
        return "".join(out).replace("\r\n", "\n").replace("\u00a0", " ")

    def code_block(self, node):
        text = re.sub(r"^(?:[ \t]*\n)+", "", self.code_text(node)).rstrip()
        if not text:
            return []
        language = ""
        nodes = [node] + [n for n in node.walk() if n.tag == "code"][:1] + list(node.ancestors())[:3]
        for n in nodes:
            language = n.get("data-lang") or n.get("data-language")
            match = re.search(r"(?:^|\s)(?:language-|lang-|highlight-source-|brush:\s*)([\w+#.-]+)", n.get("class"))
            language = language or (match.group(1) if match else "")
            if language:
                break
        language = re.sub(r"[^\w+#.-]", "", language)
        if language.lower() in ("text", "plaintext", "plain", "none"):
            language = ""
        fence = fence_for(text)
        return [f"{fence}{language}\n{text}\n{fence}"]

    def list(self, node):
        ordered = node.tag == "ol"
        start = node.get("start")
        number = int(start) if re.match(r"^\d{1,9}$", start) else 1
        items = []
        for child in node.elements():
            if child.tag in ("ul", "ol"):  # invalid but common nesting
                nested = self.list(child)
                if nested:
                    items.append("\n".join("    " + l if l else l for l in nested.split("\n")))
                continue
            if child.tag != "li":
                items_text = self.blocks(child)
            else:
                items_text = self.blocks(child)
            parts = [b for b in items_text if b.strip()]
            if not parts:
                continue
            marker = f"{number}. " if ordered else "- "
            number += 1
            box = next((n for n in child.walk() if n.tag == "input" and n.get("type") == "checkbox"
                        and next((a for a in n.ancestors() if a.tag == "li"), None) is child), None)
            check = "" if box is None else ("[x] " if "checked" in box.attrs else "[ ] ")
            # Keep "text + nested list" tight; anything richer needs blank lines.
            tight = all(re.match(r"^(?:- |\d+\. )", p) for p in parts[1:])
            body = ("\n" if tight else "\n\n").join(parts)
            pad = " " * len(marker)
            lines = (check + body).split("\n")
            items.append("\n".join([marker + lines[0]] + [pad + l if l else l for l in lines[1:]]))
        loose = any("\n\n" in i for i in items)
        return ("\n\n" if loose else "\n").join(items)

    def definition_list(self, node):
        out = []
        for child in node.walk():
            if child.tag not in ("dt", "dd") or \
                    next((a for a in child.ancestors() if a.tag == "dl"), None) is not node:
                continue
            if child.tag == "dt":
                text = self.inline_line(child)
                if text:
                    out.append(self.wrap(text, "**"))
            else:
                out.extend(self.blocks(child))
        return out

    def table(self, node):
        def owned(n):
            return next((a for a in n.ancestors() if a.tag == "table"), None) is node

        rows = [r for r in node.find_all("tr") if owned(r)]
        rows = [[c for c in r.elements() if c.tag in ("td", "th")] for r in rows]
        rows = [r for r in rows if r]
        caption = next((self.inline_line(c) for c in node.elements() if c.tag == "caption"), "")
        layout = (node.get("role") in ("presentation", "none") or max(map(len, rows), default=0) <= 1
                  or any(n.tag in ("pre", "table") for n in node.walk() if n is not node))
        if layout:
            out = [caption] if caption else []
            for row in rows:
                for cell in row:
                    if not cell.tokens() & {"gutter", "lineno", "linenos"}:
                        out.extend(self.blocks(cell))
            return out

        def span(cell, name):
            value = cell.get(name)
            return min(max(int(value), 1), 50) if re.match(r"^\d{1,4}$", value) else 1

        grid, carry = [], {}  # carry: column -> rows still covered by a rowspan
        for row in rows:
            line, cells = [], iter(row)
            cell = next(cells, None)
            while cell is not None or any(c >= len(line) and n > 0 for c, n in carry.items()):
                column = len(line)
                if carry.get(column, 0) > 0:
                    carry[column] -= 1
                    line.append("")
                    continue
                if cell is None:
                    line.append("")
                    continue
                for offset in range(span(cell, "colspan")):
                    if span(cell, "rowspan") > 1:
                        carry[column + offset] = span(cell, "rowspan") - 1
                    line.append(self.cell(cell) if offset == 0 else "")
                cell = next(cells, None)
            grid.append(line)
        width = max(map(len, grid))
        grid = [r + [""] * (width - len(r)) for r in grid]
        if not any(any(r) for r in grid):
            return []
        # Markdown always needs a header row; use an empty one if the page's first row is data.
        header_ok = any(c.tag == "th" for c in rows[0]) and not (
            rows[0][0].tag == "th" and len(rows[0]) > 1 and all(c.tag == "td" for c in rows[0][1:]))
        if not header_ok:
            in_thead = rows[0][0].parent.parent is not None and rows[0][0].parent.parent.tag == "thead"
            if not in_thead:
                grid.insert(0, [""] * width)
        lines = ["| " + " | ".join(r) + " |" for r in grid]
        lines.insert(1, "| " + " | ".join(["---"] * width) + " |")
        return ([caption] if caption else []) + ["\n".join(lines)]

    def cell(self, node):
        text = "<br>".join(b for b in self.blocks(node) if b.strip())
        text = re.sub(r" *\n+ *", "<br>", text)
        return re.sub(r"(?<!\\)\|", r"\\|", text)


# --------------------------------------------------------------------------
# Templates (a subset of Obsidian Web Clipper's template JSON)
# --------------------------------------------------------------------------


def format_date(value, fmt="YYYY-MM-DD"):
    if isinstance(value, dt.datetime):
        moment = value
    else:
        try:
            moment = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return str(value)
    codes = {"YYYY": "%Y", "YY": "%y", "MMMM": "%B", "MMM": "%b", "MM": "%m", "DD": "%d",
             "HH": "%H", "mm": "%M", "ss": "%S", "dddd": "%A", "ddd": "%a"}
    return re.sub("YYYY|YY|MMMM|MMM|MM|DD|HH|mm|ss|dddd|ddd", lambda m: moment.strftime(codes[m.group()]), fmt)


def safe_name(text, max_bytes=180):
    """A file name valid on macOS, Windows, Linux and in Obsidian links."""
    text = re.sub(r'[\\/:*?"<>|#^\[\]\x00-\x1f\x7f]', " ", str(text))
    text = squash(text).strip(". ")
    while len(text.encode("utf-8")) > max_bytes:
        text = text[:-1]
    text = text.strip(". ")
    if re.match(r"^(con|prn|aux|nul|com\d|lpt\d)$", text, re.I):
        text += "_"
    return text


def split_outside_quotes(text, sep):
    parts, current, quote = [], "", ""
    for char in text:
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == sep:
            parts.append(current)
            current = ""
            continue
        current += char
    return parts + [current]


def apply_filter(value, spec, warnings):
    name, *args = [p.strip() for p in split_outside_quotes(spec, ":")]
    args = [a.strip("()").strip("\"'") if a[:1] in "\"'(" else a for a in args]
    arg = args[0] if args else ""

    def each(fn):
        return [fn(str(v)) for v in value] if isinstance(value, list) else fn(str(value))

    def blockquote(text):
        return "\n".join("> " + line if line else ">" for line in text.split("\n")) if text else ""

    simple = {
        "lower": str.lower, "upper": str.upper, "trim": str.strip, "capitalize": str.capitalize,
        "title": str.title, "safe_name": safe_name, "blockquote": blockquote,
        "kebab": lambda s: re.sub(r"[\W_]+", "-", s).strip("-").lower(),
        "snake": lambda s: re.sub(r"[\W_]+", "_", s).strip("_").lower(),
        "wikilink": lambda s: f"[[{s}]]" if s else "",
    }
    if name in simple:
        return each(simple[name])
    if name == "date":
        return each(lambda s: format_date(s, arg or "YYYY-MM-DD"))
    if name == "split":
        return [v for v in str(value).split(arg or ",") if v] if not isinstance(value, list) else value
    if name == "join":
        return (arg or ",").replace("\\n", "\n").join(value) if isinstance(value, list) else value
    if name == "first":
        return value[0] if isinstance(value, list) and value else value
    if name == "list":
        return "\n".join(f"- {v}" for v in value) if isinstance(value, list) else (f"- {value}" if value else "")
    if name == "replace":
        old, new = (args + [""])[:2]
        return each(lambda s: s.replace(old, new)) if old else value
    if name == "slice":
        bounds = [int(x) if x.strip() else None for x in arg.split(",")]
        return value[slice(*bounds)]
    warnings.append(f"Unsupported template filter ignored: {name}")
    return value


class Renderer:
    def __init__(self, variables, warnings):
        self.vars = variables
        self.warnings = warnings

    def lookup(self, name):
        if name in self.vars:
            return self.vars[name]
        if name.startswith("meta:"):
            return self.vars["_meta"].get(re.sub(r"^(name|property):", "", name[5:]).lower(), "")
        if name.startswith("schema:"):
            value = self.vars["_schema"]
            for key in re.sub(r"^@\w+:", "", name[7:]).split("."):
                value = value.get(key, "") if isinstance(value, dict) else ""
            return value if isinstance(value, (str, int, float)) else names_of(value)
        self.warnings.append(f"Template variable has no value: {name} (pass it with --set)")
        return ""

    def value(self, expression):
        name, *filters = split_outside_quotes(expression, "|")
        value = self.lookup(name.strip())
        for spec in filters:
            try:
                value = apply_filter(value, spec.strip(), self.warnings)
            except (ValueError, IndexError) as exc:
                self.warnings.append(f"Template filter failed: {spec.strip()} ({exc})")
        return value

    def render(self, template, transform=lambda s: s):
        def replace(match):
            value = self.value(match.group(1))
            return transform(", ".join(map(str, value)) if isinstance(value, list) else str(value))

        return re.sub(r"\{\{(.*?)\}\}", replace, template, flags=re.S)

    def prop(self, template, kind):
        single = re.match(r"^\s*\{\{((?:(?!\}\}).)*)\}\}\s*$", template, re.S)
        value = self.value(single.group(1)) if single else self.render(template)
        if kind == "multitext":
            if isinstance(value, list):
                return [str(v) for v in value if str(v).strip()]
            return [v.strip() for v in re.split(r",(?![^\[]*\]\])", str(value)) if v.strip()]
        text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
        if kind == "number":
            text = re.sub(r"[^\d.\-]", "", text)
            try:
                number = float(text)
                return int(number) if number.is_integer() else number
            except ValueError:
                return None
        if kind == "checkbox":
            return text.strip().lower() in ("true", "1", "yes")
        return text


def yaml_scalar(value, kind="text"):
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if kind in ("date", "datetime") and re.match(r"^\d{4}-\d{2}-\d{2}(T[\d:]+)?$", value):
        return value
    # A JSON string is a valid YAML double-quoted scalar, whatever the page put in it.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\x7f").replace("\u2028", "\\u2028") \
        .replace("\u2029", "\\u2029").replace("\x85", "\\x85")


def frontmatter(properties):
    lines = ["---"]
    for name, value, kind in properties:
        key = name if re.match(r"^[A-Za-z_\u3040-\u9fff][\w\u3040-\u9fff-]*$", name) else yaml_scalar(name)
        if isinstance(value, list):
            lines.append(f"{key}:" + ("" if value else " []"))
            lines += [f"  - {yaml_scalar(v)}" for v in value]
        else:
            lines.append(f"{key}: {yaml_scalar(value, kind)}".rstrip())
    return "\n".join(lines + ["---"])


def load_template(name, url):
    if name:
        path = Path(name).expanduser()
        if not path.is_file():
            path = TEMPLATE_DIR / f"{name}.json"
        if not path.is_file():
            available = ", ".join(sorted(p.stem for p in TEMPLATE_DIR.glob("*.json")))
            raise ClipError(f"Template not found: {name}", f"Available: {available}, or a path to a JSON file.")
        return read_template(path)
    for path in sorted(TEMPLATE_DIR.glob("*.json")):
        template = read_template(path)
        for trigger in template.get("triggers") or []:
            if trigger.startswith("schema:"):
                continue
            if len(trigger) > 2 and trigger[0] == trigger[-1] == "/":
                if re.search(trigger[1:-1], url):
                    return template
            elif url.startswith(trigger):
                return template
    return read_template(TEMPLATE_DIR / "default.json")


def read_template(path):
    try:
        template = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ClipError(f"Template {path} is not valid JSON: {exc}")
    if not isinstance(template, dict):
        raise ClipError(f"Template {path} must be a JSON object")
    template.setdefault("name", path.stem)
    return template


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
               "image/avif": ".avif", "image/svg+xml": ".svg", "image/bmp": ".bmp"}


def download_images(markdown, urls, note_path, page_url, warnings):
    """Save images beside the note and point the Markdown at the local copies."""
    folder = note_path.parent / "attachments" / safe_name(note_path.stem, 100)
    page_host = urllib.parse.urlsplit(page_url).hostname
    saved = 0
    for url in urls:
        if f"]({url})" not in markdown:
            continue
        try:
            host = urllib.parse.urlsplit(url).hostname or ""
            # A public page must not make this machine request addresses on its private network.
            if host != page_host and not is_public_host(host):
                raise ClipError("not a public address")
            body, headers, _ = http_get(normalize_url(url), MAX_IMAGE, "image/*", 20,
                                        public_only=host != page_host, referer=page_url)
            extension = IMAGE_TYPES.get(headers.get_content_type())
            if not extension:
                raise ClipError(f"unexpected type {headers.get_content_type()}")
        except (ClipError, OSError, ValueError, EOFError, zlib.error) as exc:
            warnings.append(f"Image kept as a remote link: {url} ({exc})")
            continue
        folder.mkdir(parents=True, exist_ok=True)
        stem = safe_name(urllib.parse.unquote(Path(urllib.parse.urlsplit(url).path).stem), 60) or "image"
        name = f"{stem}-{hashlib.sha256(url.encode()).hexdigest()[:8]}{extension}"
        (folder / name).write_bytes(body)
        relative = urllib.parse.quote(f"attachments/{folder.name}/{name}")
        markdown = markdown.replace(f"]({url})", f"]({relative})")
        saved += 1
    return markdown, saved


def count_words(text):
    """CJK characters count one each, other words by whitespace."""
    cjk = len(re.findall(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", text))
    return cjk + len(re.findall(r"[A-Za-z0-9\u00c0-\u024f]+(?:['’-][A-Za-z0-9]+)*", text))


def strip_leading_title(markdown, title):
    match = re.match(r"^# (.+)(?:\n+|$)", markdown)
    if match:
        plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", match.group(1))

        def key(text):
            return re.sub(r"[\W_]+", "", text).lower()

        if key(plain) == key(title):
            return markdown[match.end():]
    return markdown


def apply_highlights(markdown, highlights, warnings):
    for text in highlights:
        pattern = r"\s+".join(re.escape(escape_text(part)) for part in text.split())
        markdown, hits = re.subn(pattern, lambda m: f"=={m.group()}==", markdown, count=1)
        if not hits:
            warnings.append(f"Highlight not found in the text: {text[:60]}")
    return markdown


def read_input(path):
    """A saved HTML file, or the JSON that extract_page.js returns."""
    raw = sys.stdin.buffer.read() if path == "-" else Path(path).expanduser().read_bytes()
    if raw.lstrip()[:1] in (b"{", b'"'):
        try:
            data = json.loads(raw)
            if isinstance(data, str):  # some browser tools return the string JSON-encoded again
                data = json.loads(data)
            return data
        except ValueError as exc:
            raise ClipError(f"{path} looks like extract_page.js output but is not valid JSON: {exc}",
                            "It was probably cut off: read it in slices (see references/environments.md).")
    return {"html": decode_html(raw)}


def build_page(args):
    """Return (document tree, page URL, selection HTML)."""
    if args.input:
        data = read_input(args.input)
        html, selection = data.get("html") or "", data.get("selectionHtml") or ""
        doc = parse_html(html)
        url = args.url or data.get("url") or ""
        if not url:
            for node in doc.find_all("link", "meta"):
                if "canonical" in node.get("rel").split():
                    url = node.get("href")
                elif node.get("property") == "og:url":
                    url = url or node.get("content")
        if not url:
            raise ClipError("The saved page does not say where it came from", "Pass its address with the URL argument.")
        return doc, normalize_url(url), selection
    if not args.url:
        raise ClipError("Give a URL or --input FILE")
    url = normalize_url(args.url)
    if args.render:
        return parse_html(render_page(url)), url, ""
    html, final = fetch_page(url)
    return parse_html(html), final, ""


def clip(args):
    warnings = []
    doc, url, selection = build_page(args)
    info = extract_metadata(doc, url)
    base = next((n.get("href") for n in doc.find_all("base") if n.get("href")), "")
    converter = MarkdownConverter(urllib.parse.urljoin(url, base) if base else url)

    if selection and not args.full_page:
        root = parse_html(selection)
    else:
        root = find_main(doc, args.selector)
    content = converter.convert(root).strip()
    info["title"] = args.title or info["title"]
    if not (selection and not args.full_page):
        content = strip_leading_title(content, info["title"]).strip()
    words = count_words(re.sub(r"\]\([^)]*\)", "]", content))
    if words < 50 and not selection:
        warnings.append("Very little text was extracted. If the page needs JavaScript try --render; "
                        "if it needs a sign-in capture it from the browser.")
    content = apply_highlights(content, args.highlight, warnings)

    now = dt.datetime.now().replace(microsecond=0)
    variables = dict(info, content=content, words=words, date=now.isoformat(), time=now.isoformat(),
                     highlights=args.highlight, selection=content if selection else "",
                     tags=[t.strip().lstrip("#") for t in args.tags.split(",") if t.strip()])
    for pair in args.set:
        name, sep, value = pair.partition("=")
        if not sep:
            raise ClipError(f"--set needs name=value, got: {pair}")
        variables[name.strip()] = value

    template = load_template(args.template, url)
    renderer = Renderer(variables, warnings)
    if "{%" in json.dumps(template):
        warnings.append("Template logic ({% ... %}) is not supported and was left as is")
    stem = safe_name(renderer.render(template.get("noteNameFormat") or "{{title}}")) or "Untitled"
    properties = []
    for prop in template.get("properties") or []:
        kind = prop.get("type") or "text"
        value = renderer.prop(str(prop.get("value", "")), kind)
        if prop["name"] == "tags":
            value = value if isinstance(value, list) else [value]
            value = list(dict.fromkeys(value + variables["tags"]))
        properties.append((prop["name"], value, kind))
    body = renderer.render(template.get("noteContentFormat") or "{{content}}").strip()

    # Page-supplied text in a folder name must not be able to leave the output folder.
    subfolder = renderer.render(template.get("path") or "", transform=safe_name)
    parts = [safe_name(p) for p in re.split(r"[\\/]+", subfolder)]
    out_dir = Path(args.output_dir or os.environ.get("WEB_CLIPPER_DIR") or "clippings").expanduser()
    folder = out_dir.joinpath(*[p for p in parts if p])
    path = folder / f"{stem}.md"
    head = frontmatter(properties) + "\n\n" if properties else ""

    if args.stdout:
        print(head + body)
        for warning in dict.fromkeys(warnings):
            print(f"warning: {warning}", file=sys.stderr)
        return None

    action = "created"
    if path.exists():
        if args.on_exist == "skip":
            return {"action": "skipped", "path": str(path.resolve()), "title": info["title"], "warnings": []}
        if args.on_exist == "unique":
            number = 2
            while path.exists():
                path = folder / f"{stem} {number}.md"
                number += 1
        else:
            action = {"overwrite": "overwritten", "append": "appended"}[args.on_exist]
    folder.mkdir(parents=True, exist_ok=True)
    saved = 0
    if args.download_images:
        body, saved = download_images(body, converter.images, path, url, warnings)
    if action == "appended":
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"\n\n---\n\n{body}\n")
    else:
        path.write_text(head + body + "\n", encoding="utf-8")
    return {
        "action": action, "path": str(path.resolve()), "title": info["title"], "source": url,
        "author": variables["author"], "published": variables["published"], "template": template["name"],
        "words": words, "images": len(converter.images), "images_saved": saved,
        "warnings": list(dict.fromkeys(warnings)),
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Clip a web page to Markdown with YAML frontmatter.")
    parser.add_argument("url", nargs="?", help="page address (with --input: the address it was saved from)")
    parser.add_argument("-i", "--input", help="saved HTML, or JSON from extract_page.js; - for stdin")
    parser.add_argument("-o", "--output-dir", help="folder to save in (default: $WEB_CLIPPER_DIR or ./clippings)")
    parser.add_argument("-t", "--template", help="template name in assets/templates, or a JSON file")
    parser.add_argument("--tags", default="", help="extra tags, comma separated")
    parser.add_argument("--title", help="override the title")
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="set a template variable")
    parser.add_argument("--highlight", action="append", default=[], metavar="TEXT", help="mark a passage ==like this==")
    parser.add_argument("--selector", help="clip only this element, e.g. article, #content, div.post")
    parser.add_argument("--full-page", action="store_true", help="ignore the selection in --input JSON")
    parser.add_argument("--render", action="store_true", help="run the page's JavaScript in headless Chrome first")
    parser.add_argument("--download-images", action="store_true", help="save images beside the note")
    parser.add_argument("--on-exist", choices=["unique", "skip", "overwrite", "append"], default="unique")
    parser.add_argument("--stdout", action="store_true", help="print the note instead of saving it")
    args = parser.parse_args(argv)
    if args.render and args.input:
        parser.error("--render fetches the page itself; it cannot be used with --input")
    return args


def main(argv=None):
    sys.setrecursionlimit(10000)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parse_args(argv)
    try:
        report = clip(args)
    except ClipError as exc:
        print(json.dumps({"error": str(exc), "hint": exc.hint}, ensure_ascii=False), file=sys.stderr)
        return 1
    except OSError as exc:
        print(json.dumps({"error": str(exc), "hint": ""}, ensure_ascii=False), file=sys.stderr)
        return 1
    if report is not None:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
