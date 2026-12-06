#!/usr/bin/env python3
"""Keep the Microsoft Edge managed-policy file in sync with Microsoft's policy templates.

What it does:
  * downloads the latest MicrosoftEdgePolicyTemplates bundle (or reads an unpacked one);
  * parses the policy list: name, category, title, deprecated/obsolete status, macOS example
    value (Linux uses the same JSON policy values as macOS);
  * edits the policy file *as text*, so your comments, ordering and formatting stay put:
      - removes deprecated/obsolete policies, whether set or commented out;
      - rewrites one generated block holding every policy you haven't mentioned anywhere,
        commented out and grouped by category;
  * writes a Markdown report (the PR body) and a JSON context file for the optional
    recommendations step.

Standard library only. Needs `7z` (or `cabextract`) to unpack the .cab download.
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
BEGIN_MARK = "// BEGIN edge-policies-sync"
END_MARK = "// END edge-policies-sync"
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
        desc_html = grab(r"<h5>Description</h5>(.*?)<h5>", "")
        description = html_to_text(desc_html)
        summary = description.split("\n\n")[0].strip()
        p = Policy(
            name=name,
            category=category,
            title=html_to_text(grab(r"<h4>(.*?)</h4>")),
            status=status,
            platforms=html_to_text(grab(r"<h5>Supported versions:</h5>\s*<ul>(.*?)</ul>")),
            data_type=html_to_text(grab(r"<h5>Data Type:</h5>\s*<ul>(.*?)</ul>")),
            summary=summary,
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
            m = re.compile(r"[^\s,:{}\[\]/\"]+").match(src, i)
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


@dataclass
class Scan:
    src: str
    active: list[Entry] = field(default_factory=list)
    commented: list[Entry] = field(default_factory=list)
    block: tuple[int, int] | None = None  # (start, end) offsets of the generated block lines
    root_close: int = -1


COMMENTED_KEY = re.compile(r'^//\s*"([A-Za-z0-9_]+)"\s*:(.*)$')


def bracket_balance(text: str) -> int:
    bal, in_str, esc = 0, False, False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "[{":
            bal += 1
        elif ch in "]}":
            bal -= 1
    return bal


def scan(src: str) -> Scan:
    toks = tokenize(src)
    s = Scan(src)
    sig = [t for t in toks if t.kind not in ("lcomment", "bcomment")]
    if not sig or sig[0].text != "{" or sig[-1].text != "}":
        raise ValueError("policy file must be a single JSON object")
    s.root_close = sig[-1].start

    # Active top-level entries.
    i = 1
    while i < len(sig) - 1:
        t = sig[i]
        if t.depth == 1 and t.kind == "str" and i + 1 < len(sig) and sig[i + 1].text == ":":
            key = json.loads(t.text)
            j = i + 2
            while j < len(sig) - 1 and not (sig[j].depth == 1 and sig[j].text == ","):
                j += 1
            value_end = sig[j - 1].end
            end = sig[j].end if sig[j].text == "," else value_end
            s.active.append(Entry(key, t.start, end, False, src[sig[i + 2].start:value_end]))
            i = j + 1
        else:
            i += 1

    # Commented-out entries and block markers (top-level line comments only).
    lcomments = [t for t in toks if t.kind == "lcomment" and t.depth == 1]
    begin = end = None
    k = 0
    while k < len(lcomments):
        t = lcomments[k]
        text = t.text.strip()
        if text.startswith(BEGIN_MARK):
            begin = t
        elif text.startswith(END_MARK):
            end = t
        m = COMMENTED_KEY.match(text)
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
    if (begin is None) != (end is None) or (begin and end and end.start < begin.start):
        raise ValueError("generated block markers are unbalanced; fix them by hand")
    if begin is not None:
        s.block = (line_start(src, begin.start), line_end(src, end.end))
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


def in_block(s: Scan, e: Entry) -> bool:
    return s.block is not None and s.block[0] <= e.start < s.block[1]


# --------------------------------------------------------------------------- rendering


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


def render_block(policies: list[Policy], indent: str, version: str) -> str:
    lines = [
        f"{indent}{BEGIN_MARK} (Microsoft Edge {version}) -- regenerated by github.com/perchnet/edge-policies",
        f"{indent}// Every policy that applies on Linux and isn't mentioned above, commented out and grouped",
        f"{indent}// by Microsoft's category. Values are Microsoft's *examples*, not the defaults: read the",
        f"{indent}// docs at {DOCS_URL.format('<policyname in lowercase>')} first.",
        f"{indent}// To use one, move it above this block: anything edited inside the block is overwritten.",
    ]
    category = None
    for p in policies:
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
    lines.append(f"{indent}{END_MARK}")
    return "\n".join(lines) + "\n"


def detect_indent(s: Scan) -> str:
    for e in s.active:
        ws = s.src[line_start(s.src, e.start):e.start]
        if ws and not ws.strip():
            return ws
    return "  "


# --------------------------------------------------------------------------- main logic


@dataclass
class Result:
    new_src: str
    removed: list[tuple[Entry, Policy]]
    unremovable: list[tuple[Entry, Policy]]
    unknown: list[str]
    windows_only: list[Policy]
    moved_out_of_block: list[str]
    added: list[Policy]
    dropped_from_block: list[str]
    block_count: int
    first_run: bool


def sync(src: str, policies: dict[str, Policy], version: str) -> Result:
    s = scan(src)
    indent = detect_indent(s)
    old_block_keys = {e.key for e in s.commented if in_block(s, e)}

    user_active = [e for e in s.active if not in_block(s, e)]
    uncommented_in_block = [e for e in s.active if in_block(s, e)]
    user_commented = [e for e in s.commented if not in_block(s, e)]

    # 1. Deprecated/obsolete policies to delete (outside the block; the block is rebuilt anyway).
    removed, unremovable, cuts = [], [], []
    for e in user_active + user_commented + uncommented_in_block:
        p = policies.get(e.key)
        if p and p.status != "active":
            span = whole_lines(src, e)
            if span:
                cuts.append(span)
                removed.append((e, p))
            else:
                unremovable.append((e, p))

    # 2. Entries someone uncommented *inside* the block: keep them by moving them above it.
    keep_in_block = [e for e in uncommented_in_block if not (policies.get(e.key) and policies[e.key].status != "active")]
    moved_text = ""
    for e in keep_in_block:
        tail = src[e.end:line_end(src, e.end)].strip()  # keep a trailing "// title" comment
        moved_text += f"{indent}{src[e.start:e.end].strip()}{' ' + tail if tail.startswith('//') else ''}\n"

    mentioned = {e.key for e in user_active + user_commented + keep_in_block}
    unknown = sorted(k for k in {e.key for e in user_active} if k not in policies)
    windows_only = sorted(
        (policies[k] for k in {e.key for e in user_active} if k in policies and not policies[k].on_linux and policies[k].status == "active"),
        key=lambda p: p.name,
    )

    block_policies = sorted(
        (p for p in policies.values() if p.status == "active" and p.on_linux and p.name not in mentioned),
        key=lambda p: (p.category.lower(), p.name.lower()),
    )
    block = render_block(block_policies, indent, version)

    # 3. Apply edits back to front so offsets stay valid.
    edits = [(a, b, "") for a, b in cuts if not (s.block and s.block[0] <= a < s.block[1])]
    if s.block:
        edits.append((s.block[0], s.block[1], moved_text + block))
    else:
        at = line_start(src, s.root_close)
        if src[at:s.root_close].strip():  # "}" shares a line with content: start a new line
            at = s.root_close
            block = "\n" + block
        elif not src[:at].endswith("\n\n"):
            block = "\n" + block  # blank line between your policies and the block
        edits.append((at, at, block))
    out = src
    for a, b, text in sorted(edits, key=lambda x: x[0], reverse=True):
        out = out[:a] + text + out[b:]

    # 4. Safety net: the set policies must be unchanged apart from the removals.
    before = lenient_load(src)
    after = lenient_load(out)
    removed_keys = {e.key for e, _ in removed}
    expected = {k: v for k, v in before.items() if k not in removed_keys}
    if after != expected:
        diff = sorted(set(after) ^ set(expected) | {k for k in after if k in expected and after[k] != expected[k]})
        raise SystemExit(f"Refusing to write: set policies would change unexpectedly: {diff}")

    added = [p for p in block_policies if p.name not in old_block_keys] if s.block else []
    dropped = sorted(old_block_keys - {p.name for p in block_policies} - mentioned) if s.block else []
    return Result(out, removed, unremovable, unknown, windows_only, [e.key for e in keep_in_block],
                  added, dropped, len(block_policies), s.block is None)


# --------------------------------------------------------------------------- report


def md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def short(text: str, n: int = 220) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def build_report(r: Result, version: str, policy_path: str) -> str:
    out = [f"Syncs `{policy_path}` with the **Microsoft Edge {version}** policy templates.", ""]
    set_removed = [(e, p) for e, p in r.removed if not e.commented]
    if r.removed or r.unremovable:
        out += ["> [!WARNING]", "> **Deprecated or obsolete policies found.**"]
        if set_removed:
            out.append("> Some of these were **set** (not commented out): removing them changes how Edge behaves "
                       "until you set the replacement. Check each one before merging.")
        out.append("")
        out += ["| Policy | Status | In your file | Note from Microsoft |", "|---|---|---|---|"]
        for e, p in r.removed:
            where = "commented out" if e.commented else f"**set** to `{md_escape(short(e.value_text, 60))}`"
            out.append(f"| [`{p.name}`]({p.url}) | {p.status} | {where} — removed | {md_escape(short(p.summary))} |")
        for e, p in r.unremovable:
            out.append(f"| [`{p.name}`]({p.url}) | {p.status} | shares a line with other text — **not removed, fix by hand** | {md_escape(short(p.summary))} |")
        out.append("")
    if r.unknown:
        out += ["> [!CAUTION]", "> These set policies aren't in Microsoft's list (typo, or removed entirely). They were left alone:", ""]
        out += [f"- `{k}`" for k in r.unknown] + [""]
    if r.windows_only:
        out += ["> [!NOTE]", "> These set policies are documented for Windows only, so they probably do nothing on Linux:", ""]
        out += [f"- [`{p.name}`]({p.url}): {p.title}" for p in r.windows_only] + [""]
    if r.moved_out_of_block:
        out += ["These policies were uncommented inside the generated block and have been moved just above it: "
                + ", ".join(f"`{k}`" for k in r.moved_out_of_block), ""]

    out.append("### Commented-out policy list")
    if r.first_run:
        out.append(f"Added a generated block listing **{r.block_count}** unset Linux policies, commented out and grouped by category.")
    else:
        out.append(f"The generated block now lists {r.block_count} unset policies.")
        if r.added:
            out += ["", f"**New since the last sync ({len(r.added)}):**", ""]
            cat = None
            for p in r.added:
                if p.category != cat:
                    cat = p.category
                    out.append(f"- **{cat}**")
                out.append(f"  - [`{p.name}`]({p.url}): {md_escape(p.title)}")
        if r.dropped_from_block:
            out += ["", "No longer listed (deprecated, or no longer on Linux): " + ", ".join(f"`{k}`" for k in r.dropped_from_block)]
    out.append("")
    return "\n".join(out)


def build_context(r: Result, policies: dict[str, Policy], version: str, src_after: str) -> dict:
    def info(p: Policy, desc_len=1200):
        return {"name": p.name, "category": p.category, "title": p.title, "status": p.status,
                "data_type": p.data_type, "description": short(p.description, desc_len),
                "example": p.example if p.has_example else None}

    set_now = lenient_load(src_after)
    return {
        "edge_version": version,
        "policy_file": src_after,
        "set_policies": {k: {"value": v, "title": policies[k].title if k in policies else None} for k, v in set_now.items()},
        "removed_deprecated": [dict(info(p), was_set=not e.commented, old_value=e.value_text or None) for e, p in r.removed],
        "new_policies": [info(p) for p in r.added],
        "first_run": r.first_run,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--policies", required=True, help="path to the managed policies JSON file")
    ap.add_argument("--templates", help="unpacked templates directory (default: download the latest)")
    ap.add_argument("--report", help="write the Markdown PR body here")
    ap.add_argument("--context", help="write JSON context for the recommendations step here")
    ap.add_argument("--dry-run", action="store_true", help="don't modify the policy file")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        tpl = args.templates or fetch_templates(tmp)
        version, policies = parse_templates(tpl)
    print(f"Parsed {len(policies)} policies from Microsoft Edge {version}", file=sys.stderr)

    src = open(args.policies, encoding="utf-8").read()
    r = sync(src, policies, version)
    if not args.dry_run and r.new_src != src:
        with open(args.policies, "w", encoding="utf-8") as f:
            f.write(r.new_src)
    report = build_report(r, version, args.policies)
    if len(report) > PR_BODY_LIMIT:
        report = report[:PR_BODY_LIMIT] + "\n\n…(truncated)\n"
    if args.report:
        open(args.report, "w", encoding="utf-8").write(report)
    if args.context:
        json.dump(build_context(r, policies, version, r.new_src), open(args.context, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as f:
            f.write(f"edge_version={version}\nchanged={'true' if r.new_src != src else 'false'}\n"
                    f"removed={len(r.removed)}\nadded={len(r.added)}\n")
    print(f"removed {len(r.removed)}, block lists {r.block_count}, new {len(r.added)}", file=sys.stderr)


if __name__ == "__main__":
    main()
