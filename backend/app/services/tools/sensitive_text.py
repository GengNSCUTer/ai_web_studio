"""外发拦截和可见正文脱敏共用同一组原文区间。"""

from string import ascii_letters, digits

_TOKEN = frozenset(ascii_letters + digits + "_-")
_FIELDS = {"apikey", "accesstoken", "refreshtoken", "password", "passwd", "secret", "credential",
           "authorization", "token", "cookie", "密码", "密钥"}
_PREFIXES = {"sk-": 16, "tvly-": 16, "akia": 16, **{"gh" + c + "_": 20 for c in "pousr"}}


def secret_field(key):
    return key.lower().replace("_", "").replace("-", "").replace(" ", "") in _FIELDS


def _assignments(text, include_key):
    for pos, ch in enumerate(text):
        if ch not in ":=：":
            continue
        end = pos
        while end and text[end-1].isspace():
            end -= 1
        if end and text[end-1] in ('"', "'"):
            end -= 1
        base = end
        while base and text[base-1] in _TOKEN:
            base -= 1
        key = text[base:end].lower()
        if not key:
            key = text[max(0, end-2):end]
        if key in ("key", "token"):
            prefix = text[max(0, base-16):base].lower().rstrip()
            if prefix.endswith(("api", "access", "refresh")):
                key = next(s for s in ("api", "access", "refresh") if prefix.endswith(s)) + key
        # 只取末尾两段，兼容代理添加的多段头名前缀，避免逐段重扫长键。
        tail = key.rsplit("-", 2)
        if not (secret_field(key) or (include_key and key == "key") or
                (len(tail) > 1 and (secret_field(tail[-1]) or secret_field(tail[-2] + tail[-1])))):
            continue
        start = pos+1
        while start < len(text) and text[start].isspace():
            start += 1
        quote = text[start:start+1]
        if quote in ('"', "'"):
            start += 1
            end = start
            while end < len(text) and text[end] != quote and text[end] != "\n":
                end += 2 if text[end] == "\\" else 1
        else:
            end = start
            if text[start:start+6].lower() in ("bearer", "basic ") or (key == "authorization" and text.startswith("*** ", start)):
                while end < len(text) and not text[end].isspace():
                    end += 1
                while end < len(text) and text[end].isspace():
                    end += 1
            while end < len(text) and not text[end].isspace() and text[end] not in ",;&\"'":
                end += 1
        if start < end:
            yield start, end


def _tokens(text):
    i = 0
    while i < len(text):
        if text[i] not in _TOKEN:
            i += 1
            continue
        start = i
        while i < len(text) and text[i] in _TOKEN:
            i += 1
        word = text[start:i].lower()
        if any(0 <= word.find(prefix) <= len(word)-len(prefix)-size for prefix, size in _PREFIXES.items()):
            yield start, i
        if word.startswith("eyj") and len(word) >= 15:
            end = i
            for _ in range(2):
                if not text.startswith(".", end):
                    break
                base = end + 1
                end = base
                while end < len(text) and text[end] in _TOKEN:
                    end += 1
                if end-base < 8:
                    break
            else:
                yield start, end
        if word in ("bearer", "basic") and i < len(text) and text[i].isspace():
            j = i
            while j < len(text) and text[j].isspace():
                j += 1
            end = j
            while end < len(text) and not text[end].isspace() and text[end] not in ",;\"'":
                end += 1
            if j < end:
                yield j, end
        if word == "-----begin":
            header = text[start:start+40].upper()
            if any(header.startswith("-----BEGIN " + kind + "PRIVATE KEY-----") for kind in ("", "RSA ", "EC ", "OPENSSH ")):
                marker = "PRIVATE KEY-----"
                end = text.find(marker, start + len(header))
                yield start, len(text) if end < 0 else end + len(marker)
        if word in ("http", "https") and text.startswith("://", i):
            j = i+3
            while j < len(text) and text[j] not in "/@" and not text[j].isspace():
                j += 1
            if text.startswith("@", j) and ":" in text[i+3:j]:
                yield i+3, j


def contains_secret(text):
    return any(_assignments(text, False)) or any(_tokens(text))


def redact_sensitive_text(value):
    text = str(value or "")
    chunks = []
    last = 0
    for start, end in sorted((*_assignments(text, True), *_tokens(text))):
        if start >= last:
            chunks.extend((text[last:start], "***"))
        last = max(last, end)
    return "".join(chunks) + text[last:]


def contains_personal(text):
    start = 0
    for i, ch in enumerate(text + " "):
        if ch.isdecimal():
            continue
        count = i-start
        if (count == 11 and text[start] == "1" and text[start+1] in "3456789") or count == 18 or (
                count == 17 and ch in "xX" and not text[i+1:i+2].isdecimal()):
            return True
        start = i+1
        if ch == "@" and i and (text[i-1] in _TOKEN or text[i-1] in ".%+"):
            end = i+1
            while end < len(text) and text[end].isascii() and (text[end].isalnum() or text[end] in ".-"):
                end += 1
            domain, _, suffix = text[i+1:end].rstrip(".").rpartition(".")
            if domain and len(suffix) >= 2 and suffix.isalpha():
                return True
    return False
