#!/usr/bin/env python3
"""Ask Claude for recommended policy changes, given the sync script's --context JSON.

Prints a Markdown section to stdout, to be appended to the PR body.
Needs ANTHROPIC_API_KEY (or another credential the Anthropic SDK can find).
"""
from __future__ import annotations

import json
import sys

import anthropic

SYSTEM = """You review a Microsoft Edge managed-policy file for a personal Linux desktop image \
(Fedora Atomic, built with BlueBuild). The file is JSON with // comments; the owner's comments \
show their intent (privacy, removing Microsoft upsell/bloat, sane defaults).

An automated sync just ran against Microsoft's latest policy templates. You get:
- the policy file after the sync (deprecated/obsolete policies already removed; a generated block \
at the end lists every unset Linux policy, commented out, with Microsoft's *example* values);
- the policies that were removed as deprecated/obsolete, with Microsoft's notes;
- the policies that are new since the last sync.

Write a short Markdown review for the pull request, with these sections (omit any that are empty):
### Replacements for removed policies
For each removed policy that was set, say whether anything replaces it and give the exact JSON to add.
### New policies worth setting
Only new policies that fit the owner's evident intent, with the JSON line and one sentence why.
### Other suggestions
At most five high-value changes to policies already set or listed (e.g. a privacy setting the owner \
would clearly want). Skip anything speculative.

Rules: use only policy names that appear in the input; values must match the policy's data type; \
keep each bullet to one or two lines; don't restate the input; no preamble."""


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: recommend.py CONTEXT.json")
    ctx = json.load(open(sys.argv[1], encoding="utf-8"))
    if not ctx["removed_deprecated"] and not ctx["new_policies"] and not ctx["first_run"]:
        return  # nothing changed that needs advice

    client = anthropic.Anthropic()
    try:
        response = client.beta.messages.create(
            model="claude-opus-5-5",
            max_tokens=16000,
            thinking={"type": "adaptive"},
            output_config={"effort": "high"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            system=SYSTEM,
            messages=[{"role": "user", "content": json.dumps(ctx, ensure_ascii=False, indent=1)}],
        )
    except anthropic.APIStatusError as e:
        print(f"Recommendations step failed: HTTP {e.status_code}", file=sys.stderr)
        return
    except anthropic.APIConnectionError as e:
        print(f"Recommendations step failed: {e}", file=sys.stderr)
        return
    if response.stop_reason == "refusal":
        print("Recommendations step: the model declined this request", file=sys.stderr)
        return
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    if text:
        print("## Recommended changes (AI-generated: check before applying)\n")
        print(text)
        print()


if __name__ == "__main__":
    main()
