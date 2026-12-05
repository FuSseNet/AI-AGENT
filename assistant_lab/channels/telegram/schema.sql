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
CREATE TABLE IF NOT EXISTS assistant_lab.tg_cards (
    task_id uuid PRIMARY KEY REFERENCES assistant_lab.tasks(id), message_id bigint NOT NULL
);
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
