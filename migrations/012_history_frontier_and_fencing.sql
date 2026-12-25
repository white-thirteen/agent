-- The migration runner owns the transaction; all legacy writers must be stopped.
LOCK TABLE sessions, refund_requests, approvals, context_archive, context_summary, context_revision, context_maintenance, context_maintenance_attempt IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM context_archive a LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_summary a LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_maintenance a LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_revision a LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL)
    OR EXISTS (SELECT 1 FROM refund_requests r LEFT JOIN sessions s USING(user_id,conversation_id) WHERE s.user_id IS NULL OR r.thread_id IS DISTINCT FROM s.thread_id)
    OR EXISTS (SELECT 1 FROM approvals a LEFT JOIN refund_requests r USING(application_id) WHERE r.application_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_maintenance_attempt a LEFT JOIN context_maintenance m USING(maintenance_id) WHERE m.maintenance_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_summary c LEFT JOIN context_summary p ON (p.user_id,p.conversation_id,p.summary_id)=(c.user_id,c.conversation_id,c.parent_summary_id) WHERE c.parent_summary_id IS NOT NULL AND p.summary_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_revision r LEFT JOIN context_summary s USING(user_id,conversation_id,summary_id) WHERE s.summary_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_revision r LEFT JOIN context_revision p ON (p.user_id,p.conversation_id,p.revision)=(r.user_id,r.conversation_id,r.base_revision) WHERE r.base_revision IS NOT NULL AND p.revision IS NULL)
    OR EXISTS (SELECT 1 FROM context_maintenance m LEFT JOIN context_summary s USING(user_id,conversation_id,summary_id) WHERE m.summary_id IS NOT NULL AND s.summary_id IS NULL)
    OR EXISTS (SELECT 1 FROM context_summary x CROSS JOIN LATERAL unnest(x.archive_refs) z(ref) LEFT JOIN context_archive a ON (a.user_id,a.conversation_id,a.archive_ref)=(x.user_id,x.conversation_id,z.ref) WHERE z.ref IS NULL OR a.archive_ref IS NULL)
    OR EXISTS (SELECT 1 FROM context_maintenance x CROSS JOIN LATERAL unnest(x.archive_refs) z(ref) LEFT JOIN context_archive a ON (a.user_id,a.conversation_id,a.archive_ref)=(x.user_id,x.conversation_id,z.ref) WHERE z.ref IS NULL OR a.archive_ref IS NULL)
    OR EXISTS (SELECT 1 FROM context_revision x CROSS JOIN LATERAL unnest(x.archive_refs) z(ref) LEFT JOIN context_archive a ON (a.user_id,a.conversation_id,a.archive_ref)=(x.user_id,x.conversation_id,z.ref) WHERE z.ref IS NULL OR a.archive_ref IS NULL)
  THEN RAISE EXCEPTION 'legacy context identity or reference closure invalid'; END IF;
END $$;

