#!/usr/bin/env python3
"""Maintain Microsoft Edge managed policies as three files.

  policies/managed.jsonc  the policies you set (and comment out) by hand
  policies/stock.jsonc    every policy that applies on Linux, all commented out, grouped by
                          category; regenerated from Microsoft's templates
  policies.json (built)   stock.jsonc with managed.jsonc applied: your set policies are
                          uncommented with your values; this is the file the image ships

Subcommands:
  sync   download Microsoft's latest templates, regenerate stock.jsonc, remove deprecated and
         obsolete policies from managed.jsonc, write a Markdown report (the PR body)
  merge  build policies.json from stock.jsonc + managed.jsonc

Files are edited as text, so comments, ordering and formatting stay put. Edge reads them as
JSON with // comments and trailing commas allowed.

Standard library only. `sync` needs `7z` (or `cabextract`) to unpack Microsoft's .cab.
"""
from __future__ import annotations

import argparse
import glob
import html
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass, field

PRODUCTS_API = "https://edgeupdates.microsoft.com/api/products?view=enterprise"
DOCS_URL = "https://learn.microsoft.com/en-us/deployedge/microsoft-edge-browser-policies/{}"
REPO = "github.com/perchnet/edge-policies"
PR_BODY_LIMIT = 60000  # GitHub caps PR bodies at 65536 characters


# --------------------------------------------------------------------------- templates


@dataclass
class Policy:
    name: str
    category: str
    title: str
    status: str  # "active" | "deprecated" | "obsolete"
    platforms: str
    data_type: str
    summary: str  # first paragraph of the description, plain text
    description: str  # full description, plain text
    example: object = None
    has_example: bool = False

    @property
    def on_linux(self) -> bool:
        # Microsoft documents Windows and macOS; the Linux build reads the same policies
        # as macOS. A policy with no macOS support doesn't apply on Linux.
        return "macOS" in self.platforms

    @property
    def url(self) -> str:
        return DOCS_URL.format(self.name.lower())


def fetch_templates(dest: str) -> str:
    """Download and unpack the newest policy-template bundle; return the unpacked directory."""
    with urllib.request.urlopen(PRODUCTS_API, timeout=60) as r:
        products = json.load(r)
    policy = next(p for p in products if p.get("Product") == "Policy")

    def version_key(rel):
        return tuple(int(x) for x in re.findall(r"\d+", rel.get("ProductVersion", "0")))

    release = max(policy["Releases"], key=version_key)
    cab_url = next(a["Location"] for a in release["Artifacts"] if a["Location"].lower().endswith(".cab"))
    print(f"Templates {release['ProductVersion']}: {cab_url}", file=sys.stderr)

    cab = os.path.join(dest, "templates.cab")
    with urllib.request.urlopen(cab_url, timeout=300) as r, open(cab, "wb") as f:
        shutil.copyfileobj(r, f)
    cab_dir = os.path.join(dest, "cab")
    os.makedirs(cab_dir)
    if shutil.which("7z"):
        subprocess.run(["7z", "x", "-y", f"-o{cab_dir}", cab], check=True, stdout=subprocess.DEVNULL)
    elif shutil.which("cabextract"):
        subprocess.run(["cabextract", "-q", "-d", cab_dir, cab], check=True)
    else:
        sys.exit("Need 7z or cabextract to unpack the policy templates")
    zips = glob.glob(os.path.join(cab_dir, "*.zip"))
    if len(zips) != 1:
        sys.exit(f"Expected one .zip inside the .cab, found {zips}")
    out = os.path.join(dest, "templates")
    with zipfile.ZipFile(zips[0]) as z:
        for member in ("VERSION", "html/en-US/msedgepolicylist.html"):
            z.extract(member, out)
    return out


def html_to_text(fragment: str) -> str:
    fragment = re.sub(r"<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return html.unescape(fragment).strip()


def parse_example(raw: str):
    """Turn the macOS plist example value into a JSON-compatible value."""
    body = html.unescape(raw).strip()
    keyed = body.startswith("<key>")  # dict examples come as "<key>PolicyName</key><dict>...</dict>"
    if keyed:
        body = f"<dict>{body}</dict>"
    doc = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
        f'<plist version="1.0">{body}</plist>'
    )
    value = plistlib.loads(doc.encode())
    if keyed:
        (value,) = value.values()
    return value


