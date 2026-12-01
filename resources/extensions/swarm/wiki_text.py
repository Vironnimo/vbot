"""Agent-facing Wiki capability, shared with management and probes."""

from typing import Any

WIKI_DESCRIPTION = (
    "Create, find, read, and edit your group's shared Markdown Wiki pages. Every participant "
    "can read and change every page. Each change saves a revision; history lists them and "
    "restore brings one back, also for a deleted page. Wiki changes send no Board messages: "
    "post a page's link on the Board when others should notice it."
)

WIKI_ACTIONS = ("list", "read", "create", "update", "delete", "history", "restore")

WIKI_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": list(WIKI_ACTIONS),
            "description": (
                "list finds pages, history lists a page's revisions, and restore brings "
                "back one of them."
            ),
        },
        "page_id": {
            "type": "string",
            "description": 'Page ID, such as "w3". Required except for list and create.',
        },
        "title": {
            "type": "string",
            "description": "Page title. Required for create; with update, renames the page.",
        },
        "content": {
            "type": "string",
            "description": (
                "The page's complete Markdown. Required for create; with update, replaces "
                "the whole page and needs expected_revision."
            ),
        },
        "old_text": {
            "type": "string",
            "description": (
                "With update: the passage to replace, copied from the current page with "
                "enough surrounding text to occur only once."
            ),
        },
        "new_text": {
            "type": "string",
            "description": "With update: the text replacing old_text; an empty string removes it.",
        },
        "expected_revision": {
            "type": "integer",
            "description": (
                "Revision your change is based on; required with content. A passage edit "
                "also applies to a newer revision while old_text still matches."
            ),
        },
        "revision": {
            "type": "integer",
            "description": "Revision to read or to restore. Omit to read the current revision.",
        },
        "since_revision": {
            "type": "integer",
            "description": (
                "With read: show what changed since this revision, and who changed it, "
                "instead of the content."
            ),
        },
        "query": {
            "type": "string",
            "description": (
                "Text to find, ignoring case: list finds the pages that contain it; read shows "
                "the lines that contain it and the text around the first."
            ),
        },
        "include_deleted": {
            "type": "boolean",
            "description": "With list: also show deleted pages.",
        },
        "offset": {
            "type": "integer",
            "description": "With read: character position to start from.",
        },
        "limit": {
            "type": "integer",
            "description": (
                "With read: characters to show (default and maximum 20000). With list or "
                "history: entries (default 20, at most 100)."
            ),
        },
        "cursor": {
            "type": "string",
            "description": "Continuation from a previous list or history result.",
        },
    },
    "required": ["action"],
}

# Management operation failures, shown by the Swarm page.
WIKI_ERRORS = {
    "wiki_page_not_found": "This page is not in the Swarm's Wiki.",
    "wiki_revision_not_found": "That revision does not exist for this page.",
    "wiki_deleted": "This page is deleted. Restore a saved revision to recover it.",
    "wiki_revision_conflict": (
        "The page changed since the revision you edited, and your change could not be "
        "applied to the current revision. Nothing changed. Reload the page and retry."
    ),
    "wiki_edit_conflict": (
        "The passage to replace was not found exactly once in the page. Nothing changed."
    ),
}

