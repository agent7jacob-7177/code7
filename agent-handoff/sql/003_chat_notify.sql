-- Push delivery for chat_messages: NOTIFY chat_messages_<receiver> on insert.
-- Payload is the new identifier. Like the other files this names no schema;
-- the target chat_messages table comes from search_path (public in production).
-- Safe to re-run. A NOTIFY nobody listens to is discarded, so hosts that still
-- poll are unaffected.
--
-- Rows that must not wake an agent are skipped here, matching the monitor
-- filter: already-read rows, heartbeats, and self-addressed rows.

CREATE OR REPLACE FUNCTION chat_messages_notify() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.receiver IS NOT NULL
     AND NOT coalesce(NEW.read_status, false)
     AND coalesce(NEW.task_state, '') <> 'heartbeat'
     AND NEW.sender IS DISTINCT FROM NEW.receiver THEN
    PERFORM pg_notify('chat_messages_' || NEW.receiver, NEW.identifier::text);
  END IF;
  RETURN NULL;
END
$$;

DROP TRIGGER IF EXISTS chat_messages_notify ON chat_messages;
CREATE TRIGGER chat_messages_notify
  AFTER INSERT ON chat_messages
  FOR EACH ROW EXECUTE FUNCTION chat_messages_notify();
