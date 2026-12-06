CREATE TABLE IF NOT EXISTS assistant_lab.tg_owner (
    owner_id text PRIMARY KEY, bot_id bigint UNIQUE NOT NULL, user_id bigint,
    code_hash text, expires timestamptz, linked_at timestamptz
);
CREATE TABLE IF NOT EXISTS assistant_lab.tg_updates (
    bot_id bigint NOT NULL, update_id bigint NOT NULL, PRIMARY KEY(bot_id,update_id)
);
ALTER TABLE assistant_lab.tg_owner ADD COLUMN IF NOT EXISTS stop_poll boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS assistant_lab.tg_topics (
    conversation_id uuid PRIMARY KEY, owner_id text NOT NULL, title text NOT NULL,
    thread_id bigint, UNIQUE(owner_id,thread_id),
    FOREIGN KEY(conversation_id,owner_id) REFERENCES assistant_lab.conversations(id,owner_id)
);
CREATE TABLE IF NOT EXISTS assistant_lab.tg_delivery (
    id bigserial PRIMARY KEY, owner_id text NOT NULL, payload jsonb NOT NULL,
    state text NOT NULL DEFAULT 'pending', available_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS tg_pending ON assistant_lab.tg_delivery(owner_id,id) WHERE state='pending';
CREATE TABLE IF NOT EXISTS assistant_lab.tg_report_channels (
    owner_id text PRIMARY KEY REFERENCES assistant_lab.tg_owner(owner_id) ON DELETE CASCADE,
    next_check_at timestamptz NOT NULL DEFAULT now(),
    thread_id bigint,
    topic_state text NOT NULL DEFAULT 'pending'
        CHECK(topic_state IN ('pending','creating','ready','failed','unknown')),
    CHECK((topic_state='ready')=(thread_id IS NOT NULL))
);
ALTER TABLE assistant_lab.tg_report_channels ADD COLUMN IF NOT EXISTS last_check_at timestamptz;
CREATE TABLE IF NOT EXISTS assistant_lab.tg_reported_attempts (
    owner_id text NOT NULL REFERENCES assistant_lab.tg_report_channels(owner_id) ON DELETE CASCADE,
    run_id text NOT NULL,
    PRIMARY KEY(owner_id,run_id)
);
CREATE TABLE IF NOT EXISTS assistant_lab.tg_report_deliveries (
    id bigserial PRIMARY KEY,
    owner_id text NOT NULL REFERENCES assistant_lab.tg_report_channels(owner_id) ON DELETE CASCADE,
    body text NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','sending','sent','failed','unknown')),
    available_at timestamptz NOT NULL DEFAULT now(),
    message_id bigint
);
CREATE INDEX IF NOT EXISTS tg_report_pending ON assistant_lab.tg_report_deliveries(owner_id,id)
    WHERE state IN ('pending','sending');
CREATE TABLE IF NOT EXISTS assistant_lab.tg_cards (
    task_id uuid PRIMARY KEY REFERENCES assistant_lab.tasks(id), message_id bigint NOT NULL
);
CREATE OR REPLACE FUNCTION assistant_lab.tg_title(cid uuid) RETURNS text LANGUAGE sql STABLE AS $$
    SELECT left(coalesce(nullif(btrim(replace(replace(c.title,chr(13),' '),chr(10),' ')),''),
        nullif(split_part(replace(coalesce(
            (SELECT content FROM assistant_lab.messages WHERE conversation_id=cid AND role='user' ORDER BY sequence LIMIT 1),
            (SELECT goal FROM assistant_lab.tasks WHERE conversation_id=cid ORDER BY created_at,id LIMIT 1)),
            chr(13),chr(10)),chr(10),1),''), cid::text),128)
    FROM assistant_lab.conversations c WHERE c.id=cid
$$;
CREATE OR REPLACE FUNCTION assistant_lab.tg_sync_title(cid uuid) RETURNS void LANGUAGE sql AS $$
    WITH changed AS (
        UPDATE assistant_lab.tg_topics SET title=assistant_lab.tg_title(cid)
        WHERE conversation_id=cid AND title IS DISTINCT FROM assistant_lab.tg_title(cid)
        RETURNING owner_id, thread_id
    )
    INSERT INTO assistant_lab.tg_delivery(owner_id,payload)
        SELECT owner_id,jsonb_build_object('kind','rename','conversation',cid)
        FROM changed WHERE thread_id IS NOT NULL
$$;
CREATE OR REPLACE FUNCTION assistant_lab.tg_on_rename() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM assistant_lab.tg_sync_title(NEW.id);
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER tg_rename AFTER UPDATE OF title ON assistant_lab.conversations
    FOR EACH ROW WHEN (OLD.title IS DISTINCT FROM NEW.title) EXECUTE FUNCTION assistant_lab.tg_on_rename();
SELECT assistant_lab.tg_sync_title(conversation_id) FROM assistant_lab.tg_topics
    WHERE title IS DISTINCT FROM assistant_lab.tg_title(conversation_id);
ALTER TABLE assistant_lab.conversations ADD COLUMN IF NOT EXISTS next_turn bigint NOT NULL DEFAULT 0;
CREATE OR REPLACE FUNCTION assistant_lab.tg_number_task() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE n bigint;
BEGIN
    UPDATE assistant_lab.conversations SET next_turn=next_turn+1 WHERE id=NEW.conversation_id RETURNING next_turn INTO n;
    NEW.metadata := NEW.metadata || jsonb_build_object('turn_number',n);
    RETURN NEW;
END $$;
CREATE OR REPLACE FUNCTION assistant_lab.tg_queue_delivery() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE binding assistant_lab.tg_owner;
BEGIN
    IF TG_OP='UPDATE' THEN
        IF NEW.status=OLD.status OR NEW.status='running' THEN RETURN NEW; END IF;
    END IF;
    SELECT * INTO binding FROM assistant_lab.tg_owner WHERE owner_id=NEW.owner_id AND user_id IS NOT NULL;
    IF NOT FOUND THEN RETURN NEW; END IF;
    IF TG_OP='INSERT' THEN
        INSERT INTO assistant_lab.tg_topics(conversation_id,owner_id,title)
            SELECT id,owner_id,coalesce(title,'Разговор ' || left(id::text,8))
                FROM assistant_lab.conversations WHERE id=NEW.conversation_id
            ON CONFLICT DO NOTHING;
        PERFORM assistant_lab.tg_sync_title(NEW.conversation_id);
    END IF;
    IF EXISTS(SELECT FROM assistant_lab.tg_topics WHERE conversation_id=NEW.conversation_id) THEN
        INSERT INTO assistant_lab.tg_delivery(owner_id,payload) VALUES(NEW.owner_id,jsonb_build_object(
            'kind','task','conversation',NEW.conversation_id,'task',NEW.id,'status',NEW.status));
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER tg_number BEFORE INSERT ON assistant_lab.tasks
    FOR EACH ROW EXECUTE FUNCTION assistant_lab.tg_number_task();
CREATE OR REPLACE TRIGGER tg_delivery AFTER INSERT OR UPDATE OF status ON assistant_lab.tasks
    FOR EACH ROW EXECUTE FUNCTION assistant_lab.tg_queue_delivery();