def parse_templates(tpl_dir: str) -> tuple[str, dict[str, Policy]]:
    version = "unknown"
    vpath = os.path.join(tpl_dir, "VERSION")
    if os.path.exists(vpath):
        parts = dict(line.split("=", 1) for line in open(vpath).read().split() if "=" in line)
        version = ".".join(parts.get(k, "0") for k in ("MAJOR", "MINOR", "BUILD", "PATCH"))

    text = open(os.path.join(tpl_dir, "html/en-US/msedgepolicylist.html"), encoding="utf-8").read()
    policies: dict[str, Policy] = {}
    category = "Uncategorized"
    # Walk category headers (h2) and policy sections (h3) in document order.
    marker = re.compile(r'<h2><a name="[^"]*-policies"></a>(.*?)</h2>|<h3><a name="([A-Za-z0-9_]+)"></a>')
    matches = list(marker.finditer(text))
    for i, m in enumerate(matches):
        if m.group(1) is not None:
            category = re.sub(r"\s+policies$", "", html_to_text(m.group(1)))
            continue
        name = m.group(2)
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        sec = text[m.end():end]

        def grab(pattern, default=""):
            mm = re.search(pattern, sec, re.S)
            return mm.group(1) if mm else default

        status = "active"
        if "OBSOLETE: This policy" in sec:
            status = "obsolete"
        elif "DEPRECATED: This policy" in sec:
            status = "deprecated"
        description = html_to_text(grab(r"<h5>Description</h5>(.*?)<h5>", ""))
        p = Policy(
            name=name,
            category=category,
            title=html_to_text(grab(r"<h4>(.*?)</h4>")),
            status=status,
            platforms=html_to_text(grab(r"<h5>Supported versions:</h5>\s*<ul>(.*?)</ul>")),
            data_type=html_to_text(grab(r"<h5>Data Type:</h5>\s*<ul>(.*?)</ul>")),
            summary=description.split("\n\n")[0].strip(),
            description=description,
        )
        raw = grab(r"<h5>Mac information and settings</h5>.*?Example value:</li>\s*<pre>(.*?)</pre>", None)
        if raw is not None:
            try:
                p.example, p.has_example = parse_example(raw), True
            except Exception as e:  # malformed example: fall back to a type placeholder
                print(f"warning: can't parse example for {name}: {e}", file=sys.stderr)
        policies[name] = p
    if len(policies) < 100:
        sys.exit(f"Only parsed {len(policies)} policies; the template format probably changed")
    return version, policies


# --------------------------------------------------------------------------- JSONC scanning


@dataclass
class Tok:
    kind: str  # "str" | "punct" | "lit" | "lcomment" | "bcomment"
    text: str
    start: int
    end: int
    depth: int = 0  # nesting depth *before* this token


LITERAL = re.compile(r"[^\s,:{}\[\]/\"]+")


def tokenize(src: str) -> list[Tok]:
    toks: list[Tok] = []
    i, n, depth = 0, len(src), 0
    while i < n:
        c = src[i]
        if c in " \t\r\n":
            i += 1
        elif src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j == -1 else j
            toks.append(Tok("lcomment", src[i:j], i, j, depth))
            i = j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            if j == -1:
                raise ValueError("unterminated /* comment")
            toks.append(Tok("bcomment", src[i:j + 2], i, j + 2, depth))
            i = j + 2
        elif c == '"':
            j = i + 1
            while j < n and src[j] != '"':
                j += 2 if src[j] == "\\" else 1
            if j >= n:
                raise ValueError(f"unterminated string at offset {i}")
            toks.append(Tok("str", src[i:j + 1], i, j + 1, depth))
            i = j + 1
        elif c in "{[":
            toks.append(Tok("punct", c, i, i + 1, depth))
            depth += 1
            i += 1
        elif c in "}]":
            depth -= 1
            toks.append(Tok("punct", c, i, i + 1, depth))
            i += 1
        elif c in ":,":
            toks.append(Tok("punct", c, i, i + 1, depth))
            i += 1
        else:
            m = LITERAL.match(src, i)
            if not m:
                raise ValueError(f"unexpected character {c!r} at offset {i}")
            toks.append(Tok("lit", m.group(), i, m.end(), depth))
            i = m.end()
    if depth != 0:
        raise ValueError("unbalanced brackets")
    return toks


