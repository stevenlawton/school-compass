import re
from email.utils import getaddresses

_LDH = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$")


def sender_domain(from_header: str) -> str:
    if not from_header:
        return ""
    addresses = getaddresses([from_header])
    if not addresses:
        return ""
    address = addresses[0][1].strip()
    if address.count("@") != 1:
        return ""
    domain = address.split("@", 1)[1].strip().lower().rstrip(".")
    return domain if _LDH.match(domain) else ""


def _within(domain: str, parents: tuple[str, ...]) -> bool:
    return any(domain == p or domain.endswith("." + p) for p in parents)


def _split_clauses(text: str) -> list[str]:
    parts = []
    current = []
    in_comment = False
    quoted = False
    escaped = False
    for ch in text:
        if in_comment:
            if ch == ")":
                in_comment = False
            elif ch in '("\\':
                return []
        elif quoted:
            if escaped:
                escaped = False
                current.append("_")
            elif ch == "\\":
                escaped = True
                current.append("_")
            elif ch == '"':
                quoted = False
                current.append(ch)
            else:
                current.append("_" if ch in ";()" or ch.isspace() or not ch.isprintable() else ch)
        elif ch == "\\":
            return []
        elif ch == '"':
            quoted = True
            current.append(ch)
        elif ch == "(":
            in_comment = True
        elif ch == ";":
            parts.append("".join(current))
            current = []
        elif ch != ")":
            current.append(ch)
    if in_comment or quoted:
        return []
    parts.append("".join(current))
    return parts


def _clauses(auth_results: str):
    parts = _split_clauses(auth_results)[1:]
    for part in parts:
        tokens = [t for t in re.split(r"[ \t\r\n]+", part.strip()) if t]
        if not tokens or "=" not in tokens[0]:
            continue
        method, _, result = tokens[0].partition("=")
        props = {}
        for token in tokens[1:]:
            key, eq, value = token.partition("=")
            if eq:
                props.setdefault(key.lower(), value.strip('"').lower())
        yield method.lower(), result.lower(), props


def _aligned(candidate: str, sender: str, parents: tuple[str, ...]) -> bool:
    candidate = candidate.lstrip("@").rstrip(".")
    if not candidate or not _LDH.match(candidate):
        return False
    if not (sender == candidate or sender.endswith("." + candidate)):
        return False
    return _within(candidate, parents)


def _dkim_aligned(props: dict, sender: str, parents: tuple[str, ...]) -> bool:
    d = props.get("header.d")
    i = props.get("header.i")
    if d is None:
        return i is not None and _aligned(i, sender, parents)
    if not _aligned(d, sender, parents):
        return False
    if i is None:
        return True
    i_domain = i.rpartition("@")[2].rstrip(".")
    d_domain = d.lstrip("@").rstrip(".")
    return bool(i_domain) and bool(_LDH.match(i_domain)) and (
        i_domain == d_domain or i_domain.endswith("." + d_domain)
    )


def fact_sender_trusted(
    from_header: str, auth_results: str, fact_domains: tuple[str, ...]
) -> bool:
    if not fact_domains or not auth_results:
        return False
    parents = tuple(d.strip().lower().rstrip(".") for d in fact_domains if d.strip())
    sender = sender_domain(from_header)
    if not sender or not _within(sender, parents):
        return False
    for method, result, props in _clauses(auth_results):
        if result != "pass":
            continue
        if method == "dmarc":
            if _aligned(props.get("header.from", ""), sender, parents):
                return True
        elif method == "dkim":
            if _dkim_aligned(props, sender, parents):
                return True
    return False