# Results.
WIKI_EMPHASIS_COPY = (
    "Line {line} differed only in Markdown emphasis markers; existing emphasis was preserved "
    "in unchanged text. Earlier content{clipped}: {content}"
)
WIKI_EMPHASIS_CLIPPED = " (excerpt)"
WIKI_STATUS = {
    "created": "Created.",
    # Receipts saved before passage edits named their lines.
    "passage": "Replaced the passage at line {line}.",
    "replaced": "Replaced {old} with {new}.",
    "replaced_same": "Replaced {old}.",
    "removed": "Removed {old}.",
    "content": "Replaced the whole content.",
    "title": "Renamed the page.",
    "deleted": "Deleted. Restore it with {call}",
    "restored": "Restored revision {revision}.",
    "unchanged": "Nothing changed: the page already holds this change.",
    "unchanged_passage": "Nothing changed: the page already holds this change, at line {line}.",
    "unchanged_create": "Nothing changed: an identical page already exists.",
    "unchanged_delete": "Nothing changed: the page is already deleted.",
    "unchanged_edits": "Nothing changed: the page already holds these changes.",
    # An update's edits, each named on its own line below the status.
    "edits": "Applied {every} in one revision:",
    "edits_held": "Applied {applied} in one revision; the page already held {held}:",
}
WIKI_EDIT_APPLIED = "edit {number}: replaced the passage at line {line}."
WIKI_EDIT_HELD = "edit {number}: the page already held this change, at line {line}."
WIKI_REVISION_CURRENT = "{revision} (current), saved by {author}"
WIKI_REVISION_OLDER = "{revision} (the current revision is {current}), saved by {author}"
WIKI_READ_DELETED = "This revision deleted the page. Restore it with {call}"
WIKI_READ_SHOWN = "Characters {start} to {end} of {total}."
WIKI_READ_AROUND = "Characters {start} to {end} of {total}, around line {line}."
WIKI_READ_EMPTY = "This revision has no content."
WIKI_READ_PAST_END = "Nothing to show after character {offset}; the page has {total} characters."
WIKI_READ_MORE = "Continue with {call}"
WIKI_SAVED_SHOWN = (
    "Saved page content at revision {revision}, from line {line}: "
    "characters {start} to {end} of {total}."
)
# A create or whole-content update saved the caller's text unchanged.
WIKI_SAVED_SIZE = "Saved as sent: {lines}, {chars}."
WIKI_SAVED_EMPTY = "The page is now empty."
WIKI_COUNT_LINES = {"one": "1 line", "many": "{count} lines"}
WIKI_COUNT_CHARS = {"one": "1 character", "many": "{count} characters"}
# Where a passage edit's text meets the saved page; lines not repeated show as their range.
WIKI_SAVED_SEAM = "The saved page around the change, {lines} of {total}:"
WIKI_LINES = {"one": "line {first}", "many": "lines {first}–{last}"}
WIKI_SEAM_LINES = {
    "sent": "[{lines} as in your new_text]",
    "unchanged": "[{lines} unchanged]",
    "cut": "[{lines} not shown]",
}
WIKI_SEAM_CLIPPED = "[{count} characters not shown]"
WIKI_LIST_PAGES = "Pages, most recently changed first ({count} shown)."
WIKI_LIST_MATCHES = 'Pages containing "{query}", most recently changed first ({count} shown).'
WIKI_LIST_NONE = "The Wiki has no pages yet."
WIKI_LIST_ONLY_DELETED = "The Wiki has only deleted pages. List them with {call}"
WIKI_LIST_NO_MATCH = 'No page contains "{query}".'
# A query no page contains as written lists the pages holding all of its words.
WIKI_LIST_WORD_MATCHES = (
    'No page contains "{query}" as written; pages containing all of its words, most '
    "recently changed first ({count} shown)."
)
WIKI_LIST_NO_WORD_MATCH = 'No page contains "{query}" or all of its words.'
WIKI_LIST_MORE = "More pages exist. Continue with {call}"
WIKI_LIST_ENTRY = '- "{title}" ({page_id}), revision {revision} by {author}{deleted}'
WIKI_ENTRY_DELETED = ", deleted"
WIKI_HISTORY = 'Revisions of "{title}" ({page_id}), newest first ({count} shown).'
WIKI_HISTORY_MORE = "Older revisions exist. Continue with {call}"
WIKI_HISTORY_ENTRY = "- revision {revision}, {time}, by {author}{title}{deleted}"
WIKI_HISTORY_TITLE = ', titled "{title}"'
WIKI_HISTORY_DELETED = ", deleted the page"
WIKI_CHANGES = "Changes since revision {since}, saved by {authors}:"
WIKI_CHANGES_SAME = "Since revision {since}, {authors} changed the page but not its content."
WIKI_CHANGES_NONE = "Nothing changed since revision {since}."

# Notes on calls that ran after a repair.
WIKI_LISTED_INSTEAD = "read needs page_id, so this lists the pages instead."
WIKI_PAGE_CLOSE = 'page_id {value} matched no page; used {page_id} ("{title}").'
WIKI_PAGE_TITLE = "page_id {value} is a page title; used {page_id}."
WIKI_OWN_REVISION = (
    "expected_revision was omitted; your content replaced revision {revision}, which you saved."
)
WIKI_CREATE_IGNORED_ID = "create makes a new page, so page_id {value} was ignored."
WIKI_TITLE_FROM_HEADING = 'create needs a title; used the first heading, "{title}".'
# Links in written text that open no page; only page IDs link pages.
WIKI_LINKS_UNKNOWN = {
    "one": "{links} names no page, so it links nowhere. Link a page by its ID, as this page's "
    "link does: {link}",
    "many": "{links} name no page, so they link nowhere. Link a page by its ID, as this page's "
    "link does: {link}",
}
# An update without title replaced the first heading the page's title matched.
WIKI_TITLE_STALE = (
    'The page is still titled "{title}", like the first heading you replaced. To rename it '
    "after the new heading, use {call}"
)
WIKI_OFFSET_FROM_END = "Read offset {value} as counting back from the end of the page."
WIKI_SINCE_IGNORES = "{field} has no effect with since_revision and was ignored."
WIKI_PAGE_FROM_TEXT = (
    'page_id was omitted; old_text occurs only in {page_id} ("{title}"), so this call used '
    "that page."
)

