"""Plain-text social payloads. Editorial callers run this before hashing."""
from __future__ import annotations

import re
import unicodedata

import regex
from linkify_it import LinkifyIt
from markdown_it import MarkdownIt

LIMITS = {"facebook": 63206, "instagram": 2200, "linkedin": 3000, "threads": 500, "x": 280}
_MARKDOWN = MarkdownIt("commonmark").enable("strikethrough").disable("text_join")
_URL = re.compile(r'https?://[^\s<>\[\]"`]+', re.IGNORECASE)
_BREAK = re.compile(r"</?(?:br|p|div|li|ul|ol|blockquote)\b", re.IGNORECASE)
_EMOJI = regex.compile(r"\p{Emoji_Presentation}|\uFE0F|\u20E3")
_X_SINGLE_WEIGHT = ((0, 0x10FF), (0x2000, 0x200D), (0x2010, 0x201F), (0x2032, 0x2037))


def _url_text(candidate):
    """Keep balanced parentheses inside URLs, excluding sentence punctuation."""
    candidate = candidate.rstrip(".,!?;:")
    while candidate.endswith(")") and candidate.count(")") > candidate.count("("):
        candidate = candidate[:-1]
    return candidate


def _inline(line, environment):
    protected = {}

    def protect_url(match):
        original = match[0]
        url = _url_text(original)
        leading = line[:match.start()]
        for delimiter in ("**", "__", "~~", "*", "_"):
            if leading.endswith(delimiter) and url.endswith(delimiter):
                url = url[:-len(delimiter)]
                break
        # ASCII keeps the placeholder intact in link destinations.
        key = f"social-url-{len(protected)}-end"
        while key in line:
            key += "-"
        protected[key] = url
        return key + original[len(url):]

    line = re.sub(r"<(https?://[^\s<>]+)>", r"\1", line, flags=re.IGNORECASE)
    tokens = _MARKDOWN.parseInline(_URL.sub(protect_url, line), environment)[0].children
    result = []
    link = None
    for token in tokens:
        kind = token.type
        if kind == "link_open":
            link = len(result), token.attrGet("href")
        elif kind == "link_close":
            start, target = link
            if target == "%5BWORDPRESS_URL%5D":
                target = "[WORDPRESS_URL]"
            label = "".join(result[start:])
            if target and target not in (label, f"mailto:{label}"):
                # Plain text still needs the actual destination of a Markdown link.
                result.append(f" ({target})" if label else target)
            link = None
        elif kind == "image":
            result.append(token.content)
        elif kind == "html_inline":
            if _BREAK.match(token.content):
                result.append("\n")
        elif kind in ("softbreak", "hardbreak"):
            result.append("\n")
        elif kind == "text":
            result.append(token.content)
        elif kind == "text_special":
            # Keep explicit escapes when their bare punctuation could become markup.
            result.append(token.markup if token.content and token.content in "*_`~#-[]<>" else token.content)
        elif kind == "code_inline":
            literal = token.content
            # A matching pair of literal asterisks must survive repeated normalization.
            result.append(literal if _is_literal(literal) else token.markup + literal + token.markup)
    output = "".join(result)
    for key, url in reversed(list(protected.items())):
        output = output.replace(key, url)
    return output


def _is_literal(text):
    return all(token.type in ("text", "text_special", "softbreak")
               for token in _MARKDOWN.parseInline(text)[0].children) and not any(
        t.type in ("heading_open", "hr", "fence") for t in _MARKDOWN.parse(text)
    )


def normalize_social_text(text):
    """Remove recognized formatting while retaining line breaks and list markers."""
    first = _normalize_once(text)
    # Unwrapping markup can expose additional structure (e.g. a heading inside HTML).
    # Stop at the fixed point. A changing pass must remove syntax or replace a tag.
    while True:
        following = _normalize_once(first)
        if following == first:
            return first
        first = following


def _normalize_once(text):
    lines = text.split("\n")
    environment = {}
    tokens = _MARKDOWN.parse(text, environment)
    for reference in environment.get("references", {}).values():
        start, end = reference["map"]
        lines[start:end] = [""] * (end - start)
    protected = {}
    for token in reversed(tokens):
        if not token.map:
            continue
        start, end = token.map
        if token.type == "hr":
            lines[start:end] = [""]
        elif token.type == "heading_open":
            if token.markup.startswith("#"):
                lines[start] = re.sub(r"[ \t]+#+[ \t]*$", "",
                                      re.sub(r"^ {0,3}#{1,6}(?:[ \t]+|$)", "", lines[start]))
            else:
                lines[end - 1] = ""
        elif token.type in ("fence", "code_block"):
            content = token.content.removesuffix("\n")
            literal = content if _is_literal(content) else "\n".join(lines[start:end])
            marker = f"protected-code-{start}-end"
            while marker in text:
                marker += "-"
            protected[marker] = literal
            lines[start:end] = [marker]
    output = _inline("\n".join(lines), environment)
    for marker, literal in protected.items():
        output = output.replace(marker, literal)
    return output


def text_length(channel, text):
    if channel != "x":
        return len(text)
    text = unicodedata.normalize("NFC", text.replace("[WORDPRESS_URL]", "https://example.com"))

    def weight(segment):
        size = 0
        for glyph in regex.findall(r"\X", segment):
            if _EMOJI.search(glyph):
                size += 2
            else:
                size += sum(1 if any(start <= ord(c) <= stop for start, stop in _X_SINGLE_WEIGHT)
                            else 2 for c in glyph)
        return size

    end = count = 0
    for match in LinkifyIt().match(text) or ():
        if match.schema not in ("", "http:", "https:"):
            continue
        count += weight(text[end:match.index]) + 23
        end = match.last_index
    return count + weight(text[end:])