def lenient_load(src: str):
    """Parse JSON-with-comments-and-trailing-commas (how Edge reads it). Used for checks only."""
    out, prev = [], None
    for t in tokenize(src):
        if t.kind in ("lcomment", "bcomment"):
            continue
        if t.kind == "punct" and t.text in "}]" and prev is not None and prev.text == ",":
            out.pop()
        out.append(t)
        prev = t
    return json.loads(" ".join(t.text for t in out))


@dataclass
class Entry:
    key: str
    start: int  # offset of the key (or of the comment, for commented entries)
    end: int  # offset just past the entry (comma included)
    commented: bool
    value_text: str = ""
    value_end: int = 0


@dataclass
class Scan:
    src: str
    active: list[Entry] = field(default_factory=list)
    commented: list[Entry] = field(default_factory=list)
    root_close: int = -1


COMMENTED_KEY = re.compile(r'^//\s*"([A-Za-z0-9_]+)"\s*:(.*)$')


def bracket_balance(text: str) -> int:
    """Net [ and { count, ignoring strings and anything after a // comment."""
    bal, in_str, esc, i = 0, False, False, 0
    while i < len(text):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif text.startswith("//", i):
            break
        elif ch in "[{":
            bal += 1
        elif ch in "]}":
            bal -= 1
        i += 1
    return bal


def scan(src: str) -> Scan:
    toks = tokenize(src)
    s = Scan(src)
    sig = [t for t in toks if t.kind not in ("lcomment", "bcomment")]
    if not sig or sig[0].text != "{" or sig[-1].text != "}":
        raise ValueError("policy file must be a single JSON object")
    s.root_close = sig[-1].start

    # Set (uncommented) top-level entries.
    i = 1
    while i < len(sig) - 1:
        t = sig[i]
        if t.depth == 1 and t.kind == "str" and i + 1 < len(sig) and sig[i + 1].text == ":":
            j = i + 2
            while j < len(sig) - 1 and not (sig[j].depth == 1 and sig[j].text == ","):
                j += 1
            value_end = sig[j - 1].end
            end = sig[j].end if sig[j].text == "," else value_end
            s.active.append(Entry(json.loads(t.text), t.start, end, False, src[sig[i + 2].start:value_end], value_end))
            i = j + 1
        else:
            i += 1

    # Commented-out entries (top-level line comments only, so array items don't count).
    lcomments = [t for t in toks if t.kind == "lcomment" and t.depth == 1]
    k = 0
    while k < len(lcomments):
        t = lcomments[k]
        m = COMMENTED_KEY.match(t.text.strip())
        if m:
            last = t
            bal = bracket_balance(m.group(2))
            # A commented-out list/dict continues over the following comment lines.
            while bal > 0 and k + 1 < len(lcomments):
                nxt = lcomments[k + 1]
                if src[last.end:nxt.start].count("\n") != 1:
                    break
                k += 1
                last = nxt
                bal += bracket_balance(nxt.text[2:])
            s.commented.append(Entry(m.group(1), t.start, last.end, True))
        k += 1
    return s


def line_start(src: str, pos: int) -> int:
    return src.rfind("\n", 0, pos) + 1


def line_end(src: str, pos: int) -> int:
    """Offset just past the newline ending the line that contains pos."""
    j = src.find("\n", pos)
    return len(src) if j == -1 else j + 1


def whole_lines(src: str, e: Entry) -> tuple[int, int] | None:
    """Expand an entry to the full lines it occupies, if nothing else shares those lines."""
    a = line_start(src, e.start)
    if src[a:e.start].strip():
        return None
    b = line_end(src, e.end)
    rest = src[e.end:b].strip()
    if rest and not rest.startswith("//"):
        return None  # another entry shares the line
    return a, b


