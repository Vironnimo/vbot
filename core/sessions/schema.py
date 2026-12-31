"""Declarative schema and identity of the canonical SQLite Session database.

The shared database kernel (``core.database``) opens, evolves, verifies and
snapshots it; this module only declares what it contains.
"""
# ruff: noqa: E501

from __future__ import annotations

from core.sessions._search_events import SEARCH_EVENTS_SCHEMA
from core.sessions._store_command_status import COMMAND_STATUS_SCHEMA
from core.sessions._store_lineage import own_current, segment_admits
from core.sessions._store_usage_totals import USAGE_TOTALS_SCHEMA
from core.sessions.search_content import SESSION_RECALL_DEFAULT_ROLES

DATABASE_NAME = "sessions"
APPLICATION_ID = 0x56425353  # "VBSS"
# The physical format generation, not a counter for additive changes: those
# reconcile in place. Raise it only for a change a converter must perform.
FORMAT_GENERATION = 1

# Search table names and legacy metadata used by explicit compaction.
FTS_TABLE = "entries_fts"
FTS_VIEW = "entries_fts_source"
FTS_TRIGRAM_TABLE = "entries_fts_trigram"
FTS_TRIGRAM_VIEW = "entries_fts_trigram_source"
FTS_STALE_KEY = "fts_stale"
FTS_GENERATION_KEY = "fts_rebuild_generation"
FTS_TARGET_HIGH_WATER_KEY = "fts_rebuild_target_high_water"
FTS_COMPLETED_HIGH_WATER_KEY = "fts_rebuild_completed_high_water"
FTS_DEGRADED_REASON_KEY = "fts_degraded_reason"
FTS_STORAGE_VERSION_KEY = "fts_storage_version"
# Entry roles whose text the trigram index covers: conversation text only.
FTS_TRIGRAM_ROLES = SESSION_RECALL_DEFAULT_ROLES

