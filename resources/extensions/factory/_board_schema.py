"""One assignment Board. Private entries become visible by assigning a publication position."""

SCHEMA_SQL = """
CREATE TABLE factory_discussions (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
 assignment_id TEXT NOT NULL REFERENCES factory_assignments(id),
 purpose TEXT NOT NULL, state TEXT NOT NULL, cutoff TEXT NOT NULL,
 ready INTEGER NOT NULL DEFAULT 0, brief_revision INTEGER NOT NULL,
 created_at TEXT NOT NULL, revealed_at TEXT NOT NULL DEFAULT '',
 invitations INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX factory_discussions_assignment ON factory_discussions(assignment_id, sequence);
CREATE INDEX factory_discussions_pending ON factory_discussions(cutoff)
 WHERE state='independent' AND ready=0;
CREATE TABLE factory_discussion_briefs (
 discussion_id TEXT PRIMARY KEY REFERENCES factory_discussions(id),
 brief TEXT NOT NULL, original TEXT NOT NULL, source_gap TEXT NOT NULL,
 criteria TEXT NOT NULL, evidence TEXT NOT NULL, gaps TEXT NOT NULL DEFAULT ''
) STRICT;
CREATE TABLE factory_discussion_members (
 discussion_id TEXT NOT NULL REFERENCES factory_discussions(id),
 participant_id TEXT NOT NULL REFERENCES factory_participants(id),
 grant_id INTEGER NOT NULL, history_after INTEGER NOT NULL, active INTEGER NOT NULL,
 status TEXT NOT NULL, notices INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY (discussion_id, participant_id)
) STRICT;
CREATE INDEX factory_discussion_members_by_participant
 ON factory_discussion_members(participant_id, active, discussion_id);
CREATE TABLE factory_contributions (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
 discussion_id TEXT NOT NULL REFERENCES factory_discussions(id),
 author_id TEXT NOT NULL REFERENCES factory_participants(id),
 kind TEXT NOT NULL, reply_to TEXT NOT NULL, created_at TEXT NOT NULL,
 published INTEGER, run_id TEXT NOT NULL, model_request_id TEXT NOT NULL, model TEXT NOT NULL,
 generation_id TEXT NOT NULL, UNIQUE(discussion_id,published)
) STRICT;
CREATE INDEX factory_contributions_author
 ON factory_contributions(discussion_id, author_id, sequence);
CREATE TABLE factory_contribution_text (
 entry_id TEXT PRIMARY KEY REFERENCES factory_contributions(id), text TEXT NOT NULL,
 evidence TEXT NOT NULL
) STRICT;
CREATE TABLE factory_mentions (
 entry_id TEXT NOT NULL REFERENCES factory_contributions(id),
 participant_id TEXT NOT NULL REFERENCES factory_participants(id),
 PRIMARY KEY(entry_id, participant_id)
) STRICT;
"""