def entry_lines(src: str, e: Entry) -> str:
    """An entry's full lines (with its trailing comment), guaranteed to end with a comma."""
    span = whole_lines(src, e)
    a, b = span if span else (e.start, e.end)
    text = src[a:b]
    if not e.commented and src[e.value_end:e.end].strip() != ",":  # last entry: no comma
        cut = e.value_end - a
        text = text[:cut] + "," + text[cut:]
    return text if text.endswith("\n") else text + "\n"


def detect_indent(s: Scan) -> str:
    for e in s.active + s.commented:
        ws = s.src[line_start(s.src, e.start):e.start]
        if ws and not ws.strip():
            return ws
    return "  "


# --------------------------------------------------------------------------- stock file


def placeholder(p: Policy):
    t = p.data_type.lower()
    if "boolean" in t:
        return False
    if "integer" in t:
        return 0
    if "list" in t:
        return []
    if "dictionary" in t:
        return {}
    return ""


def render_stock(policies: dict[str, Policy], version: str, indent: str = "  ") -> str:
    stock = sorted(
        (p for p in policies.values() if p.status == "active" and p.on_linux),
        key=lambda p: (p.category.lower(), p.name.lower()),
    )
    lines = [
        "{",
        f"{indent}// Microsoft Edge {version}: every policy that applies on Linux, all commented out.",
        f"{indent}// GENERATED by {REPO} (sync workflow): don't edit; set policies in managed.jsonc.",
        f"{indent}// Values are Microsoft's *examples*, not the defaults. Docs for each policy:",
        f"{indent}// {DOCS_URL.format('<policyname in lowercase>')}",
    ]
    category = None
    for p in stock:
        if p.category != category:
            category = p.category
            lines += ["", f"{indent}// ---- {category} ----"]
        value = p.example if p.has_example else placeholder(p)
        compact = json.dumps(value, ensure_ascii=False)
        title = p.title.replace("\n", " ")
        if len(compact) <= 80:
            lines.append(f'{indent}// "{p.name}": {compact}, // {title}')
        else:
            lines.append(f"{indent}// {title}")
            pretty = json.dumps(value, ensure_ascii=False, indent=2).split("\n")
            pretty[0] = f'"{p.name}": {pretty[0]}'
            pretty[-1] += ","
            lines += [f"{indent}// {line}" for line in pretty]
    lines.append("}")
    return "\n".join(lines) + "\n"


def stock_version(src: str) -> str | None:
    m = re.search(r"// Microsoft Edge (\S+): every policy", src)
    return m.group(1) if m else None


# --------------------------------------------------------------------------- merge


def merge(stock_src: str, managed_src: str) -> str:
    """Apply managed.jsonc to stock.jsonc: your entries replace the stock ones, in place."""
    st, mg = scan(stock_src), scan(managed_src)
    ours: dict[str, str] = {}
    for e in mg.commented:  # commented-out entries first, so a set entry for the same key wins
        ours[e.key] = entry_lines(managed_src, e)
    for e in mg.active:
        ours[e.key] = entry_lines(managed_src, e)

    edits, placed = [], set()
    for e in st.commented:
        if e.key in ours and e.key not in placed:
            span = whole_lines(stock_src, e)
            if span is None:
                raise SystemExit(f"stock.jsonc entry for {e.key} shares a line with other text")
            edits.append((span[0], span[1], ours[e.key]))
            placed.add(e.key)

    indent = detect_indent(st)
    extra = [e.key for e in mg.active if e.key not in placed]  # commented extras don't matter here
    if extra:
        block = f"\n{indent}// ---- Set in managed.jsonc but not in Microsoft's Linux list (deprecated, Windows-only or unknown) ----\n"
        block += "".join(ours[k] for k in extra)
        at = line_start(stock_src, st.root_close)
        edits.append((at, at, block))

    # Swap stock.jsonc's header comment (the comment lines right after "{") for our own.
    head_start = line_end(stock_src, stock_src.index("{"))
    head_end = head_start
    while stock_src.startswith(indent + "//", head_end) and not COMMENTED_KEY.match(
            stock_src[head_end:line_end(stock_src, head_end)].strip()):
        head_end = line_end(stock_src, head_end)
    version = stock_version(stock_src) or "unknown"
    header = (f"{indent}// GENERATED by {REPO}: Microsoft Edge {version} policy list (stock.jsonc)\n"
              f"{indent}// with policies/managed.jsonc applied. Don't edit this file; change managed.jsonc.\n")
    edits.append((head_start, head_end, header))

    out = stock_src
    for a, b, text in sorted(edits, key=lambda x: x[0], reverse=True):
        out = out[:a] + text + out[b:]

    if lenient_load(out) != lenient_load(managed_src):
        raise SystemExit("Merge check failed: the built file doesn't set exactly what managed.jsonc sets")
    return out


