from __future__ import annotations

import html
import re
from urllib.parse import quote, urlsplit, unquote
from xml.etree import ElementTree as ET

import bleach
import markdown

# Allowlist: no script/style/iframe/object/embed/form; no event handlers.
ALLOWED_TAGS = [
    "a","p","br","hr","blockquote","pre","code","em","strong","ul","ol","li",
    "h1","h2","h3","h4","h5","h6","table","thead","tbody","tr","th","td",
    "img","figure","figcaption","sup","sub","kbd","del","span","div",
]
ALLOWED_ATTRS = {
    "a": ["href", "title"],
    "img": ["src", "alt", "title", "width", "height"],
    "code": ["class"],
    "th": ["align"], "td": ["align"],
    "span": ["class"], "div": ["class"],
}
# Links may point to http(s)/mailto but images are restricted to local content only.
ALLOWED_PROTOCOLS = ["http", "https", "mailto"]
DROP_TAGS = ["script", "style", "iframe", "object", "embed", "form", "meta", "link", "base"]

_MD_LINK_RE = re.compile(r"(!?\[[^\]]*\])\(([^)]+)\)")
_ALLOWED_LOCAL_PREFIXES = ("/content/",)


def _is_allowed_url(url: str, *, allow_local: bool, allow_remote_http: bool = False) -> bool:
    raw = (url or "").strip()
    if not raw:
        return False
    if raw.startswith("//"):
        return False
    if any(ord(c)<32 or ord(c)==127 for c in raw) or "\\" in raw:
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    scheme = (parts.scheme or "").lower()
    if scheme in {"javascript", "vbscript", "data", "file", "blob"}:
        return False
    if scheme in {"http", "https", "mailto"}:
        return bool(allow_remote_http)
    if scheme:
        return False
    # relative / local
    if not allow_local:
        return False
    decoded = unquote(raw)
    if "%" in decoded or "\\" in decoded or any(ord(c)<32 or ord(c)==127 for c in decoded):
        return False
    if ".." in urlsplit(decoded).path.split("/") or decoded.startswith("//"):
        return False
    if raw.startswith("/"):
        return raw.startswith(_ALLOWED_LOCAL_PREFIXES) and not parts.query and not parts.fragment
    # relative path without scheme: allowed only as local lesson asset (no traversal)
    if ".." in raw.replace("\\", "/").split("/"):
        return False
    return True


def _rewrite_markdown_links(text: str, *, local_prefix: str = "") -> str:
    def repl(match: re.Match[str]) -> str:
        label, target = match.group(1), match.group(2).strip()
        if target.startswith("<") and target.endswith(">"):
            target = target[1:-1].strip()
        # Strip dangerous wrappers/controls.
        target = "".join(ch for ch in target if ch >= " " and ch != "\x7f")
        is_image = label.startswith("!")
        allow_remote = (not is_image)  # links may go to https/mailto; images local-only
        if not _is_allowed_url(target, allow_local=bool(local_prefix), allow_remote_http=allow_remote):
            # For disallowed targets keep visible label text only.
            text_label = label[1:] if is_image else label
            return text_label
        if local_prefix and not urlsplit(target).scheme and not target.startswith("/"):
            # local relative asset
            clean = target.replace("\\", "/").lstrip("/")
            parts = [p for p in clean.split("/") if p not in {"", "."}]
            if any(p == ".." for p in parts):
                text_label = label[1:] if is_image else label
                return text_label
            safe = "/".join(quote(p, safe="._-() %") for p in parts)
            target = local_prefix.rstrip("/") + "/" + safe
        # re-validate final URL
        if not _is_allowed_url(target, allow_local=True, allow_remote_http=allow_remote):
            text_label = label[1:] if is_image else label
            return text_label
        # Markdown renderer will escape; keep target as-is.
        return f"{label}({target})"

    return _MD_LINK_RE.sub(repl, text)


def render_markdown_safe(text: str, *, trusted_local_prefix: str = "") -> str:
    """Render Markdown to HTML and sanitize with an allowlist.

    trusted_local_prefix: only used for local content assets (e.g. /content/<folder>/).
    External http(s) links are allowed but rendered as plain links without active content.
    Raw HTML/scripts/event handlers are removed.
    """
    if not text:
        return ""
    prepared = _rewrite_markdown_links(text, local_prefix=trusted_local_prefix)
    raw_html = markdown.markdown(
        prepared,
        extensions=["extra", "tables", "fenced_code", "sane_lists"],
        output_format="html5",
    )
    def allowed_attribute(tag, name, value):
        if name not in ALLOWED_ATTRS.get(tag, ()):
            return False
        if name in {"href", "src"}:
            return _is_allowed_url(value, allow_local=bool(trusted_local_prefix) and value.startswith(trusted_local_prefix), allow_remote_http=(tag == "a"))
        return True

    cleaned = bleach.clean(
        raw_html,
        tags=ALLOWED_TAGS,
        attributes=allowed_attribute,
        protocols=ALLOWED_PROTOCOLS,
        strip=True,
        strip_comments=True,
    )
    # Ensure links do not leak opener; bleach linkify not used.
    cleaned = re.sub(r"<a\s+", '<a rel="nofollow noopener" target="_self" ', cleaned)
    return cleaned


def render_user_markdown(text: str) -> str:
    """User-authored Markdown: same sanitizer, no local asset rewriting."""
    return render_markdown_safe(text, trusted_local_prefix="")


def looks_like_unsafe_svg(content: bytes) -> str | None:
    """Only passive SVG primitives. No DTD, references, CSS or active elements."""
    if len(content) > 2_000_000:
        return "SVG exceeds size limit"
    try:
        text = content.decode("utf-8-sig", errors="strict")
        if re.search(r"<!|<\?(?!xml\s)", text, re.I) or "\x00" in text:
            return "SVG contains declaration or processing instruction"
        root = ET.fromstring(text)
    except (UnicodeError, ET.ParseError, ValueError):
        return "Invalid SVG XML"
    ns = "{http://www.w3.org/2000/svg}"
    tags = set("svg g rect circle ellipse line polyline polygon path text tspan title desc".split())
    attrs = set("viewBox width height x y x1 y1 x2 y2 cx cy r rx ry d points fill stroke stroke-width stroke-linecap stroke-linejoin stroke-dasharray fill-opacity stroke-opacity opacity font-family font-size font-weight text-anchor dominant-baseline transform role aria-label dx dy preserveAspectRatio".split())
    if root.tag != ns + "svg":
        return "Invalid SVG root"
    for element in root.iter():
        if not element.tag.startswith(ns) or element.tag[len(ns):] not in tags:
            return "Unsupported SVG element"
        for name, value in element.attrib.items():
            if name not in attrs or re.search(r"url\s*\(|javascript:|data:|https?:|\\", value, re.I):
                return "Unsupported SVG attribute"
    return None
