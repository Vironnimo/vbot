"""Additive native Factory records; Workflow Card tables keep their meaning."""

_BUDGET_TABLES = {
    "task": "native_tasks",
    "topic": "native_topics",
    "execution": "native_executions",
    "card": "cards",
}
BUDGET_SCHEMA_SQL = """
CREATE TABLE factory_budget_changes (
 revision INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, id TEXT NOT NULL,
 UNIQUE(kind, id)
) STRICT;
"""
for _kind, _table in _BUDGET_TABLES.items():
    for _event in ("INSERT", "UPDATE", "DELETE"):
        _alias = "OLD" if _event == "DELETE" else "NEW"
        BUDGET_SCHEMA_SQL += f"""
CREATE TRIGGER factory_budget_{_kind}_{_event.lower()} AFTER {_event} ON {_table} BEGIN
 INSERT OR REPLACE INTO factory_budget_changes (kind, id) VALUES ('{_kind}', {_alias}.id);
END;
"""

SCHEMA_SQL = """
CREATE TABLE native_factories (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL UNIQUE,
 state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, body_json TEXT NOT NULL
) STRICT;
CREATE INDEX native_factories_state ON native_factories(state, id);
CREATE TABLE native_members (
 id TEXT PRIMARY KEY, factory_id TEXT NOT NULL REFERENCES native_factories(id),
 agent_id TEXT NOT NULL, state TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, body_json TEXT NOT NULL
) STRICT;
CREATE INDEX native_members_factory ON native_members(factory_id, state, id);
CREATE INDEX native_members_agent ON native_members(agent_id, state, id);
CREATE TABLE native_tasks (
 id TEXT PRIMARY KEY, factory_id TEXT NOT NULL REFERENCES native_factories(id),
 parent_id TEXT NOT NULL DEFAULT '', assignee_id TEXT NOT NULL DEFAULT '',
 state TEXT NOT NULL, priority REAL NOT NULL DEFAULT 0,
 epoch INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, body_json TEXT NOT NULL
) STRICT;
CREATE INDEX native_tasks_factory ON native_tasks(factory_id, state, id);
CREATE INDEX native_tasks_assignee ON native_tasks(factory_id, assignee_id, state, id);
CREATE INDEX native_tasks_parent ON native_tasks(parent_id, id);
CREATE TABLE native_task_dependencies (
 task_id TEXT NOT NULL REFERENCES native_tasks(id),
 dependency_id TEXT NOT NULL REFERENCES native_tasks(id),
 PRIMARY KEY(task_id, dependency_id)
) STRICT;
CREATE INDEX native_dependencies_reverse ON native_task_dependencies(dependency_id, task_id);
CREATE TABLE native_topics (
 id TEXT PRIMARY KEY, factory_id TEXT NOT NULL REFERENCES native_factories(id),
 task_id TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, body_json TEXT NOT NULL
) STRICT;
CREATE INDEX native_topics_factory ON native_topics(factory_id, state, id);
CREATE INDEX native_topics_task ON native_topics(task_id, id);
CREATE INDEX native_direct_topics ON native_topics(
 factory_id, json_extract(body_json, '$.direct_member_id'),
 json_extract(body_json, '$.last_user_message_at') DESC, id
);
CREATE UNIQUE INDEX native_direct_receipt ON native_topics(
 factory_id, json_extract(body_json, '$.start_receipt')
) WHERE json_extract(body_json, '$.start_receipt') IS NOT NULL;
CREATE INDEX native_topic_card ON native_topics(factory_id, json_extract(body_json, '$.card_id'));
CREATE TABLE native_topic_participants (
 topic_id TEXT NOT NULL REFERENCES native_topics(id),
 member_id TEXT NOT NULL REFERENCES native_members(id),
 read_sequence INTEGER NOT NULL DEFAULT 0, joined_at TEXT NOT NULL,
 PRIMARY KEY(topic_id, member_id)
) STRICT;
CREATE TABLE native_posts (
 id TEXT PRIMARY KEY, topic_id TEXT NOT NULL REFERENCES native_topics(id),
 sequence INTEGER NOT NULL, author TEXT NOT NULL, text TEXT NOT NULL,
 recipients_json TEXT NOT NULL, receipt TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL, UNIQUE(topic_id, sequence)
) STRICT;
CREATE UNIQUE INDEX native_posts_receipt ON native_posts(topic_id, receipt) WHERE receipt != '';
CREATE TABLE native_results (
 id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES native_tasks(id),
 actor TEXT NOT NULL, epoch INTEGER NOT NULL, task_revision INTEGER NOT NULL,
 created_at TEXT NOT NULL, body_json TEXT NOT NULL
) STRICT;
CREATE INDEX native_results_task ON native_results(task_id, id);
CREATE TABLE native_events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, factory_id TEXT NOT NULL REFERENCES native_factories(id),
 kind TEXT NOT NULL, scope_id TEXT NOT NULL, actor TEXT NOT NULL,
 event TEXT NOT NULL, created_at TEXT NOT NULL, detail_json TEXT NOT NULL
) STRICT;
CREATE INDEX native_events_scope ON native_events(kind, scope_id, id);
CREATE INDEX native_events_factory ON native_events(factory_id, id);
CREATE TABLE native_executions (
 id TEXT PRIMARY KEY, factory_id TEXT NOT NULL REFERENCES native_factories(id),
 kind TEXT NOT NULL, scope_id TEXT NOT NULL, member_id TEXT NOT NULL REFERENCES native_members(id),
 epoch INTEGER NOT NULL, state TEXT NOT NULL, group_id TEXT NOT NULL,
 participant_id TEXT NOT NULL, input_id TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, body_json TEXT NOT NULL,
 UNIQUE(kind, scope_id, member_id, epoch)
) STRICT;
CREATE INDEX native_executions_active ON native_executions(factory_id, member_id)
 WHERE state IN ('admitting','running','draining');
CREATE INDEX native_executions_factory ON native_executions(factory_id, state, id);
CREATE INDEX native_executions_scope ON native_executions(kind, scope_id, id);
CREATE INDEX native_executions_member ON native_executions(member_id, state, id);
CREATE TABLE native_deliveries (
 id TEXT PRIMARY KEY, factory_id TEXT NOT NULL REFERENCES native_factories(id),
 execution_id TEXT NOT NULL REFERENCES native_executions(id),
 state TEXT NOT NULL, receipt TEXT NOT NULL UNIQUE,
 revision INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, body_json TEXT NOT NULL
) STRICT;
CREATE INDEX native_deliveries_execution ON native_deliveries(execution_id, state, id);
CREATE INDEX native_deliveries_factory ON native_deliveries(factory_id, state, id);
CREATE TABLE native_identity_reservations (
 request_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL UNIQUE,
 state TEXT NOT NULL, payload_json TEXT NOT NULL, detail_json TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
) STRICT;
"""

SCHEMA_SQL += BUDGET_SCHEMA_SQL

# These are additive on pre-Chat Factory databases. The first three keep
# reconciliation, WIP and approval lookups independent of retired groups.
CHAT_INDEXES = """
CREATE INDEX native_due ON native_executions(json_extract(body_json,'$.runtime.next_check'))
 WHERE state IN ('running','admitting','draining','idle');
CREATE INDEX native_open_participants ON native_executions(scope_id, epoch, state)
 WHERE kind='participant' AND state IN ('admitting','running','idle','suspended');
CREATE INDEX native_running ON native_executions(id) WHERE state='running';
CREATE INDEX native_conversation_queue ON native_deliveries(created_at, id)
 WHERE state='conversation';
CREATE INDEX native_legacy_discussions ON native_topics(updated_at, id)
 WHERE state='open' AND NOT COALESCE(json_extract(body_json,'$.native_chat'),0)
 AND COALESCE(json_extract(body_json,'$.direct_member_id'),'')!='';
"""
SCHEMA_SQL += CHAT_INDEXES