# --------------------------------------------------------------------------- sync


@dataclass
class SyncResult:
    managed_src: str
    stock_src: str
    version: str
    removed: list[tuple[Entry, Policy]]
    unremovable: list[tuple[Entry, Policy]]
    unknown: list[str]
    windows_only: list[Policy]
    added: list[Policy]
    dropped: list[str]
    stock_count: int
    first_run: bool


def sync(managed_src: str, old_stock_src: str | None, policies: dict[str, Policy], version: str) -> SyncResult:
    s = scan(managed_src)

    removed, unremovable, cuts = [], [], []
    for e in s.active + s.commented:
        p = policies.get(e.key)
        if p and p.status != "active":
            span = whole_lines(managed_src, e)
            if span:
                cuts.append(span)
                removed.append((e, p))
            else:
                unremovable.append((e, p))
    out = managed_src
    for a, b in sorted(set(cuts), reverse=True):
        out = out[:a] + out[b:]

    before, after = lenient_load(managed_src), lenient_load(out)
    removed_keys = {e.key for e, _ in removed}
    if after != {k: v for k, v in before.items() if k not in removed_keys}:
        raise SystemExit("Refusing to write: set policies would change beyond the deprecated removals")

    set_keys = {e.key for e in s.active}
    unknown = sorted(k for k in set_keys if k not in policies)
    windows_only = sorted((policies[k] for k in set_keys if k in policies and not policies[k].on_linux
                           and policies[k].status == "active"), key=lambda p: p.name)

    stock_src = render_stock(policies, version, detect_indent(s))
    new_keys = {e.key for e in scan(stock_src).commented}
    old_keys = {e.key for e in scan(old_stock_src).commented} if old_stock_src else set()
    added = sorted((policies[k] for k in new_keys - old_keys), key=lambda p: (p.category.lower(), p.name.lower())) if old_stock_src else []
    return SyncResult(out, stock_src, version, removed, unremovable, unknown, windows_only, added,
                      sorted(old_keys - new_keys), len(new_keys), old_stock_src is None)


def md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def short(text: str, n: int = 220) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def build_report(r: SyncResult, old_version: str | None) -> str:
    since = f" (was {old_version})" if old_version and old_version != r.version else ""
    out = [f"Syncs the Edge policies with the **Microsoft Edge {r.version}** policy templates{since}.", ""]
    if r.removed or r.unremovable:
        out += ["> [!WARNING]", "> **Deprecated or obsolete policies removed from `policies/managed.jsonc`.**"]
        if any(not e.commented for e, _ in r.removed):
            out.append("> Some were **set**: removing them changes how Edge behaves until you set the "
                       "replacement. Check each one before merging.")
        out += ["", "| Policy | Status | In managed.jsonc | Note from Microsoft |", "|---|---|---|---|"]
        for e, p in r.removed:
            where = "commented out" if e.commented else f"**set** to `{md_escape(short(e.value_text, 60))}`"
            out.append(f"| [`{p.name}`]({p.url}) | {p.status} | {where} — removed | {md_escape(short(p.summary))} |")
        for e, p in r.unremovable:
            out.append(f"| [`{p.name}`]({p.url}) | {p.status} | shares a line with other text — "
                       f"**not removed, fix by hand** | {md_escape(short(p.summary))} |")
        out.append("")
    if r.unknown:
        out += ["> [!CAUTION]", "> These set policies aren't in Microsoft's list (typo, or removed entirely). "
                "They were left alone:", ""] + [f"- `{k}`" for k in r.unknown] + [""]
    if r.windows_only:
        out += ["> [!NOTE]", "> These set policies are documented for Windows only, so they probably do "
                "nothing on Linux:", ""] + [f"- [`{p.name}`]({p.url}): {p.title}" for p in r.windows_only] + [""]

    out.append("### `policies/stock.jsonc`")
    if r.first_run:
        out.append(f"Generated with **{r.stock_count}** Linux policies.")
    else:
        out.append(f"Lists {r.stock_count} Linux policies.")
        if r.added:
            out += ["", f"**New since the last sync ({len(r.added)}):**", ""]
            cat = None
            for p in r.added:
                if p.category != cat:
                    cat = p.category
                    out.append(f"- **{cat}**")
                out.append(f"  - [`{p.name}`]({p.url}): {md_escape(p.title)}")
        if r.dropped:
            out += ["", "No longer listed (deprecated, removed, or no longer on Linux): "
                    + ", ".join(f"`{k}`" for k in r.dropped)]
    out.append("")
    report = "\n".join(out)
    return report if len(report) <= PR_BODY_LIMIT else report[:PR_BODY_LIMIT] + "\n\n…(truncated)\n"


