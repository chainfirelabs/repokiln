"""Conservative log scrubbing at the persistence boundary."""

import re

FIELDS = r"password|access[_-]?token|refresh[_-]?token|client[_-]?secret|token|api[_-]?key|secret|x-repokiln-caller"
FIELD = re.compile(
    r"(?i)((?<![\w-])[\"']?(?:[a-z0-9_-]{1,64}[_-])?(?:"
    + FIELDS
    + r")[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)


def redact(text):
    text = re.sub(r"(?i)(https?://)[^\s/@]+(?::[^\s/@]*)?@", r"\1[REDACTED]@", text)
    text = re.sub(
        r"(?i)((?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?)(?:basic|bearer)\s+[^\s\"']+",
        r"\1[REDACTED]",
        text,
    )

    def hide(match):
        value = match[2]
        quote = value[0] if value[0] in "\"'" else ""
        return match[1] + quote + "[REDACTED]" + quote

    return FIELD.sub(hide, text)
