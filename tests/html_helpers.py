"""Strict Telegram HTML validation shared by menu tests."""

from html.parser import HTMLParser
import re


class ValidHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []

    def feed(self, data):
        # HTMLParser tolerates '<70%' as text; Telegram treats it as a tag.
        # Require all literal brackets/entities outside our known tags to be escaped.
        body = re.sub(r"</?(?:b|code)>", "", data)
        assert "<" not in body and ">" not in body
        assert not re.search(r"&(?!amp;|lt;|gt;|quot;|#(?:[0-9]+|x[0-9a-fA-F]+);)", body)
        super().feed(data)

    def handle_starttag(self, tag, attrs):
        assert tag in {"b", "code"}
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack.pop() == tag