def build_context(r: SyncResult) -> dict:
    def info(p: Policy):
        return {"name": p.name, "category": p.category, "title": p.title, "status": p.status,
                "data_type": p.data_type, "description": short(p.description, 1200),
                "example": p.example if p.has_example else None}

    return {
        "edge_version": r.version,
        "managed_file": r.managed_src,
        "removed_deprecated": [dict(info(p), was_set=not e.commented, old_value=e.value_text or None)
                               for e, p in r.removed],
        "new_policies": [info(p) for p in r.added],
        "first_run": r.first_run,
    }


# --------------------------------------------------------------------------- CLI


def read(path: str) -> str | None:
    return open(path, encoding="utf-8").read() if os.path.exists(path) else None


def write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def cmd_sync(args) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        version, policies = parse_templates(args.templates or fetch_templates(tmp))
    print(f"Parsed {len(policies)} policies from Microsoft Edge {version}", file=sys.stderr)

    managed_src = read(args.managed)
    if managed_src is None:
        sys.exit(f"{args.managed} not found")
    old_stock = read(args.stock)
    r = sync(managed_src, old_stock, policies, version)
    merge(r.stock_src, r.managed_src)  # make sure the result still builds

    changed = r.managed_src != managed_src or r.stock_src != old_stock
    write(args.managed, r.managed_src)
    write(args.stock, r.stock_src)
    if args.report:
        write(args.report, build_report(r, stock_version(old_stock or "")))
    if args.context:
        write(args.context, json.dumps(build_context(r), indent=1, ensure_ascii=False))
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as f:
            f.write(f"edge_version={version}\nchanged={'true' if changed else 'false'}\n"
                    f"removed={len(r.removed)}\nadded={len(r.added)}\n")
    print(f"removed {len(r.removed)}, stock lists {r.stock_count}, new {len(r.added)}", file=sys.stderr)


def cmd_merge(args) -> None:
    stock, managed = read(args.stock), read(args.managed)
    if stock is None or managed is None:
        sys.exit("stock and managed files are both required")
    out = merge(stock, managed)
    write(args.out, out)
    print(f"Wrote {args.out}: {len(lenient_load(out))} policies set", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--managed", default="policies/managed.jsonc", help="your policies (default: %(default)s)")
    ap.add_argument("--stock", default="policies/stock.jsonc", help="generated stock list (default: %(default)s)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="update stock.jsonc and drop deprecated policies from managed.jsonc")
    s.add_argument("--templates", help="unpacked templates directory (default: download the latest)")
    s.add_argument("--report", help="write the Markdown PR body here")
    s.add_argument("--context", help="write JSON context for the recommendations step here")
    s.set_defaults(func=cmd_sync)
    m = sub.add_parser("merge", help="build the shipped policies.json")
    m.add_argument("--out", required=True, help="where to write the merged policies.json")
    m.set_defaults(func=cmd_merge)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