# Generation 1 follows the evolution rules of the persistence contract: no enum
# CHECKs on extensible vocabularies (roles, kinds, statuses, causes), narrow hot
# tables with large values in 1:1 side tables, integer surrogate keys for
# internal relations, JSON only for open payloads, canonical UTC timestamps
# (``YYYY-MM-DDTHH:MM:SS.ffffffZ``), AUTOINCREMENT for keys that feed derived
# indexes or paging cursors, and every index named by the query it serves.
SCHEMA_SQL = """
CREATE TABLE store_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;

-- A row exists only while a committed Agent Takeover has unfinished work.
CREATE TABLE session_takeovers (
  operation_id TEXT PRIMARY KEY,
  session_key INTEGER NOT NULL UNIQUE REFERENCES sessions (session_key) ON DELETE CASCADE,
  source_project_id TEXT NOT NULL,
  source_agent_id TEXT NOT NULL,
  source_session_id TEXT NOT NULL,
  target_project_id TEXT NOT NULL,
  target_agent_id TEXT NOT NULL,
  target_session_id TEXT NOT NULL,
  source_incarnation TEXT,
  target_created_at TEXT,
  target_updated_at TEXT,
  target_current_session_id TEXT,
  sealed_task TEXT,
  ssh_authority_json TEXT,
  reply_surface TEXT NOT NULL
) STRICT;

CREATE TABLE session_takeover_attachments (
  session_key INTEGER NOT NULL REFERENCES session_takeovers (session_key) ON DELETE CASCADE,
  attachment_id TEXT NOT NULL,
  PRIMARY KEY (session_key, attachment_id)
) STRICT;

-- The latest completion and its read mark name runs of this Session by run_key.
-- A Run is deleted only with its Session, so these keys never dangle; they
-- carry no foreign key, which would scan sessions for every deleted Run.
-- working_project_id is the Project a Session of an Identity Agent works in,
-- fixed at creation (NULL: the Agent's Workspace). A Project Session works in
-- its address Project and keeps it NULL; it carries no CHECK, since an older
-- vBot that does not know the column moves Sessions between scopes.
CREATE TABLE sessions (
  session_key INTEGER PRIMARY KEY,
  generation_id TEXT NOT NULL UNIQUE,
  full_access_attachment_scope TEXT,
  project_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  state TEXT NOT NULL,
  created_at TEXT NOT NULL,
  archived_at TEXT,
  next_seq INTEGER NOT NULL DEFAULT 0 CHECK (next_seq >= 0),
  history_revision INTEGER NOT NULL DEFAULT 0 CHECK (history_revision >= 0),
  state_revision INTEGER NOT NULL DEFAULT 0 CHECK (state_revision >= 0),
  cursor_floor_seq INTEGER NOT NULL DEFAULT 0 CHECK (cursor_floor_seq >= 0),
  cursor_floor_revision INTEGER NOT NULL DEFAULT 0,
  last_activity_at TEXT NOT NULL,
  last_entry_id TEXT,
  fork_parent_key INTEGER REFERENCES sessions (session_key) ON DELETE SET NULL,
  forked_at TEXT,
  fork_point_seq INTEGER CHECK (fork_point_seq IS NULL OR fork_point_seq >= 0),
  title TEXT,
  auto_title TEXT,
  auto_title_initialized INTEGER NOT NULL DEFAULT 0 CHECK (auto_title_initialized IN (0, 1)),
  source_channel_id TEXT,
  platform TEXT,
  platform_conv_id TEXT,
  is_subagent INTEGER NOT NULL DEFAULT 0 CHECK (is_subagent IN (0, 1)),
  subagent_parent_id TEXT,
  subagent_parent_project_id TEXT,
  subagent_parent_agent_id TEXT,
  subagent_parent_session_id TEXT,
  subagent_parent_run_id TEXT,
  subagent_parent_tool_call_id TEXT,
  subagent_parent_tool_call_index INTEGER CHECK (subagent_parent_tool_call_index IS NULL OR subagent_parent_tool_call_index >= 0),
  subagent_parent_generation_id TEXT,
  list_visibility_mask INTEGER NOT NULL DEFAULT 0 CHECK (list_visibility_mask >= 0),
  latest_completion_run_key INTEGER,
  latest_completion_status TEXT,
  latest_completion_at TEXT,
  read_completion_run_key INTEGER,
  prompt_cache_affinity_id TEXT,
  seen_skills_initialized INTEGER NOT NULL DEFAULT 0 CHECK (seen_skills_initialized IN (0, 1)),
  compaction_policy_json TEXT CHECK (compaction_policy_json IS NULL OR (json_valid(compaction_policy_json) AND json_type(compaction_policy_json) = 'object')),
  metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json) AND json_type(metadata_json) = 'object'),
  agent_overrides_json TEXT CHECK (agent_overrides_json IS NULL OR (json_valid(agent_overrides_json) AND json_type(agent_overrides_json) = 'object')),
  working_project_id TEXT,
  ssh_directory_json TEXT,
  notification_policy TEXT NOT NULL DEFAULT 'all',
  pinned_at TEXT,
  CHECK ((latest_completion_run_key IS NULL) = (latest_completion_status IS NULL)),
  CHECK ((forked_at IS NULL) = (fork_point_seq IS NULL)),
  CHECK ((fork_parent_key IS NULL) OR (forked_at IS NOT NULL))
) STRICT;

-- Address lookups of the live generation (every address-based read and write).
CREATE UNIQUE INDEX sessions_one_live_address
  ON sessions (project_id, agent_id, session_id)
  WHERE state = 'live';

-- Exact cross-Agent Session-id reads.
CREATE INDEX sessions_live_id ON sessions (session_id, project_id, agent_id)
  WHERE state = 'live';

-- Archived generations of one address (id allocation).
CREATE INDEX sessions_archived_address
  ON sessions (project_id, agent_id, session_id)
  WHERE state = 'archived';

-- Session lists of one scope, newest activity first.
CREATE INDEX sessions_live_scope_order
  ON sessions (project_id, agent_id, last_activity_at DESC, session_id)
  WHERE state = 'live';

-- Session list pages across scopes, newest activity first.
CREATE INDEX sessions_live_global_order
  ON sessions (last_activity_at DESC, project_id, agent_id, session_id)
  WHERE state = 'live';

-- The pinned Sessions a split Session list shows, newest pin first.
CREATE INDEX sessions_live_pinned
  ON sessions (pinned_at DESC, project_id, agent_id, session_id)
  WHERE state = 'live' AND pinned_at IS NOT NULL;

-- Visibility-filtered Session list counts of one scope.
CREATE INDEX sessions_live_scope_visibility
  ON sessions (project_id, agent_id, list_visibility_mask)
  WHERE state = 'live';

-- Match the existing text comparison of a Live voice id to a global backend link.
CREATE INDEX sessions_live_backend_voice_order
  ON sessions (CAST(json_extract(metadata_json, '$.live_voice_session_id') AS TEXT),
               last_activity_at DESC, session_id)
  WHERE state = 'live' AND project_id = '' AND agent_id = 'live-backend'
    AND json_extract(metadata_json, '$.live_voice_session_id') IS NOT NULL;

-- Fixed work Session of a Live assistant, newest creation first after a restore.
CREATE INDEX sessions_live_assistant_owner
  ON sessions (agent_id, json_extract(metadata_json, '$.live_assistant_owner'), session_key DESC)
  WHERE state = 'live' AND project_id = ''
    AND json_extract(metadata_json, '$.live_assistant_owner') IS NOT NULL;

-- Forks of one Session (reflection Runs, fork provenance, the SET NULL action).
CREATE INDEX sessions_by_fork_parent
  ON sessions (fork_parent_key)
  WHERE fork_parent_key IS NOT NULL;

-- Sub-Agent Sessions of one Parent Session (Sub-Agent lists, tree control).
CREATE INDEX sessions_by_subagent_parent
  ON sessions (subagent_parent_agent_id, subagent_parent_session_id)
  WHERE state = 'live' AND subagent_parent_session_id IS NOT NULL;

-- Live and archived children of an exact Parent generation (restore).
CREATE INDEX sessions_by_parent_generation
  ON sessions (subagent_parent_generation_id)
  WHERE subagent_parent_generation_id IS NOT NULL;

-- Unproven children of archive members (restore diagnostics).
CREATE INDEX sessions_by_unproven_parent
  ON sessions (subagent_parent_agent_id, subagent_parent_session_id, subagent_parent_project_id)
  WHERE subagent_parent_session_id IS NOT NULL
    AND (subagent_parent_generation_id IS NULL OR subagent_parent_generation_id = '');

-- The live Sub-Agent Session with one public Sub-Agent id.
CREATE INDEX sessions_by_subagent_id
  ON sessions (subagent_parent_id)
  WHERE state = 'live' AND subagent_parent_id IS NOT NULL;

-- Sessions working in one Project (they follow a Project restored under a new id).
CREATE INDEX sessions_by_working_project
  ON sessions (working_project_id)
  WHERE working_project_id IS NOT NULL;

-- Live Ephemeral Sessions by last activity (their expiry). 4096 is
-- ``_store_visibility._LIST_VISIBILITY_EPHEMERAL``.
CREATE INDEX sessions_ephemeral_by_activity
  ON sessions (last_activity_at)
  WHERE state = 'live' AND (list_visibility_mask & 4096) != 0;

-- Working Project associations frozen by archive, independent of inherited
-- history timestamps. Keep the archive id after purge: its former users must
-- not become users of a replacement Project that reused the same public id.
CREATE TABLE session_working_project_archives (
  session_key INTEGER PRIMARY KEY REFERENCES sessions (session_key) ON DELETE CASCADE,
  archive_id TEXT NOT NULL
) STRICT;

CREATE INDEX session_working_project_archives_by_archive
  ON session_working_project_archives (archive_id);

CREATE TABLE session_run_kinds (
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  run_kind TEXT NOT NULL,
  PRIMARY KEY (session_key, run_kind)
) STRICT, WITHOUT ROWID;

-- Review ownership is captured once while source and fork share an Agent scope.
-- It follows their generations even if the source later moves elsewhere.
CREATE TABLE session_review_forks (
  session_key INTEGER PRIMARY KEY REFERENCES sessions (session_key) ON DELETE CASCADE,
  source_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE
) STRICT;

CREATE INDEX session_review_forks_by_source ON session_review_forks (source_key);

-- A fork's inherited history, one row per seq segment: the entries of
-- ancestor_key with from_seq <= seq < upto_seq that were current when the
-- ancestor's history reached as_of_seq. Segments of one Session are disjoint
-- and flattened, so a fork of a fork names every ancestor directly; the
-- Session's own entries fill the seqs no segment covers.
CREATE TABLE session_lineage (
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  from_seq INTEGER NOT NULL CHECK (from_seq >= 0),
  ancestor_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE RESTRICT,
  upto_seq INTEGER NOT NULL,
  as_of_seq INTEGER NOT NULL,
  PRIMARY KEY (session_key, from_seq),
  CHECK (from_seq < upto_seq AND upto_seq <= as_of_seq)
) STRICT, WITHOUT ROWID;

-- Descendants of one ancestor (materialization, search attribution, RESTRICT).
CREATE INDEX session_lineage_by_ancestor
  ON session_lineage (ancestor_key);

CREATE TABLE prompt_blobs (
  blob_key INTEGER PRIMARY KEY,
  sha256 TEXT NOT NULL UNIQUE,
  value_json TEXT NOT NULL CHECK (json_valid(value_json) AND json_type(value_json) = 'object')
) STRICT;

CREATE TABLE session_prompt_pins (
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  slot TEXT NOT NULL,
  blob_key INTEGER NOT NULL REFERENCES prompt_blobs (blob_key),
  PRIMARY KEY (session_key, slot)
) STRICT, WITHOUT ROWID;

-- Whether a prompt blob is still referenced (unreferenced blobs are deleted).
CREATE INDEX session_prompt_pins_by_blob
  ON session_prompt_pins (blob_key);

CREATE TABLE session_seen_skills (
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  skill_name TEXT NOT NULL,
  PRIMARY KEY (session_key, skill_name)
) STRICT, WITHOUT ROWID;

CREATE TABLE runs (
  run_key INTEGER PRIMARY KEY,
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  run_id TEXT NOT NULL,
  work_id TEXT,
  run_kind TEXT NOT NULL,
  contributes_to_activity INTEGER NOT NULL CHECK (contributes_to_activity IN (0, 1)),
  inherited INTEGER NOT NULL DEFAULT 0 CHECK (inherited IN (0, 1)),
  status TEXT NOT NULL,
  started_at TEXT NOT NULL,
  start_seq INTEGER NOT NULL CHECK (start_seq >= 0),
  completed_at TEXT,
  duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
  timing_started_at TEXT,
  end_entry_key INTEGER UNIQUE REFERENCES entries (entry_key),
  completion_reason TEXT,
  iteration_count INTEGER CHECK (iteration_count IS NULL OR iteration_count >= 0),
  changed_files INTEGER CHECK (changed_files IS NULL OR changed_files >= 0),
  lines_added INTEGER CHECK (lines_added IS NULL OR lines_added >= 0),
  lines_removed INTEGER CHECK (lines_removed IS NULL OR lines_removed >= 0),
  timing_extra_json TEXT CHECK (timing_extra_json IS NULL OR (json_valid(timing_extra_json) AND json_type(timing_extra_json) = 'object')),
  change_stats_extra_json TEXT CHECK (change_stats_extra_json IS NULL OR (json_valid(change_stats_extra_json) AND json_type(change_stats_extra_json) = 'object')),
  history_edit INTEGER NOT NULL DEFAULT 0,
  history_schedule_id TEXT,
  history_task_input_id TEXT,
  history_tool_call_count INTEGER,
  -- The approval request a running Run waits for; restart recovery keeps it as
  -- the request nobody answered (``_store_runs.record_approval_wait``).
  approval_wait_json TEXT,
  -- What the Run refused without asking anyone, for its summary
  -- (``_store_runs.record_refused_approval``).
  refused_approvals_json TEXT,
  -- When this Run was started by Auto-Resume, names the interrupted Run it continues.
  auto_resume_of TEXT,
  -- Set once restart recovery has evaluated this Run for Auto-Resume.
  auto_resume_checked INTEGER NOT NULL DEFAULT 0 CHECK (auto_resume_checked IN (0, 1)),
  -- Last activity before restart recovery touched this Session.
  pre_recovery_activity_at TEXT,
  UNIQUE (session_key, run_id),
  CHECK ((status = 'running') = (completed_at IS NULL))
) STRICT;

-- Unacknowledged completed answers, tied to both original Session incarnations.
CREATE TABLE subagent_answer_handoffs (
  run_key INTEGER PRIMARY KEY REFERENCES runs (run_key) ON DELETE CASCADE,
  parent_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  child_run_id TEXT NOT NULL,
  UNIQUE (parent_key, child_run_id)
) STRICT;

-- Run-local Model settings and delegation chain at the last accepted input.
-- A deleted ancestor leaves its generation id as evidence of a broken chain.
CREATE TABLE run_continuation_sources (
  run_key INTEGER NOT NULL REFERENCES runs (run_key) ON DELETE CASCADE,
  depth INTEGER NOT NULL CHECK (depth >= 0),
  generation_id TEXT NOT NULL,
  schedule_id TEXT,
  schedule_scope TEXT,
  model TEXT,
  thinking_effort TEXT,
  PRIMARY KEY (run_key, depth)
) STRICT, WITHOUT ROWID;

-- Runs of one Session in start order (Run boundaries, reflection Runs, recovery).
CREATE INDEX runs_by_session ON runs (session_key, start_seq);

-- Restart recovery visits only unfinished local Runs, in admission order.
CREATE INDEX runs_running ON runs (run_key) WHERE status = 'running' AND inherited = 0;

-- Read state is independent of eligibility for counters and native notifications.
-- A source is bound at admission, so a crash cannot orphan a Scheduled Run.
CREATE TABLE run_notifications (
  run_key INTEGER PRIMARY KEY REFERENCES runs (run_key) ON DELETE CASCADE,
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  schedule_id TEXT,
  policy TEXT NOT NULL DEFAULT 'all',
  eligible INTEGER NOT NULL DEFAULT 0,
  is_read INTEGER NOT NULL DEFAULT 1
) STRICT;
CREATE INDEX run_notifications_by_session ON run_notifications (session_key, is_read, eligible, schedule_id, run_key DESC);
CREATE INDEX run_notifications_unread ON run_notifications (session_key, run_key DESC) WHERE eligible = 1 AND is_read = 0;
CREATE INDEX run_notifications_by_schedule ON run_notifications (schedule_id, run_key DESC) WHERE schedule_id IS NOT NULL;

-- Session-list visibility: scheduled and eligible chat results for each Session.
CREATE INDEX run_notifications_session_schedule ON run_notifications (session_key) WHERE schedule_id IS NOT NULL;
CREATE INDEX run_notifications_session_chat_eligible ON run_notifications (session_key) WHERE schedule_id IS NULL AND eligible = 1;

-- Run lookups by Work id (Run summaries and results of delegated work).
CREATE INDEX runs_by_work ON runs (session_key, work_id) WHERE work_id IS NOT NULL;

-- Bootstrap claims survive deletion and materialization of the Session's history.
CREATE TABLE bootstrap_run_receipts (
  work_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  generation_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  status TEXT NOT NULL,
  completed_at TEXT
) STRICT, WITHOUT ROWID;

-- lines_added/lines_removed are the path's own line counts; NULL for Runs
-- recorded before per-file counts existed.
CREATE TABLE run_change_paths (
  run_key INTEGER NOT NULL REFERENCES runs (run_key) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
  path TEXT NOT NULL,
  lines_added INTEGER CHECK (lines_added IS NULL OR lines_added >= 0),
  lines_removed INTEGER CHECK (lines_removed IS NULL OR lines_removed >= 0),
  PRIMARY KEY (run_key, ordinal)
) STRICT, WITHOUT ROWID;

-- One row per history item of one Session generation, in seq order. An edit
-- supersedes the replaced tail at the edit's seq; a history_edit marker is
-- superseded at its own seq, so no current view contains it.
CREATE TABLE entries (
  entry_key INTEGER PRIMARY KEY AUTOINCREMENT,
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  seq INTEGER NOT NULL CHECK (seq >= 0),
  role TEXT NOT NULL,
  entry_id TEXT NOT NULL,
  subagent_reply_target TEXT,
  cron_approval_scope TEXT,
  skill_package_source TEXT,
  skill_package_name TEXT,
  skill_package_location TEXT,
  programmatic INTEGER NOT NULL DEFAULT 0 CHECK (programmatic IN (0, 1)),
  parent_tool_call_id TEXT,
  created_at TEXT NOT NULL,
  run_key INTEGER REFERENCES runs (run_key),
  model TEXT,
  searchable INTEGER NOT NULL CHECK (searchable IN (0, 1)),
  superseded_at_seq INTEGER CHECK (superseded_at_seq IS NULL OR superseded_at_seq >= seq),
  UNIQUE (session_key, seq)
) STRICT;

-- Entries of one Run (Run messages, results and summaries; the runs FK).
CREATE INDEX entries_by_run ON entries (run_key, seq) WHERE run_key IS NOT NULL;

-- Entry lookups by public Message id (edit targets, anchors, Recall context).
CREATE INDEX entries_by_id ON entries (session_key, entry_id);

-- Newest or counted entries of one role (latest note, User counts, checkpoints).
CREATE INDEX entries_by_role ON entries (session_key, role, seq);

CREATE TABLE entry_text (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  content TEXT,
  blocks_json TEXT CHECK (blocks_json IS NULL OR (json_valid(blocks_json) AND json_type(blocks_json) = 'array')),
  search_text TEXT,
  external_history_json TEXT,
  content_zstd BLOB,
  CHECK (content IS NULL OR blocks_json IS NULL),
  CHECK ((blocks_json IS NULL) = (search_text IS NULL))
) STRICT;

CREATE TABLE assistant_entries (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  thinking_effort TEXT,
  phase TEXT,
  reasoning_scope TEXT,
  has_tool_calls INTEGER NOT NULL DEFAULT 0 CHECK (has_tool_calls IN (0, 1)),
  interrupted INTEGER NOT NULL DEFAULT 0 CHECK (interrupted IN (0, 1)),
  interruption_cause TEXT,
  usage_present INTEGER NOT NULL DEFAULT 0 CHECK (usage_present IN (0, 1)),
  input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
  output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
  cache_read_tokens INTEGER CHECK (cache_read_tokens IS NULL OR cache_read_tokens >= 0),
  cache_write_tokens INTEGER CHECK (cache_write_tokens IS NULL OR cache_write_tokens >= 0),
  reasoning_tokens INTEGER CHECK (reasoning_tokens IS NULL OR reasoning_tokens >= 0),
  input_tokens_estimated INTEGER CHECK (input_tokens_estimated IS NULL OR input_tokens_estimated IN (0, 1)),
  output_tokens_estimated INTEGER CHECK (output_tokens_estimated IS NULL OR output_tokens_estimated IN (0, 1)),
  reasoning_started_at TEXT,
  reasoning_completed_at TEXT,
  reasoning_duration_ms INTEGER CHECK (reasoning_duration_ms IS NULL OR reasoning_duration_ms >= 0),
  usage_extra_json TEXT CHECK (usage_extra_json IS NULL OR (json_valid(usage_extra_json) AND json_type(usage_extra_json) = 'object')),
  reasoning_timing_extra_json TEXT CHECK (reasoning_timing_extra_json IS NULL OR (json_valid(reasoning_timing_extra_json) AND json_type(reasoning_timing_extra_json) = 'object'))
) STRICT;

CREATE TABLE assistant_reasoning (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  reasoning TEXT,
  summary_json TEXT CHECK (summary_json IS NULL OR (json_valid(summary_json) AND json_type(summary_json) = 'array')),
  meta_json TEXT CHECK (meta_json IS NULL OR (json_valid(meta_json) AND json_type(meta_json) = 'object')),
  reasoning_zstd BLOB,
  summary_json_zstd BLOB,
  meta_json_zstd BLOB
) STRICT;

CREATE TABLE assistant_output_files (
  entry_key INTEGER NOT NULL REFERENCES entries (entry_key) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
  path TEXT NOT NULL,
  line_index INTEGER NOT NULL CHECK (line_index >= 0),
  start_index INTEGER NOT NULL CHECK (start_index >= 0),
  end_index INTEGER NOT NULL CHECK (end_index > start_index),
  details_json TEXT,
  PRIMARY KEY (entry_key, ordinal)
) STRICT, WITHOUT ROWID;

-- Dispatch admission is independent of the Assistant entry and Result: eager
-- calls can start before their turn is stored, and a stopped call may have no
-- Result at all. This own-audit ledger is never inherited or materialized.
CREATE TABLE tool_invocations (
  invocation_key INTEGER PRIMARY KEY AUTOINCREMENT,
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  run_key INTEGER REFERENCES runs (run_key) ON DELETE CASCADE,
  call_id TEXT NOT NULL,
  name TEXT NOT NULL,
  started_at TEXT NOT NULL,
  status TEXT NOT NULL,
  result_ok INTEGER,
  error_code TEXT,
  duration_ms INTEGER,
  result_entry_key INTEGER UNIQUE REFERENCES entries (entry_key) ON DELETE SET NULL,
  source_revision INTEGER NOT NULL
) STRICT;

CREATE INDEX tool_invocations_by_session_revision
  ON tool_invocations (session_key, source_revision, invocation_key);
CREATE INDEX tool_invocations_by_run ON tool_invocations (run_key);

CREATE TABLE tool_calls (
  call_key INTEGER PRIMARY KEY,
  entry_key INTEGER NOT NULL REFERENCES entries (entry_key) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
  call_id TEXT NOT NULL,
  name TEXT NOT NULL,
  status TEXT NOT NULL,
  result_entry_key INTEGER UNIQUE REFERENCES entries (entry_key),
  result_ok INTEGER CHECK (result_ok IS NULL OR result_ok IN (0, 1)),
  error_code TEXT,
  error_retryable INTEGER CHECK (error_retryable IS NULL OR error_retryable IN (0, 1)),
  error_attempts INTEGER CHECK (error_attempts IS NULL OR error_attempts >= 0),
  started_at TEXT,
  completed_at TEXT,
  duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
  rejection_code TEXT,
  rejection_fingerprint TEXT,
  argument_sequence_index INTEGER CHECK (argument_sequence_index IS NULL OR argument_sequence_index >= 0),
  argument_sequence_length INTEGER CHECK (argument_sequence_length IS NULL OR argument_sequence_length > 1),
  CHECK ((rejection_code IS NULL) = (rejection_fingerprint IS NULL)),
  CHECK ((argument_sequence_index IS NULL) = (argument_sequence_length IS NULL)),
  UNIQUE (entry_key, ordinal)
) STRICT;

-- Tool calls by public call id (Tool result correlation, persisted-result checks).
CREATE INDEX tool_calls_by_call_id ON tool_calls (call_id);

-- media_json: stored-attachment references of the images a Tool Result carries.
CREATE TABLE tool_call_payloads (
  call_key INTEGER PRIMARY KEY REFERENCES tool_calls (call_key) ON DELETE CASCADE,
  arguments_json TEXT NOT NULL CHECK (json_valid(arguments_json) AND json_type(arguments_json) = 'object'),
  rejection_message TEXT,
  display_json TEXT CHECK (display_json IS NULL OR (json_valid(display_json) AND json_type(display_json) = 'object')),
  timing_extra_json TEXT CHECK (timing_extra_json IS NULL OR (json_valid(timing_extra_json) AND json_type(timing_extra_json) = 'object')),
  media_json TEXT CHECK (media_json IS NULL OR (json_valid(media_json) AND json_type(media_json) = 'array')),
  arguments_json_zstd BLOB,
  rejection_message_zstd BLOB,
  display_json_zstd BLOB,
  timing_extra_json_zstd BLOB,
  media_json_zstd BLOB
) STRICT;

-- Result payloads an Extension attached to one Tool call, loaded by payload id
-- through the calling Session's current view. A materialized copy keeps the
-- payload id, so one id can name payloads in several Sessions.
CREATE TABLE tool_result_payloads (
  payload_key INTEGER PRIMARY KEY,
  payload_id TEXT NOT NULL,
  call_key INTEGER NOT NULL REFERENCES tool_calls (call_key) ON DELETE CASCADE,
  owner_name TEXT NOT NULL,
  created_at TEXT NOT NULL,
  payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
  sealed_payload TEXT,
  UNIQUE (call_key, payload_id)
) STRICT;

-- Payload loads by public payload id.
CREATE INDEX tool_result_payloads_by_id ON tool_result_payloads (payload_id);

CREATE TABLE user_entry_senders (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  sender_id TEXT NOT NULL,
  display_name TEXT NOT NULL,
  sender_role TEXT NOT NULL,
  source_kind TEXT NOT NULL DEFAULT 'user'
) STRICT;

-- Provenance of User entries, including voice and generated Extension inputs.
CREATE TABLE user_entry_origins (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  input_origin TEXT NOT NULL
) STRICT;

CREATE TABLE error_entries (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  error_kind TEXT NOT NULL
) STRICT;

CREATE TABLE history_edit_entries (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  target_entry_id TEXT NOT NULL
) STRICT;

-- The Model switch a fallback note records. The WebUI Chat History shows it as
-- a display notice in place of the hidden note; it never reaches the Model.
-- retry_at is when new Runs try from_model again, NULL when it was not cooling
-- down.
CREATE TABLE note_model_fallbacks (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  from_model TEXT NOT NULL,
  to_model TEXT NOT NULL,
  retry_at TEXT
) STRICT;

-- The Session goal change a note records (set, a pause and its reason, an
-- automatic turn, ...). Chat History shows it in place of the hidden note,
-- whose text, empty when the Model needs none, is all the Model reads.
CREATE TABLE note_goal_events (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  event TEXT NOT NULL,
  reason TEXT,
  objective TEXT,
  turn INTEGER,
  max_turns INTEGER
) STRICT;

-- The message_parent messages a completion note delivers to a Parent Session,
-- in delivery order. Chat History shows them as rows in place of the hidden
-- note, whose text is what the Model reads. project_id is NULL for a Sub-Agent
-- of an Identity Agent.
CREATE TABLE note_subagent_messages (
  entry_key INTEGER NOT NULL REFERENCES entries (entry_key) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
  subagent_id TEXT NOT NULL,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  delivery_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  project_id TEXT,
  PRIMARY KEY (entry_key, ordinal)
) STRICT, WITHOUT ROWID;

-- The show_widget widget states a note delivers with the user's next message,
-- in the order the user sent them. Chat History shows them as a row in place
-- of the hidden note, whose text is what the Model reads. widget_id is the
-- widget's Tool result payload id; state_json the object its frame reported.
CREATE TABLE note_widget_states (
  entry_key INTEGER NOT NULL REFERENCES entries (entry_key) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
  widget_id TEXT NOT NULL,
  title TEXT NOT NULL,
  state_json TEXT NOT NULL CHECK (json_valid(state_json) AND json_type(state_json) = 'object'),
  PRIMARY KEY (entry_key, ordinal)
) STRICT, WITHOUT ROWID;

CREATE TABLE checkpoint_entries (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  policy TEXT NOT NULL,
  strategy TEXT NOT NULL,
  compacted_token_count INTEGER CHECK (compacted_token_count IS NULL OR compacted_token_count >= 0),
  context_tokens_before INTEGER CHECK (context_tokens_before IS NULL OR context_tokens_before >= 0),
  context_tokens_after INTEGER CHECK (context_tokens_after IS NULL OR context_tokens_after >= 0),
  duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
  usage_present INTEGER NOT NULL DEFAULT 0 CHECK (usage_present IN (0, 1)),
  usage_extra_json TEXT CHECK (usage_extra_json IS NULL OR (json_valid(usage_extra_json) AND json_type(usage_extra_json) = 'object')),
  CHECK ((context_tokens_before IS NULL) = (context_tokens_after IS NULL))
) STRICT;

CREATE TABLE checkpoint_projections (
  entry_key INTEGER PRIMARY KEY REFERENCES entries (entry_key) ON DELETE CASCADE,
  projection_json TEXT NOT NULL CHECK (json_valid(projection_json) AND json_type(projection_json) = 'array')
) STRICT;

-- A side question chooses its exact fork before ordinary Accessor admission.
-- Keep the choice with its source if the child is removed between retries.
CREATE TABLE session_side_chat_requests (
  input_id TEXT PRIMARY KEY,
  request_hash TEXT NOT NULL,
  source_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  target_key INTEGER REFERENCES sessions (session_key) ON DELETE SET NULL,
  source_session_id TEXT NOT NULL,
  target_session_id TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE INDEX session_side_chat_requests_source ON session_side_chat_requests (source_key);
CREATE INDEX session_side_chat_requests_target ON session_side_chat_requests (target_key);

-- Ordinary Accessor acceptance receipts and recoverable queued inputs. They
-- belong to this exact Session generation, never a fork or materialized copy.
CREATE TABLE session_accessor_inputs (
  input_key INTEGER PRIMARY KEY,
  input_id TEXT NOT NULL UNIQUE,
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  queue_id TEXT NOT NULL UNIQUE,
  request_hash TEXT NOT NULL,
  state TEXT NOT NULL,
  run_key INTEGER REFERENCES runs (run_key) ON DELETE SET NULL,
  created_at TEXT NOT NULL
) STRICT;

-- Queued-input restoration in acceptance order.
CREATE INDEX session_accessor_inputs_queued ON session_accessor_inputs (input_key) WHERE state = 'queued';
-- Session purge and exact-generation ownership checks.
CREATE INDEX session_accessor_inputs_by_session ON session_accessor_inputs (session_key, input_key);
-- Run foreign-key cleanup.
CREATE INDEX session_accessor_inputs_by_run ON session_accessor_inputs (run_key);

CREATE TABLE session_accessor_input_payloads (
  input_key INTEGER PRIMARY KEY REFERENCES session_accessor_inputs (input_key) ON DELETE CASCADE,
  payload_json TEXT NOT NULL CHECK (json_valid(payload_json) AND json_type(payload_json) = 'object')
) STRICT;

-- The accepted canonical User carrier, independently of Chat's execution format,
-- until History or terminal settlement preserves it.
CREATE TABLE session_accessor_input_carriers (
  input_key INTEGER PRIMARY KEY REFERENCES session_accessor_inputs (input_key) ON DELETE CASCADE,
  message_json TEXT NOT NULL CHECK (json_valid(message_json) AND json_type(message_json) = 'object'),
  notes_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(notes_json) AND json_type(notes_json) = 'array')
) STRICT;

CREATE TABLE session_accessor_input_attachments (
  input_key INTEGER NOT NULL REFERENCES session_accessor_inputs (input_key) ON DELETE CASCADE,
  attachment_id TEXT NOT NULL,
  PRIMARY KEY (input_key, attachment_id)
) STRICT, WITHOUT ROWID;
-- Attachment lifecycle collection and snapshot reachability.
CREATE INDEX session_accessor_input_attachments_by_id ON session_accessor_input_attachments (attachment_id);

-- The streamed output of a running Run's current Model step that no Assistant
-- entry holds yet, in append order. Appending the Run's next Assistant entry
-- and finishing the Run delete it; restart recovery turns what is left into
-- the Run's interrupted Assistant entry. tool_calls_json holds the Tool Calls
-- that started with this chunk, as a JSON array of canonical Tool Call objects.
CREATE TABLE run_stream_drafts (
  chunk_key INTEGER PRIMARY KEY,
  run_key INTEGER NOT NULL REFERENCES runs (run_key) ON DELETE CASCADE,
  model TEXT NOT NULL,
  reasoning_delta TEXT NOT NULL DEFAULT '',
  content_delta TEXT NOT NULL DEFAULT '',
  tool_calls_json TEXT
) STRICT;

-- Draft chunks of one Run in append order (recovery, deletes, the runs FK).
CREATE INDEX run_stream_drafts_by_run ON run_stream_drafts (run_key, chunk_key);

-- Retired: the continuation tables below held an interrupted Run's journal.
-- vBot no longer reads or writes them; the format generation keeps them.
CREATE TABLE continuations (
  session_key INTEGER PRIMARY KEY REFERENCES sessions (session_key) ON DELETE CASCADE,
  checkpoint_id TEXT NOT NULL,
  origin_run_key INTEGER NOT NULL,
  latest_run_key INTEGER NOT NULL,
  cause TEXT,
  active INTEGER NOT NULL CHECK (active IN (0, 1)),
  CHECK ((active = 1) = (cause IS NULL))
) STRICT;

CREATE TABLE continuation_requests (
  session_key INTEGER NOT NULL REFERENCES continuations (session_key) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
  request_json TEXT NOT NULL CHECK (json_valid(request_json)),
  PRIMARY KEY (session_key, ordinal)
) STRICT, WITHOUT ROWID;

CREATE TABLE continuation_steps (
  session_key INTEGER NOT NULL REFERENCES continuations (session_key) ON DELETE CASCADE,
  run_key INTEGER NOT NULL,
  step INTEGER NOT NULL CHECK (step >= 1),
  ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
  assistant_message_id TEXT,
  interrupted INTEGER NOT NULL DEFAULT 0 CHECK (interrupted IN (0, 1)),
  PRIMARY KEY (session_key, run_key, step),
  UNIQUE (session_key, ordinal)
) STRICT, WITHOUT ROWID;

CREATE TABLE continuation_step_chunks (
  chunk_key INTEGER PRIMARY KEY,
  session_key INTEGER NOT NULL,
  run_key INTEGER NOT NULL,
  step INTEGER NOT NULL,
  reasoning_delta TEXT NOT NULL DEFAULT '',
  content_delta TEXT NOT NULL DEFAULT '',
  FOREIGN KEY (session_key, run_key, step)
    REFERENCES continuation_steps (session_key, run_key, step) ON DELETE CASCADE
) STRICT;

-- Chunks of one step in append order (recovery reads, boundary folds, the FK).
CREATE INDEX continuation_step_chunks_by_step
  ON continuation_step_chunks (session_key, run_key, step, chunk_key);

CREATE TABLE continuation_operations (
  session_key INTEGER NOT NULL REFERENCES continuations (session_key) ON DELETE CASCADE,
  tool_call_id TEXT NOT NULL,
  ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
  name TEXT NOT NULL,
  run_key INTEGER NOT NULL,
  status TEXT NOT NULL,
  ok INTEGER CHECK (ok IS NULL OR ok IN (0, 1)),
  PRIMARY KEY (session_key, tool_call_id),
  UNIQUE (session_key, ordinal)
) STRICT, WITHOUT ROWID;

CREATE TABLE temporary_session_bindings (
  session_key INTEGER PRIMARY KEY REFERENCES sessions (session_key) ON DELETE CASCADE,
  owner_name TEXT NOT NULL,
  group_id TEXT NOT NULL,
  participant_id TEXT NOT NULL,
  config_json TEXT NOT NULL CHECK (json_valid(config_json) AND json_type(config_json) = 'object'),
  UNIQUE (owner_name, group_id, participant_id)
) STRICT;

CREATE TABLE temporary_session_origins (
  session_key INTEGER PRIMARY KEY REFERENCES sessions (session_key) ON DELETE CASCADE,
  root_generation_id TEXT NOT NULL,
  project_id TEXT NOT NULL,
  agent_id TEXT NOT NULL
) STRICT;

CREATE TABLE temporary_group_titles (
  owner_name TEXT NOT NULL,
  group_id TEXT NOT NULL,
  title TEXT NOT NULL CHECK (length(title) > 0),
  revision TEXT,
  PRIMARY KEY (owner_name, group_id)
) STRICT, WITHOUT ROWID;

CREATE TABLE session_delivery_receipts (
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  owner_name TEXT NOT NULL,
  receipt_id TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  effect_kind TEXT NOT NULL,
  carrier_kind TEXT NOT NULL,
  carrier_sequence INTEGER NOT NULL CHECK (carrier_sequence >= 0),
  PRIMARY KEY (session_key, owner_name, receipt_id)
) STRICT, WITHOUT ROWID;

CREATE TABLE run_execution_owners (
  record_key INTEGER PRIMARY KEY AUTOINCREMENT,
  run_key INTEGER NOT NULL UNIQUE REFERENCES runs (run_key) ON DELETE CASCADE,
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  run_id TEXT NOT NULL,
  input_id TEXT,
  owner_name TEXT NOT NULL,
  group_id TEXT NOT NULL,
  participant_id TEXT NOT NULL,
  participant_generation_id TEXT NOT NULL,
  epoch TEXT NOT NULL,
  UNIQUE (session_key, input_id)
) STRICT;

-- One owner group's execution records in admission order (owned Run pages).
CREATE INDEX run_execution_owners_group
  ON run_execution_owners (owner_name, group_id, record_key);

-- Exact Run ids of one owner group (one probe per id, independent of history).
CREATE INDEX run_execution_owners_group_run
  ON run_execution_owners (owner_name, group_id, run_id);

-- One archived unit: an Agent, a Project, Sessions, an Extension group or legacy
-- files. subject_id names the archived thing (Agent, Project, Session or group
-- id, or a legacy path); project_id and agent_id are its Session scope ('' when
-- the entry has none); owner_name is set for Extension groups only. A purge is
-- due at retention_start plus the retention period. origin is operation,
-- backfill or recovered.
CREATE TABLE archive_entries (
  entry_key INTEGER PRIMARY KEY,
  entry_id TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL,
  state TEXT NOT NULL,
  subject_id TEXT NOT NULL,
  project_id TEXT NOT NULL DEFAULT '',
  agent_id TEXT NOT NULL DEFAULT '',
  owner_name TEXT,
  archived_at TEXT NOT NULL,
  retention_start TEXT NOT NULL,
  origin TEXT NOT NULL DEFAULT 'operation',
  cleanup_pending INTEGER NOT NULL DEFAULT 0 CHECK (cleanup_pending IN (0, 1)),
  facts_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(facts_json) AND json_type(facts_json) = 'object')
) STRICT;

-- Archive list pages, newest first.
CREATE INDEX archive_entries_by_archived
  ON archive_entries (archived_at DESC, entry_id DESC);

-- Kind-filtered archive pages and bulk purge previews, newest first.
CREATE INDEX archive_entries_by_kind
  ON archive_entries (kind, archived_at DESC, entry_id DESC);

-- Archive list pages of one Agent or Project scope, newest first.
CREATE INDEX archive_entries_by_scope
  ON archive_entries (project_id, agent_id, archived_at DESC, entry_id DESC);

-- Earlier archives of one subject (restore preflight names the newest one).
CREATE INDEX archive_entries_by_subject
  ON archive_entries (kind, subject_id);

-- Entries due for the retention purge, oldest retention start first.
CREATE INDEX archive_entries_due
  ON archive_entries (retention_start, entry_key)
  WHERE state = 'archived';

-- Unsettled entries for startup recovery and purge resumption.
CREATE INDEX archive_entries_unsettled
  ON archive_entries (state, entry_key)
  WHERE state <> 'archived' OR cleanup_pending = 1;

-- Canonical blob reachability, including superseded and archived history.
CREATE TABLE session_attachment_refs (
  entry_key INTEGER NOT NULL REFERENCES entries (entry_key) ON DELETE CASCADE,
  attachment_id TEXT NOT NULL,
  PRIMARY KEY (entry_key, attachment_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX session_attachment_refs_by_id ON session_attachment_refs (attachment_id);
CREATE TABLE session_attachment_ids (
  attachment_id TEXT PRIMARY KEY
) STRICT, WITHOUT ROWID;

CREATE TABLE session_background_commands (
  command_id TEXT PRIMARY KEY,
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  origin_run_id TEXT NOT NULL,
  checkpoint_json TEXT NOT NULL CHECK (json_valid(checkpoint_json)),
  sealed_checkpoint TEXT,
  updated_at TEXT NOT NULL
) STRICT;
-- Session deletion and checkpoint ownership lookup.
CREATE INDEX session_background_commands_by_session
  ON session_background_commands (session_key);

-- Agent-attached interactive Terminals, retained until exit or a restart notice commits.
CREATE TABLE session_open_terminals (
  terminal_id TEXT PRIMARY KEY,
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  call_name TEXT NOT NULL,
  program TEXT NOT NULL,
  computer_id TEXT NOT NULL DEFAULT 'server',
  started_at TEXT NOT NULL
) STRICT;
CREATE INDEX session_open_terminals_by_session
  ON session_open_terminals (session_key);

-- Accepted, non-replayable Provider video jobs. The Run pins the Session generation.
CREATE TABLE session_video_jobs (
  id TEXT PRIMARY KEY,
  run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE,
  invocation_key INTEGER NOT NULL UNIQUE REFERENCES tool_invocations (invocation_key)
    ON DELETE CASCADE,
  job_id TEXT NOT NULL,
  target TEXT NOT NULL,
  origin TEXT NOT NULL,
  directory TEXT NOT NULL,
  original_root TEXT NOT NULL,
  delivered INTEGER NOT NULL DEFAULT 0 CHECK (delivered IN (0,1)),
  media_type TEXT,
  digest TEXT,
  usage_call_id TEXT,
  video_index INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE extension_tool_receipts (
  receipt_id TEXT PRIMARY KEY,
  owner_name TEXT NOT NULL,
  call_key INTEGER NOT NULL REFERENCES tool_calls (call_key) ON DELETE CASCADE,
  execution_owner_json TEXT NOT NULL CHECK (json_valid(execution_owner_json)),
  deferred INTEGER NOT NULL DEFAULT 0,
  outcome_content TEXT,
  outcome_fingerprint TEXT,
  outcome_delivered INTEGER NOT NULL DEFAULT 0,
  UNIQUE (owner_name, call_key)
) STRICT;

-- Idempotency receipts for accessor context batches delivered from durable inboxes.
CREATE TABLE session_external_note_receipts (
  session_key INTEGER NOT NULL REFERENCES sessions (session_key) ON DELETE CASCADE,
  delivery_id TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  PRIMARY KEY (session_key, delivery_id)
) STRICT, WITHOUT ROWID;

-- Which archived Session generation belongs to which entry (exactly one each).
CREATE TABLE archive_entry_sessions (
  session_key INTEGER PRIMARY KEY REFERENCES sessions (session_key) ON DELETE CASCADE,
  entry_key INTEGER NOT NULL REFERENCES archive_entries (entry_key) ON DELETE CASCADE
) STRICT;

-- Members of one entry: counts, restore, and purge in descending key order.
CREATE INDEX archive_entry_sessions_by_entry
  ON archive_entry_sessions (entry_key, session_key);

-- Payload trees of an entry: data-dir relative POSIX paths under archive/.
-- role is agent, private_agent, workspace, project or files; source_path is where the tree
-- came from (absolute or data-dir relative), for restore, recovery and display.
CREATE TABLE archive_entry_trees (
  path TEXT PRIMARY KEY,
  entry_key INTEGER NOT NULL REFERENCES archive_entries (entry_key) ON DELETE CASCADE,
  role TEXT NOT NULL,
  source_path TEXT
) STRICT, WITHOUT ROWID;

-- Trees of one entry (purge, restore, recovery).
CREATE INDEX archive_entry_trees_by_entry
  ON archive_entry_trees (entry_key);
"""

SCHEMA_SQL += SEARCH_EVENTS_SCHEMA
SCHEMA_SQL += USAGE_TOTALS_SCHEMA
SCHEMA_SQL += COMMAND_STATUS_SCHEMA

# An entry belongs to the search indexes while it is searchable and current in
# some Session's view: its owner's, or a fork's that still inherits it after
# the owner superseded it. Both indexes and their coverage checks share it; the
# visibility itself is the lineage predicate.
FTS_MEMBERSHIP_SQL = (
    f"e.searchable = 1 AND ({own_current('e')} OR EXISTS ("
    f"SELECT 1 FROM session_lineage AS l WHERE {segment_admits('e', 'l')}))"
)
FTS_TRIGRAM_CONTENT_SQL = (
    f"e.role IN ({', '.join(repr(role) for role in FTS_TRIGRAM_ROLES)}) "
    "AND EXISTS (SELECT 1 FROM entry_text AS x WHERE x.entry_key = e.entry_key)"
)