# Failures.
NOTHING_CHANGED = "Nothing changed."
WIKI_PAGE_NOT_FOUND = "No page {value} exists in your group's Wiki."
WIKI_PAGE_SUGGESTION = 'The closest page is "{title}" ({page_id}).'
WIKI_PAGE_RETRY = 'Repeat the call with page_id "{page_id}" if you meant it.'
WIKI_PAGE_FIND = 'Find pages with swarm_wiki {"action": "list"}.'
WIKI_LOCAL_REFERENCE = (
    "Use a page ID or link from this Swarm, such as w1 or #wiki/w1. "
    'Find pages with swarm_wiki {"action": "list"}.'
)
WIKI_PAGES_HOLD_TEXT = (
    "update needs page_id. old_text occurs in {pages}; repeat the call with the page_id "
    "of the page you mean."
)
WIKI_MORE_PAGES = "{count} more pages"
WIKI_CREATE_EXISTING = (
    'create makes a new page, but page_id names the existing page "{title}" ({page_id}). '
    "To change that page, use update; to add a separate page, omit page_id."
)
WIKI_NEEDS = {
    "page_id": '{action} needs page_id. Find pages with swarm_wiki {{"action": "list"}}.',
    "change": (
        "update needs old_text and new_text to replace one passage, content to replace the "
        "whole page, or title to rename it."
    ),
    "old_text": (
        "new_text replaces old_text, which is missing. Add old_text: the passage of the "
        "current page to replace. To insert, include neighboring text in both old_text and "
        "new_text. To replace the whole page, send content instead."
    ),
    "new_text": "old_text needs new_text: its replacement, or an empty string to remove it.",
    "one_change": (
        "update received content together with {fields}. Send old_text with new_text to "
        "replace one passage, or content without them to replace the whole page."
    ),
    "expected_revision": (
        "Replacing the whole content needs expected_revision: the revision your content is "
        "based on. The current revision is {current}; read it first if you have not, so no "
        "newer change is lost."
    ),
    "content": "create needs content: the page's Markdown.",
    "title": "create needs a title.",
    "revision": "restore needs revision: the saved revision to bring back. See them with {call}.",
    "edit": (
        "Each item of edits needs old_text, the passage to replace, and new_text, its "
        "replacement. Received for edit {number}: {received}."
    ),
    "edits_with": (
        "update received edits together with {fields}. Put every passage to replace in edits "
        "as old_text and new_text, or send content without edits to replace the whole page."
    ),
    "edits_many": "edits holds {count} edits; send at most {maximum} in one call.",
    "text_long": "{field} has {count} characters. Use at most {maximum} characters.",
}
# An action that names a field, as "action": "content" does; the call is not run.
WIKI_ACTION_IS_FIELD = {
    "implied": (
        'Nothing changed. action "{field}" names a field, not an action; the other fields '
        'you sent fit action "{action}". Repeat the call with "action": "{action}" if you '
        "meant it."
    ),
    "unknown": (
        'Nothing changed. action "{field}" names a field, not an action. Send action as one '
        "of {actions}, and {field} as its own field."
    ),
}
WIKI_FIELD_ELSEWHERE = "{field} is used by {users}, not by {action}. Repeat the call without it."
WIKI_FIELD_UNKNOWN = "swarm_wiki has no field {field}. Repeat the call without it."
WIKI_READ_FOUND = 'Lines containing "{query}", ignoring case:'
WIKI_READ_FOUND_LINE = "line {line}, character {offset}: {text}"
WIKI_READ_FOUND_MORE = "{count} more lines contain it."
WIKI_READ_FOUND_NONE = (
    'No line of this revision contains "{query}". To search all pages, use {call}'
)
# A query of several words that no line holds as written matches by its words.
WIKI_READ_FOUND_WORDS = (
    'No line contains "{query}" as written; lines containing all of its words, ignoring case:'
)
WIKI_READ_FOUND_NONE_WORDS = (
    'No line of this revision contains "{query}" or all of its words. To search all pages, '
    "use {call}"
)
WIKI_NOT_FOUND = "old_text does not occur in the current page (revision {current})."
WIKI_NOT_FOUND_STALE = (
    "The page changed since revision {expected} (now {current}), and old_text no longer "
    "occurs in it."
)
WIKI_CLOSEST = "Closest passage, at line {line}:"
WIKI_CLOSEST_SEVERAL = "Closest passages:"
WIKI_PASSAGE_LINE = "line {line}:"
WIKI_DIFFERENCES = "Where old_text differs from the page:"
WIKI_DIFFERENCE = "line {line}: the page has {page} where old_text has {copy}."
WIKI_DIFFERENCE_CUT = (
    "line {line}, in excerpts around the difference: the page has {page} where old_text has {copy}."
)
WIKI_DIFFERENCE_SPACING = (
    "line {line}: the page has {page} where old_text has {copy}; only the whitespace at the "
    "{side} of the line differs."
)
WIKI_DIFFERENCE_PAGE_ONLY = "line {line}: the page has {page}, which old_text lacks."
WIKI_DIFFERENCE_COPY_ONLY = "old_text line {line} has {copy}, which the page lacks."
WIKI_DIFFERENCES_MORE = "{count} more lines differ."
WIKI_COPY_EXACTLY = "Copy old_text exactly from the page, or read it with {call}."
# old_text matched an earlier revision: a later one changed that passage, and copying its
# current text unseen could undo that change.
WIKI_CHANGED_ABOVE = (
    "Revision {revision} by {author} changed the passage old_text names, as the changes show. "
    "Decide from its current text whether your change still applies; if it does, repeat the "
    "call with old_text as the page has it now."
)
WIKI_CHANGED_SINCE = (
    "old_text matches revision {revision}, and revision {changed} by {author} changed it. Read "
    "what changed with {call}, then decide whether your change still applies; if it does, "
    "repeat the call with old_text as the page has it now."
)
# An update's edits are saved together or not at all.
WIKI_EDITS_NONE = (
    "Nothing changed: {every} are saved together or not at all, and {failed} could not be applied."
)
WIKI_EDIT_MISS = "Edit {number}: {explanation}"
WIKI_EDITS_RETRY = "Send {every} again with {failed} corrected or left out."
# All of an update's edits: "both edits", "all 3 edits".
WIKI_EDITS_BOTH = "both edits"
WIKI_EDITS_ALL = "all {total} edits"
WIKI_AMBIGUOUS = (
    "old_text occurs {count} times, {where}. Include neighboring text so it occurs only once."
)
WIKI_AMBIGUOUS_SIMILAR = (
    "old_text does not occur exactly and resembles {count} passages, {where}. Copy the one "
    "to change from the page, with neighboring text so it matches only once."
)
WIKI_AT_LINES = "at lines {lines}"
WIKI_IN_LINE = "all in line {line}"
WIKI_MORE_LINES = "{count} more lines"
WIKI_TRUNCATED = "[passage shortened]"
WIKI_CONFLICT = "The page changed since revision {expected}; the current revision is {current}."
WIKI_CONFLICT_FUTURE = "Revision {expected} does not exist yet; the current revision is {current}."
WIKI_CONFLICT_DIFF_CUT = "[changes shortened; read the page for the rest]"
WIKI_CONFLICT_CONTENT = (
    "Apply your change to the current page: replace one passage with old_text and new_text, "
    "or send the whole content with expected_revision {current}."
)
WIKI_CONFLICT_RETRY = "Repeat the call with expected_revision {current} if it still applies."
WIKI_DELETED = "The page is deleted (revision {current}). Restore it first with {call}."
WIKI_SINCE_AFTER = (
    "since_revision {since} comes after revision {revision}. To see the changes up to the "
    "current revision, omit revision."
)
WIKI_REVISION_MISSING = (
    "Revision {revision} does not exist; the page has revisions 1 to {current}. "
    "See them with {call}."
)
WIKI_CURSOR = (
    "This cursor only continues the call that returned it, with the same other arguments. "
    "Omit cursor to start from the first page."
)