CREATE TABLE thread_lifecycle_generations (
    thread_id uuid PRIMARY KEY,
    current_generation bigint NOT NULL CHECK (current_generation >= 1),
    lifecycle_state text NOT NULL CHECK (lifecycle_state IN ('ACTIVE', 'DELETED')),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION protect_thread_lifecycle_generations() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'thread generation cannot be deleted';
    END IF;
    IF NEW.thread_id IS DISTINCT FROM OLD.thread_id OR NEW.current_generation < OLD.current_generation THEN
        RAISE EXCEPTION 'thread generation identity or monotonicity violation';
    END IF;
    IF OLD.lifecycle_state = 'DELETED' AND NEW.lifecycle_state = 'ACTIVE'
       AND NEW.current_generation <= OLD.current_generation THEN
        RAISE EXCEPTION 'reactivation requires a new generation' USING ERRCODE = '23514';
    END IF;
    IF NOT (OLD.lifecycle_state = 'DELETED' AND NEW.lifecycle_state = 'ACTIVE')
       AND NEW.current_generation <> OLD.current_generation THEN
        RAISE EXCEPTION 'generation can change only during rebuild' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER thread_generation_immutable BEFORE DELETE OR UPDATE ON thread_lifecycle_generations
FOR EACH ROW EXECUTE FUNCTION protect_thread_lifecycle_generations();

CREATE TABLE session_leases (
    thread_id uuid PRIMARY KEY,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    FOREIGN KEY (thread_id) REFERENCES thread_lifecycle_generations(thread_id) ON DELETE RESTRICT,
    owner_instance_id text NOT NULL,
    fencing_token bigint NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
    lease_expires_at timestamptz NOT NULL,
    status text NOT NULL CHECK (status IN ('ACTIVE', 'RELEASED')),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 步骤 2：先加可空列。
ALTER TABLE context_archive ADD COLUMN thread_generation bigint;
ALTER TABLE context_summary ADD COLUMN thread_generation bigint;
ALTER TABLE context_revision ADD COLUMN thread_generation bigint;
ALTER TABLE context_maintenance ADD COLUMN thread_generation bigint;
ALTER TABLE refund_requests ADD COLUMN thread_generation bigint;
ALTER TABLE context_maintenance_attempt ADD COLUMN user_id text, ADD COLUMN conversation_id text, ADD COLUMN thread_generation bigint;
ALTER TABLE approvals ADD COLUMN user_id text, ADD COLUMN conversation_id text, ADD COLUMN thread_id uuid, ADD COLUMN thread_generation bigint;

-- 步骤 3：预检证明单生命周期之后回填；子记录只从父记录复制。
INSERT INTO thread_lifecycle_generations(thread_id,current_generation,lifecycle_state)
SELECT thread_id,1,'ACTIVE' FROM sessions;
UPDATE context_archive SET thread_generation=1;
UPDATE context_summary SET thread_generation=1;
UPDATE context_revision SET thread_generation=1;
UPDATE context_maintenance SET thread_generation=1;
UPDATE refund_requests SET thread_generation=1;
UPDATE context_maintenance_attempt a SET user_id=m.user_id, conversation_id=m.conversation_id, thread_generation=m.thread_generation
  FROM context_maintenance m WHERE a.maintenance_id=m.maintenance_id;
UPDATE approvals a SET user_id=r.user_id, conversation_id=r.conversation_id, thread_id=r.thread_id, thread_generation=r.thread_generation
  FROM refund_requests r WHERE a.application_id=r.application_id;

-- 步骤 4：NOT NULL 与活跃世代范围。
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['context_archive','context_summary','context_revision','context_maintenance','context_maintenance_attempt','refund_requests','approvals'] LOOP
    EXECUTE format('ALTER TABLE %I ALTER COLUMN thread_generation SET NOT NULL',t);
    EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I CHECK (thread_generation >= 1)',t,t || '_generation_positive');
  END LOOP;
END $$;
ALTER TABLE context_maintenance_attempt ALTER COLUMN user_id SET NOT NULL, ALTER COLUMN conversation_id SET NOT NULL;
ALTER TABLE approvals ALTER COLUMN user_id SET NOT NULL, ALTER COLUMN conversation_id SET NOT NULL, ALTER COLUMN thread_id SET NOT NULL;

ALTER TABLE context_archive ADD CONSTRAINT archive_generation_segment_uq UNIQUE(user_id,conversation_id,thread_generation,segment_id), ADD CONSTRAINT archive_generation_ref_uq UNIQUE(user_id,conversation_id,thread_generation,archive_ref);
ALTER TABLE context_summary ADD CONSTRAINT summary_generation_id_uq UNIQUE(user_id,conversation_id,thread_generation,summary_id), ADD CONSTRAINT summary_generation_input_uq UNIQUE(user_id,conversation_id,thread_generation,input_hash,version,source_checkpoint_id,policy_version,model_version,prompt_version);
ALTER TABLE context_revision ADD CONSTRAINT revision_generation_uq UNIQUE(user_id,conversation_id,thread_generation,revision);
ALTER TABLE context_maintenance ADD CONSTRAINT maintenance_generation_id_uq UNIQUE(maintenance_id,user_id,conversation_id,thread_generation), ADD CONSTRAINT maintenance_generation_content_uq UNIQUE(user_id,conversation_id,thread_generation,content_hash,policy_version);
ALTER TABLE refund_requests ADD CONSTRAINT refund_generation_task_uq UNIQUE(user_id,thread_generation,task_id), ADD CONSTRAINT refund_generation_call_uq UNIQUE(thread_id,thread_generation,task_id,call_id);

ALTER TABLE refund_requests
  ADD CONSTRAINT refund_application_identity_uq
    UNIQUE (application_id, user_id, conversation_id, thread_id, thread_generation),
  ADD CONSTRAINT refund_operation_application_identity_uq
    UNIQUE (operation_id, application_id, user_id, conversation_id, thread_id, thread_generation);
ALTER TABLE approvals
  ADD CONSTRAINT approval_application_identity_uq
    UNIQUE (approval_id, application_id, user_id, conversation_id, thread_id, thread_generation),
  ADD CONSTRAINT approval_refund_identity_fk
    FOREIGN KEY (application_id, user_id, conversation_id, thread_id, thread_generation)
    REFERENCES refund_requests (application_id, user_id, conversation_id, thread_id, thread_generation);

ALTER TABLE context_summary ADD CONSTRAINT summary_generation_parent_fk FOREIGN KEY(user_id,conversation_id,thread_generation,parent_summary_id) REFERENCES context_summary(user_id,conversation_id,thread_generation,summary_id);
ALTER TABLE context_revision ADD CONSTRAINT revision_generation_summary_fk FOREIGN KEY(user_id,conversation_id,thread_generation,summary_id) REFERENCES context_summary(user_id,conversation_id,thread_generation,summary_id), ADD CONSTRAINT revision_generation_parent_fk FOREIGN KEY(user_id,conversation_id,thread_generation,base_revision) REFERENCES context_revision(user_id,conversation_id,thread_generation,revision);
ALTER TABLE context_maintenance ADD CONSTRAINT maintenance_generation_summary_fk FOREIGN KEY(user_id,conversation_id,thread_generation,summary_id) REFERENCES context_summary(user_id,conversation_id,thread_generation,summary_id);
ALTER TABLE context_maintenance_attempt ADD CONSTRAINT attempt_generation_parent_fk FOREIGN KEY(maintenance_id,user_id,conversation_id,thread_generation) REFERENCES context_maintenance(maintenance_id,user_id,conversation_id,thread_generation);

DO $$
DECLARE r record; n integer := 0; cols text[];
BEGIN
 FOR r IN SELECT c.oid,c.conrelid,c.conname,c.contype FROM pg_constraint c
   WHERE c.conrelid IN ('context_summary'::regclass,'context_revision'::regclass,
      'context_maintenance'::regclass,'context_maintenance_attempt'::regclass,
      'approvals'::regclass) AND c.contype='f'
 LOOP
   SELECT array_agg(a.attname::text ORDER BY k.ord) INTO cols
     FROM pg_constraint c CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY k(attnum,ord)
     JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum WHERE c.oid=r.oid;
   IF (r.conrelid='context_summary'::regclass AND cols=ARRAY['user_id','conversation_id','parent_summary_id'])
      OR (r.conrelid='context_revision'::regclass AND cols IN (ARRAY['user_id','conversation_id','summary_id'],ARRAY['user_id','conversation_id','base_revision']))
      OR (r.conrelid='context_maintenance'::regclass AND cols=ARRAY['user_id','conversation_id','summary_id'])
      OR (r.conrelid='context_maintenance_attempt'::regclass AND cols=ARRAY['maintenance_id'])
      OR (r.conrelid='approvals'::regclass AND cols=ARRAY['application_id']) THEN
     EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',r.conrelid::regclass,r.conname); n:=n+1;
   END IF;
 END LOOP;
 IF n<>6 THEN RAISE EXCEPTION 'expected 6 legacy foreign keys, found %',n; END IF;
END $$;
DO $$
DECLARE r record; n integer := 0; cols text[];
BEGIN
 FOR r IN SELECT c.oid,c.conrelid,c.conname FROM pg_constraint c
   WHERE c.conrelid IN ('context_archive'::regclass,'context_summary'::regclass,
     'context_maintenance'::regclass,'refund_requests'::regclass) AND c.contype='u'
 LOOP
   SELECT array_agg(a.attname::text ORDER BY k.ord) INTO cols
     FROM pg_constraint c CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY k(attnum,ord)
     JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum WHERE c.oid=r.oid;
   IF (r.conrelid='context_archive'::regclass AND cols=ARRAY['user_id','conversation_id','archive_ref'])
    OR (r.conrelid='context_summary'::regclass AND cols=ARRAY['user_id','conversation_id','input_hash','version','source_checkpoint_id','policy_version','model_version','prompt_version'])
    OR (r.conrelid='context_maintenance'::regclass AND cols=ARRAY['user_id','conversation_id','content_hash','policy_version'])
    OR (r.conrelid='refund_requests'::regclass AND cols IN (ARRAY['user_id','task_id'],ARRAY['thread_id','task_id','call_id'])) THEN
     EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',r.conrelid::regclass,r.conname); n:=n+1;
   END IF;
 END LOOP;
 IF n<>5 THEN RAISE EXCEPTION 'expected 5 legacy unique constraints, found %',n; END IF;
END $$;
CREATE UNIQUE INDEX archive_generation_pk_idx ON context_archive(user_id,conversation_id,thread_generation,segment_id);
CREATE UNIQUE INDEX summary_generation_pk_idx ON context_summary(user_id,conversation_id,thread_generation,summary_id);
CREATE UNIQUE INDEX revision_generation_pk_idx ON context_revision(user_id,conversation_id,thread_generation,revision);
ALTER TABLE context_archive DROP CONSTRAINT context_archive_pkey, ADD PRIMARY KEY USING INDEX archive_generation_pk_idx;
ALTER TABLE context_summary DROP CONSTRAINT context_summary_pkey, ADD PRIMARY KEY USING INDEX summary_generation_pk_idx;
ALTER TABLE context_revision DROP CONSTRAINT context_revision_pkey, ADD PRIMARY KEY USING INDEX revision_generation_pk_idx;

DROP INDEX IF EXISTS context_archive_session_order;
CREATE INDEX context_archive_session_order ON context_archive (user_id, conversation_id, thread_generation, ordinal DESC);

CREATE FUNCTION validate_context_archive_refs() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- Lock referenced keys until commit so concurrent deletion cannot invalidate them.
    PERFORM 1 FROM context_archive a
      WHERE a.user_id = NEW.user_id AND a.conversation_id = NEW.conversation_id
        AND a.thread_generation = NEW.thread_generation AND a.archive_ref = ANY(NEW.archive_refs)
      ORDER BY a.archive_ref FOR KEY SHARE;
    IF EXISTS (
        SELECT 1 FROM unnest(NEW.archive_refs) AS refs(ref)
        WHERE refs.ref IS NULL OR NOT EXISTS (
            SELECT 1 FROM context_archive a
            WHERE a.user_id = NEW.user_id
              AND a.conversation_id = NEW.conversation_id
              AND a.thread_generation = NEW.thread_generation
              AND a.archive_ref = refs.ref
        )
    ) THEN
        RAISE EXCEPTION 'archive reference not found in generation'
            USING ERRCODE = '23503';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER summary_archive_refs_check
BEFORE INSERT OR UPDATE ON context_summary
FOR EACH ROW EXECUTE FUNCTION validate_context_archive_refs();
CREATE TRIGGER maintenance_archive_refs_check
BEFORE INSERT OR UPDATE ON context_maintenance
FOR EACH ROW EXECUTE FUNCTION validate_context_archive_refs();

CREATE TRIGGER revision_archive_refs_check BEFORE INSERT OR UPDATE ON context_revision FOR EACH ROW EXECUTE FUNCTION validate_context_archive_refs();

CREATE TABLE context_commit_intent (
    commit_id text PRIMARY KEY,
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    task_id text NOT NULL,
    run_id text NOT NULL,
    commit_kind text NOT NULL CHECK (commit_kind IN ('EPOCH_ADOPTION', 'TASK_COMPLETION')),
    source_node text NOT NULL CHECK (source_node IN ('supervisor', 'run_finish')),
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    base_checkpoint_id text,
    base_anchor_revision integer,
    target_anchor_revision integer NOT NULL CHECK (target_anchor_revision > 0),
    base_epoch_id integer NOT NULL CHECK (base_epoch_id >= 0),
    target_epoch_id integer NOT NULL CHECK (target_epoch_id >= base_epoch_id),
    base_frontier_hash text,
    target_frontier_hash text NOT NULL,
    output_digest_version text NOT NULL DEFAULT 'pending-output-v1',
    expected_output_channels text[] NOT NULL,
    expected_output_digest text NOT NULL,
    target_summary_id text,
    target_hot_message_ids text[] NOT NULL,
    source_override_id text,
    bound_checkpoint_id text,
    status text NOT NULL CHECK (status IN ('PREPARED', 'FINALIZED', 'ABORTED')),
    recovery_blocked boolean NOT NULL DEFAULT false,
    CHECK (NOT recovery_blocked OR status = 'PREPARED'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    FOREIGN KEY (user_id, conversation_id, thread_generation, target_summary_id)
        REFERENCES context_summary(user_id, conversation_id, thread_generation, summary_id)
);
CREATE UNIQUE INDEX uq_active_commit_intent
    ON context_commit_intent (user_id, conversation_id, thread_generation)
    WHERE status = 'PREPARED';
CREATE INDEX idx_commit_intent_run_id
    ON context_commit_intent (run_id, created_at ASC);

CREATE TABLE context_history_anchor (
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    anchor_revision integer NOT NULL CHECK (anchor_revision > 0),
    parent_anchor_revision integer,
    parent_frontier_hash text,
    checkpoint_id text NOT NULL,
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    epoch_id integer NOT NULL CHECK (epoch_id >= 0),
    summary_id text,
    summary_content_hash text,
    hot_message_ids text[] NOT NULL,
    last_message_id text,
    serialization_version text NOT NULL DEFAULT 'history-frontier-v2',
    frontier_hash text NOT NULL,
    status text NOT NULL CHECK (status IN ('COMMITTED', 'SUPERSEDED')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, conversation_id, thread_generation, anchor_revision),
    FOREIGN KEY (user_id, conversation_id, thread_generation, parent_anchor_revision)
        REFERENCES context_history_anchor(user_id, conversation_id, thread_generation, anchor_revision),
    FOREIGN KEY (user_id, conversation_id, thread_generation, summary_id)
        REFERENCES context_summary(user_id, conversation_id, thread_generation, summary_id),
    CHECK ((anchor_revision = 1) = (parent_anchor_revision IS NULL)),
    CHECK ((parent_anchor_revision IS NULL) = (parent_frontier_hash IS NULL)),
    CHECK ((epoch_id = 0) = (summary_id IS NULL))
);
CREATE UNIQUE INDEX uq_history_anchor_linear_chain
    ON context_history_anchor (user_id, conversation_id, thread_generation, COALESCE(parent_anchor_revision, 0));
CREATE UNIQUE INDEX uq_history_anchor_single_head
    ON context_history_anchor (user_id, conversation_id, thread_generation)
    WHERE status = 'COMMITTED';

CREATE TABLE context_run_override (
    override_id text PRIMARY KEY,
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    task_id text NOT NULL,
    generation integer NOT NULL CHECK (generation > 0),
    created_by_run_id text NOT NULL,
    last_used_run_id text NOT NULL,
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    base_epoch_id integer NOT NULL CHECK (base_epoch_id >= 0),
    base_frontier_hash text NOT NULL,
    base_checkpoint_id text NOT NULL,
    summary_id text NOT NULL,
    summary_content_hash text NOT NULL,
    covered_message_ids text[] NOT NULL,
    remainder_message_ids text[] NOT NULL,
    override_frontier_hash text NOT NULL,
    bound_checkpoint_id text,
    published_revision integer,
    legacy_migrated boolean NOT NULL DEFAULT false,
    status text NOT NULL CHECK (status IN ('PREPARED', 'CHECKPOINT_BOUND', 'PUBLISHED', 'DISCARDED')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (thread_id, thread_generation, task_id, generation),
    FOREIGN KEY (user_id, conversation_id, thread_generation, summary_id)
        REFERENCES context_summary(user_id, conversation_id, thread_generation, summary_id)
);
CREATE UNIQUE INDEX uq_active_task_override
    ON context_run_override (thread_id, thread_generation, task_id)
    WHERE status IN ('PREPARED', 'CHECKPOINT_BOUND');

CREATE TABLE agent_run_outcomes (
    run_id text PRIMARY KEY,
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    task_id text NOT NULL,
    execution_mode text NOT NULL DEFAULT 'NORMAL' CHECK (execution_mode IN ('NORMAL', 'RESUME', 'RECONCILE')),
    task_run_seq integer NOT NULL CHECK (task_run_seq > 0),
    workflow_id text NOT NULL CHECK (workflow_id = task_id),
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    -- 三维严格分离：Execution State / Context Commit State / Server-side SSE Publish State
    execution_status text NOT NULL CHECK (execution_status IN (
        'RUNNING', 'PAUSED', 'WAITING_INPUT', 'WAITING_APPROVAL',
        'COMMIT_PENDING', 'COMPLETED', 'FAILED', 'REJECTED'
    )),
    task_status text NOT NULL CHECK (task_status IN (
        'running', 'paused', 'needs_input', 'waiting_approval',
        'completed', 'rejected', 'failed', 'superseded'
    )),
    context_commit_status text NOT NULL CHECK (context_commit_status IN (
        'NONE', 'PENDING', 'COMMITTED', 'FAILED'
    )),
    -- 严格限定为服务端可观测的发布状态（绝不宣称客户端已收到，关闭 R8-04）
    sse_publish_status text NOT NULL DEFAULT 'NOT_ATTEMPTED' CHECK (sse_publish_status IN (
        'NOT_ATTEMPTED', 'UNKNOWN', 'ENQUEUED', 'INCOMPLETE'
    )),
    -- 多 Commit 独立槽位：保护已提交的 EPOCH_ADOPTION 事实不被后续失败覆盖（关闭 R8-03）
    adoption_commit_id text,
    adoption_anchor_revision integer,
    completion_commit_id text,
    completion_anchor_revision integer,
    active_commit_id text,
    final_answer text,
    sources jsonb NOT NULL DEFAULT '[]'::jsonb,
    error jsonb,
    model_call_usage jsonb NOT NULL DEFAULT '{"model_attempts": 0}'::jsonb,
    run_usage jsonb NOT NULL DEFAULT '{"tool_calls": 0, "active_elapsed_ms": 0}'::jsonb,
    usage_complete boolean NOT NULL DEFAULT false,
    started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    reconciled_at timestamptz,
    reconciliation_note text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (adoption_commit_id, user_id, conversation_id, thread_id, thread_generation, task_id)
        REFERENCES context_commit_intent(commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    FOREIGN KEY (completion_commit_id, user_id, conversation_id, thread_id, thread_generation, task_id)
        REFERENCES context_commit_intent(commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    FOREIGN KEY (active_commit_id, user_id, conversation_id, thread_id, thread_generation, task_id)
        REFERENCES context_commit_intent(commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    CHECK ((adoption_commit_id IS NULL) = (adoption_anchor_revision IS NULL)),
    CHECK ((completion_commit_id IS NULL) = (completion_anchor_revision IS NULL))
);
CREATE INDEX idx_run_outcomes_owner_task
    ON agent_run_outcomes (user_id, conversation_id, task_id, started_at DESC);

ALTER TABLE agent_run_outcomes
  ADD CONSTRAINT outcome_binding_identity_unique UNIQUE (run_id, user_id, conversation_id, thread_id, thread_generation, task_id);
CREATE TABLE approval_conflict_blocks (
    block_id uuid PRIMARY KEY,
    thread_id uuid NOT NULL,
    thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
    user_id text NOT NULL,
    conversation_id text NOT NULL,
    task_id text NOT NULL,
    old_run_id text NOT NULL,
    adoption_commit_id text,
    adoption_anchor_revision integer CHECK (adoption_anchor_revision > 0),
    conflict_type text NOT NULL,
    evidence_summary jsonb NOT NULL CHECK (jsonb_typeof(evidence_summary) = 'object'),
    status text NOT NULL CHECK (status IN ('ACTIVE', 'RECONCILING', 'RESOLVED', 'TERMINATED')),
    version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    FOREIGN KEY (old_run_id, user_id, conversation_id, thread_id, thread_generation, task_id)
      REFERENCES agent_run_outcomes(run_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    FOREIGN KEY (adoption_commit_id, user_id, conversation_id, thread_id, thread_generation, task_id)
      REFERENCES context_commit_intent(commit_id, user_id, conversation_id, thread_id, thread_generation, task_id),
    CHECK ((adoption_commit_id IS NULL) = (adoption_anchor_revision IS NULL)),
    CHECK ((status IN ('ACTIVE', 'RECONCILING') AND closed_at IS NULL) OR
           (status IN ('RESOLVED', 'TERMINATED') AND closed_at IS NOT NULL))
);
CREATE UNIQUE INDEX uq_approval_conflict_active_thread ON approval_conflict_blocks(thread_id, thread_generation)
    WHERE status IN ('ACTIVE', 'RECONCILING');

ALTER TABLE agent_run_outcomes
  ADD CONSTRAINT outcome_task_sequence_unique UNIQUE (user_id, conversation_id, thread_generation, task_id, task_run_seq);
CREATE UNIQUE INDEX outcome_task_completed_unique
  ON agent_run_outcomes (user_id, conversation_id, thread_generation, task_id)
  WHERE execution_status = 'COMPLETED' AND context_commit_status = 'COMMITTED';

CREATE TABLE reconcile_run_bindings (
  reconcile_run_id text PRIMARY KEY,
  source_run_id text NOT NULL UNIQUE,
  user_id text NOT NULL,
  conversation_id text NOT NULL,
  thread_id uuid NOT NULL,
  thread_generation bigint NOT NULL CHECK (thread_generation >= 1),
  task_id text NOT NULL,
  operation_id uuid NOT NULL UNIQUE,
  source_approval_id uuid NOT NULL,
  source_application_id uuid NOT NULL,
  source_call_id text NOT NULL,
  expected_call_digest text NOT NULL,
  binding_digest text NOT NULL,
  checkpoint_ns text NOT NULL,
  checkpoint_id text NOT NULL,
  FOREIGN KEY (thread_id) REFERENCES thread_lifecycle_generations (thread_id) ON DELETE RESTRICT,
  FOREIGN KEY (reconcile_run_id, user_id, conversation_id, thread_id, thread_generation, task_id)
    REFERENCES agent_run_outcomes (run_id, user_id, conversation_id, thread_id, thread_generation, task_id),
  FOREIGN KEY (source_run_id, user_id, conversation_id, thread_id, thread_generation, task_id)
    REFERENCES agent_run_outcomes (run_id, user_id, conversation_id, thread_id, thread_generation, task_id),
  FOREIGN KEY (operation_id, source_application_id, user_id, conversation_id, thread_id, thread_generation)
    REFERENCES refund_requests (operation_id, application_id, user_id, conversation_id, thread_id, thread_generation),
  FOREIGN KEY (source_approval_id, source_application_id, user_id, conversation_id, thread_id, thread_generation)
    REFERENCES approvals (approval_id, application_id, user_id, conversation_id, thread_id, thread_generation),
  CHECK (source_run_id <> reconcile_run_id)
);

CREATE FUNCTION protect_referenced_context_archive() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND (NEW.user_id, NEW.conversation_id, NEW.thread_generation, NEW.archive_ref)
       IS NOT DISTINCT FROM (OLD.user_id, OLD.conversation_id, OLD.thread_generation, OLD.archive_ref) THEN
        RETURN NULL;
    END IF;
    IF EXISTS (SELECT 1 FROM context_summary WHERE user_id=OLD.user_id AND conversation_id=OLD.conversation_id AND thread_generation=OLD.thread_generation AND OLD.archive_ref=ANY(archive_refs))
       OR EXISTS (SELECT 1 FROM context_maintenance WHERE user_id=OLD.user_id AND conversation_id=OLD.conversation_id AND thread_generation=OLD.thread_generation AND OLD.archive_ref=ANY(archive_refs))
       OR EXISTS (SELECT 1 FROM context_revision WHERE user_id=OLD.user_id AND conversation_id=OLD.conversation_id AND thread_generation=OLD.thread_generation AND OLD.archive_ref=ANY(archive_refs)) THEN
        RAISE EXCEPTION 'referenced archive identity cannot be removed' USING ERRCODE='23503';
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER archive_references_protected AFTER DELETE OR UPDATE ON context_archive
FOR EACH ROW EXECUTE FUNCTION protect_referenced_context_archive();

CREATE FUNCTION prohibit_history_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'history table cannot be truncated' USING ERRCODE = '23514';
END $$;
CREATE TRIGGER prevent_truncate BEFORE TRUNCATE ON thread_lifecycle_generations FOR EACH STATEMENT EXECUTE FUNCTION prohibit_history_truncate();
CREATE TRIGGER prevent_truncate BEFORE TRUNCATE ON agent_run_outcomes FOR EACH STATEMENT EXECUTE FUNCTION prohibit_history_truncate();
CREATE TRIGGER prevent_truncate BEFORE TRUNCATE ON reconcile_run_bindings FOR EACH STATEMENT EXECUTE FUNCTION prohibit_history_truncate();
CREATE TRIGGER prevent_truncate BEFORE TRUNCATE ON context_archive FOR EACH STATEMENT EXECUTE FUNCTION prohibit_history_truncate();
CREATE TRIGGER prevent_truncate BEFORE TRUNCATE ON context_commit_intent FOR EACH STATEMENT EXECUTE FUNCTION prohibit_history_truncate();
CREATE TRIGGER prevent_truncate BEFORE TRUNCATE ON context_history_anchor FOR EACH STATEMENT EXECUTE FUNCTION prohibit_history_truncate();
CREATE TRIGGER prevent_truncate BEFORE TRUNCATE ON approval_conflict_blocks FOR EACH STATEMENT EXECUTE FUNCTION prohibit_history_truncate();

CREATE FUNCTION protect_agent_run_outcomes_immutability() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'run outcome cannot be deleted'; END IF;
    IF (NEW.run_id, NEW.user_id, NEW.conversation_id, NEW.thread_id, NEW.thread_generation, NEW.task_id, NEW.execution_mode, NEW.task_run_seq, NEW.workflow_id)
       IS DISTINCT FROM (OLD.run_id, OLD.user_id, OLD.conversation_id, OLD.thread_id, OLD.thread_generation, OLD.task_id, OLD.execution_mode, OLD.task_run_seq, OLD.workflow_id)
       OR (OLD.adoption_anchor_revision IS NOT NULL AND (NEW.adoption_commit_id, NEW.adoption_anchor_revision) IS DISTINCT FROM (OLD.adoption_commit_id, OLD.adoption_anchor_revision))
       OR (OLD.completion_anchor_revision IS NOT NULL AND (NEW.completion_commit_id, NEW.completion_anchor_revision) IS DISTINCT FROM (OLD.completion_commit_id, OLD.completion_anchor_revision)) THEN
        RAISE EXCEPTION 'run outcome identity or committed slot cannot change';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER run_outcomes_immutable BEFORE UPDATE OR DELETE ON agent_run_outcomes
FOR EACH ROW EXECUTE FUNCTION protect_agent_run_outcomes_immutability();

CREATE FUNCTION protect_reconcile_run_bindings_immutability() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'reconcile binding cannot be deleted'; END IF;
    IF NEW IS DISTINCT FROM OLD THEN RAISE EXCEPTION 'reconcile binding cannot change'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER reconcile_bindings_immutable BEFORE UPDATE OR DELETE ON reconcile_run_bindings
FOR EACH ROW EXECUTE FUNCTION protect_reconcile_run_bindings_immutability();

CREATE FUNCTION check_reconcile_outcome_binding() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target_run text; mode text; binding_count bigint;
BEGIN
    IF TG_TABLE_NAME = 'agent_run_outcomes' THEN
        target_run := NEW.run_id;
    ELSIF TG_OP = 'DELETE' THEN
        target_run := OLD.reconcile_run_id;
    ELSE
        target_run := NEW.reconcile_run_id;
    END IF;
    SELECT execution_mode INTO mode FROM agent_run_outcomes WHERE run_id=target_run;
    SELECT count(*) INTO binding_count FROM reconcile_run_bindings WHERE reconcile_run_id=target_run;
    IF mode IS NULL OR (mode = 'RECONCILE' AND binding_count <> 1)
       OR (mode <> 'RECONCILE' AND binding_count <> 0) THEN
        RAISE EXCEPTION 'reconcile outcome and binding mismatch' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER outcome_binding_consistency AFTER INSERT OR UPDATE ON agent_run_outcomes
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_reconcile_outcome_binding();
CREATE CONSTRAINT TRIGGER binding_outcome_consistency AFTER INSERT OR UPDATE OR DELETE ON reconcile_run_bindings
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_reconcile_outcome_binding();

REVOKE CREATE ON SCHEMA public FROM PUBLIC;

DO $$
DECLARE t text; bad boolean;
BEGIN
 FOREACH t IN ARRAY ARRAY['context_archive','context_summary','context_revision','context_maintenance','context_maintenance_attempt','refund_requests','approvals'] LOOP
   EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I WHERE thread_generation IS NULL OR thread_generation < 1)',t) INTO bad;
   IF bad THEN RAISE EXCEPTION 'invalid generation in %',t; END IF;
 END LOOP;
 FOREACH t IN ARRAY ARRAY['thread_lifecycle_generations','session_leases','context_commit_intent','context_history_anchor','context_run_override','agent_run_outcomes','approval_conflict_blocks','reconcile_run_bindings'] LOOP
   IF to_regclass(format('public.%I', t)) IS NULL THEN
     RAISE EXCEPTION 'missing migration table %', t;
   END IF;
 END LOOP;
 IF EXISTS (SELECT 1 FROM sessions s FULL JOIN thread_lifecycle_generations g ON g.thread_id=s.thread_id WHERE s.thread_id IS NULL OR g.thread_id IS NULL OR g.current_generation<>1 OR g.lifecycle_state<>'ACTIVE')
   OR EXISTS (SELECT 1 FROM pg_constraint WHERE conname IN ('summary_generation_parent_fk','revision_generation_summary_fk','revision_generation_parent_fk','maintenance_generation_summary_fk','attempt_generation_parent_fk','approval_refund_identity_fk') AND NOT convalidated)
   OR (SELECT count(*) FROM pg_constraint WHERE conname IN ('summary_generation_parent_fk','revision_generation_summary_fk','revision_generation_parent_fk','maintenance_generation_summary_fk','attempt_generation_parent_fk','approval_refund_identity_fk') AND convalidated) <> 6
   OR NOT EXISTS (SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE c.relname='refund_requests_order_succeeded' AND i.indrelid='refund_requests'::regclass AND i.indisunique AND i.indisvalid AND pg_get_expr(i.indpred,i.indrelid) = '(status = ''SUCCEEDED''::text)')
 THEN RAISE EXCEPTION 'migration invariant failed'; END IF;
END $$;
