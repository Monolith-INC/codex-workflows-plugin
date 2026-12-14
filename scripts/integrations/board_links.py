"""Plan conservative relative Markdown and Obsidian link rewrites."""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urlsplit

# Protect fenced/inline code, and retain the delimiters, labels, anchors and titles of supported links.
LINK = re.compile(
    r"(?ms)\A---[ \t]*\r?\n.*?^---[ \t]*\r?$"
    r"|^<!-- abt:preserved-source:start -->\r?$.*?^<!-- abt:preserved-source:end -->\r?$"
    r"|^<!-- markdown-board:source-description -->\r?\n.*?^<!-- /markdown-board:source-description -->"
    r"|^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)[ \t]*$|\Z)"
    r"|\x60[^\x60\n]*\x60"
    r"|(?P<wiki>\[\[(?P<wiki_path>[^\]#|\n]+)(?P<wiki_tail>[#|][^\]\n]*)?\]\])"
    r"|\]\((?P<markdown_path><[^>\n]+>|[^\s)]+)"
)


@dataclass(frozen=True)
class LinkRepair:
    contents: str
    issues: tuple[str, ...]


def joined(parent: PurePosixPath, target: str) -> PurePosixPath:
    return PurePosixPath(posixpath.normpath(posixpath.join(str(parent), target)))


def resolve_wiki(
    target: str, note_paths: frozenset[PurePosixPath]
) -> tuple[PurePosixPath, ...]:
    requested = PurePosixPath(target if target.endswith(".md") else f"{target}.md")
    exact = tuple(path for path in note_paths if path == requested)
    return exact or tuple(
        path
        for path in note_paths
        if path.parts[-len(requested.parts) :] == requested.parts
    )


def repair_links(
    contents: str,
    document_before: PurePosixPath,
    document_after: PurePosixPath,
    ticket_before: PurePosixPath,
    ticket_after: PurePosixPath,
    note_paths: frozenset[PurePosixPath],
) -> LinkRepair:
    """Rewrite only resolved paths, using the old document path to resolve relative links."""

    def replacement(match: re.Match[str]) -> tuple[str, str | None]:
        match match["wiki_path"], match["markdown_path"]:
            case str(target), None:
                candidates = resolve_wiki(target, note_paths)
                match candidates:
                    case (only,) if only == ticket_before:
                        path = (
                            ticket_after
                            if target.endswith(".md")
                            else ticket_after.with_suffix("")
                        )
                        return f"[[{path}{match['wiki_tail'] or ''}]]", None
                    case _ if len(candidates) > 1 and ticket_before in candidates:
                        return match[0], target
                    case _:
                        return match[0], None
            case None, str(target):
                wrapped = target.startswith("<")
                try:
                    parsed = urlsplit(target.strip("<>"))
                except ValueError:
                    return match[0], None
                if (
                    parsed.scheme
                    or parsed.netloc
                    or not parsed.path
                    or parsed.path.startswith("/")
                ):
                    return match[0], None
                resolved = joined(document_before.parent, unquote(parsed.path))
                found = ticket_after if resolved == ticket_before else resolved
                if resolved != ticket_before and resolved not in note_paths:
                    return match[0], None
                if (
                    resolved != ticket_before
                    and document_before.parent == document_after.parent
                ):
                    return match[0], None
                relative = quote(
                    posixpath.relpath(found, document_after.parent), safe="/-._~"
                )
                suffix = target.strip("<>")[len(parsed.path) :]
                return (
                    f"](<{relative}{suffix}>" if wrapped else f"]({relative}{suffix}",
                    None,
                )
            case _:
                return match[0], None

    spans = tuple(LINK.finditer(contents))
    outcomes = tuple(map(replacement, spans))
    preceding = tuple(
        zip((0, *(span.end() for span in spans)), spans, outcomes, strict=False)
    )
    result = "".join(
        contents[start : span.start()] + value for start, span, (value, _) in preceding
    )
    return LinkRepair(
        result + contents[spans[-1].end() if spans else 0 :],
        tuple(issue for _, issue in outcomes if issue is not None),
    )
