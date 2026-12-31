import re

_HANDLE_RE = re.compile(r"@[\w_]{3,}")
_URL_RE = re.compile(r"(?:https?://|t\.me/joinchat/|t\.me/\+|t\.me/)\S+", re.IGNORECASE)
_SPACE_RE = re.compile(r"[ \t]{2,}")
_NESTED_QUANT_RE = re.compile(r"(\+|\*|\{\d+,?\})\s*(\+|\*|\{\d+,?\})")


def compile_safe_regex_rules(raw_rules: list[tuple[str, str]]) -> list[tuple[re.Pattern[str], str]]:
    compiled: list[tuple[re.Pattern[str], str]] = []
    for pattern_str, repl in (raw_rules or [])[:20]:
        if not pattern_str or len(pattern_str) > 120 or _NESTED_QUANT_RE.search(pattern_str):
            continue
        try:
            compiled.append((re.compile(pattern_str, re.IGNORECASE), str(repl)[:120]))
        except re.error:
            continue
    return compiled


def apply_caption_preset(
    caption: str | None,
    *,
    meta: dict[str, str],
    strip_handles: bool = True,
    strip_links: bool = True,
    word_replacements: list[tuple[str, str]] | None = None,
    regex_rules: list[tuple[re.Pattern[str], str]] | None = None,
    template: str | None = None,
) -> str:
    text = (caption or "").strip()
    if strip_links:
        text = _URL_RE.sub("", text)
    if strip_handles:
        text = _HANDLE_RE.sub("", text)
    for src, dst in (word_replacements or ())[:20]:
        if src:
            text = re.sub(re.escape(src), dst, text, flags=re.IGNORECASE)
    for pattern, dst in (regex_rules or ())[:20]:
        text = pattern.sub(dst, text)
    text = _SPACE_RE.sub(" ", text).strip()
    if template:
        safe_meta = {
            "chat_title": meta.get("chat_title", ""),
            "msg_id": meta.get("msg_id", ""),
            "date": meta.get("date", ""),
            "ext": meta.get("ext", ""),
            "caption": text,
        }
        try:
            text = template.format_map(safe_meta).strip()
        except Exception:
            pass
    return text[:1024]
