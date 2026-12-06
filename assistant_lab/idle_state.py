"""Stored goals and attempts for the PostgreSQL background worker."""

from dataclasses import dataclass, replace
import json
from uuid import uuid4

from .idle_profile import GrowthGoal


IDLE_DDL = (
    """CREATE TABLE IF NOT EXISTS assistant_lab.idle_tasks (
           id uuid PRIMARY KEY, owner_id text NOT NULL, project text NOT NULL, target text NOT NULL,
           goal text NOT NULL, acceptance jsonb NOT NULL, current_attempt integer NOT NULL,
           created_at timestamptz NOT NULL DEFAULT now(),
           UNIQUE(owner_id,project,target))""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.idle_attempts (
           task_id uuid NOT NULL REFERENCES assistant_lab.idle_tasks(id) ON DELETE CASCADE,
           attempt integer NOT NULL, run_id text NOT NULL UNIQUE,
           base_commit text NOT NULL, identity text NOT NULL,
           status text NOT NULL CHECK(status IN ('running','paused','completed','failed','needs_review')),
           reason text, checkpoint jsonb, artifacts jsonb NOT NULL DEFAULT '{}'::jsonb,
           transitions jsonb NOT NULL DEFAULT '[]'::jsonb,
           started_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
           PRIMARY KEY(task_id,attempt))""",
    """CREATE INDEX IF NOT EXISTS idle_tasks_recent
           ON assistant_lab.idle_tasks(owner_id,created_at DESC,id)""",
)

GROWTH_DDL = (
    "ALTER TABLE assistant_lab.idle_tasks ADD COLUMN IF NOT EXISTS growth jsonb",
    """CREATE TABLE IF NOT EXISTS assistant_lab.idle_growth_scans (
           owner_id text NOT NULL, project text NOT NULL, revision text NOT NULL,
           run_id text NOT NULL, status text NOT NULL, next_scan_at timestamptz NOT NULL,
           PRIMARY KEY(owner_id,project))""",
)


@dataclass(frozen=True)
class IdleAttempt:
    task_id: str
    target: str
    attempt: int
    run_id: str
    base_commit: str
    identity: str
    status: str
    reason: str | None
    checkpoint: dict | None
    artifacts: dict


class IdleProjectState:
    """Updates are committed while the session retains its project advisory lock."""

    def __init__(self, conn, owner_id, project):
        self.conn = conn
        self.owner_id = owner_id
        self.project = project

    def attempts(self):
        with self.conn.transaction():
            rows = self.conn.execute("""
                SELECT t.id::text AS task_id,t.target,a.attempt,a.run_id,a.base_commit,a.identity,
                       a.status,a.reason,a.checkpoint,a.artifacts
                FROM assistant_lab.idle_tasks t JOIN assistant_lab.idle_attempts a
                    ON a.task_id=t.id AND a.attempt=t.current_attempt
                WHERE t.owner_id=%s AND t.project=%s""", (self.owner_id, self.project)).fetchall()
        return {row["target"]: IdleAttempt(**row) for row in rows}

    def growth_goals(self):
        with self.conn.transaction():
            rows = self.conn.execute("""
                SELECT target,goal,acceptance,growth FROM assistant_lab.idle_tasks
                WHERE owner_id=%s AND project=%s AND growth IS NOT NULL ORDER BY created_at,id
                """, (self.owner_id, self.project)).fetchall()
        return tuple(GrowthGoal(row["target"], row["goal"], tuple(row["acceptance"]),
                                tuple(row["growth"]["expected_titles"]), row["growth"]["source_path"],
                                row["growth"]["finding"]) for row in rows)

    def begin_growth_scan(self, revision, run_id):
        with self.conn.transaction():
            row = self.conn.execute("""
                INSERT INTO assistant_lab.idle_growth_scans AS scan
                    (owner_id,project,revision,run_id,status,next_scan_at)
                VALUES(%s,%s,%s,%s,'running',now()+interval '10 minutes')
                ON CONFLICT(owner_id,project) DO UPDATE SET revision=excluded.revision,
                    run_id=excluded.run_id,status=excluded.status,next_scan_at=excluded.next_scan_at
                WHERE scan.revision<>excluded.revision OR scan.next_scan_at<=now() RETURNING run_id
                """, (self.owner_id, self.project, revision, run_id)).fetchone()
        return row is not None

    def finish_growth_scan(self, run_id, status, goal=None):
        with self.conn.transaction():
            if goal is not None:
                metadata = {"expected_titles": goal.expected_titles, "source_path": goal.source_path,
                            "finding": goal.finding, "analysis_run_id": run_id}
                row = self.conn.execute("""
                    INSERT INTO assistant_lab.idle_tasks(id,owner_id,project,target,goal,acceptance,current_attempt,growth)
                    VALUES(%s::uuid,%s,%s,%s,%s,%s::jsonb,0,%s::jsonb)
                    ON CONFLICT(owner_id,project,target) DO NOTHING RETURNING id
                    """, (str(uuid4()), self.owner_id, self.project, goal.target, goal.description,
                          json.dumps(goal.acceptance), json.dumps(metadata))).fetchone()
                status = "queued" if row else "duplicate"
            self.conn.execute("""
                UPDATE assistant_lab.idle_growth_scans SET status=%s,
                    next_scan_at=CASE WHEN %s IN ('queued','paused') THEN now() ELSE now()+interval '10 minutes' END
                WHERE owner_id=%s AND project=%s AND run_id=%s
                """, (status, status, self.owner_id, self.project, run_id))
        return status

    def start(self, target, goal, acceptance, base_commit, identity, run_id):
        with self.conn.transaction():
            row = self.conn.execute("""
                INSERT INTO assistant_lab.idle_tasks AS task(id,owner_id,project,target,goal,acceptance,current_attempt)
                VALUES(%s::uuid,%s,%s,%s,%s,%s::jsonb,1)
                ON CONFLICT(owner_id,project,target) DO UPDATE
                    SET current_attempt=task.current_attempt+1,
                        goal=excluded.goal,acceptance=excluded.acceptance
                RETURNING id::text,current_attempt""",
                (str(uuid4()), self.owner_id, self.project, target, goal, json.dumps(acceptance))).fetchone()
            self.conn.execute("""
                INSERT INTO assistant_lab.idle_attempts(task_id,attempt,run_id,base_commit,identity,status,transitions)
                VALUES(%s::uuid,%s,%s,%s,%s,'running',
                       jsonb_build_array(jsonb_build_object('status','running','time',now())))""",
                (row["id"], row["current_attempt"], run_id, base_commit, identity))
        return IdleAttempt(row["id"], target, row["current_attempt"], run_id, base_commit, identity,
                           "running", None, None, {})

    def save(self, attempt, **changes):
        saved = replace(attempt, **changes)
        with self.conn.transaction():
            self.conn.execute("""
                UPDATE assistant_lab.idle_attempts SET status=%s,reason=%s,checkpoint=%s::jsonb,
                    artifacts=%s::jsonb,updated_at=now(),
                    transitions=CASE WHEN status IS DISTINCT FROM %s OR reason IS DISTINCT FROM %s
                        THEN transitions || jsonb_build_array(jsonb_build_object(
                            'status',%s::text,'reason',%s::text,'time',now()))
                        ELSE transitions END
                WHERE task_id=%s::uuid AND attempt=%s""",
                (saved.status, saved.reason, json.dumps(saved.checkpoint), json.dumps(saved.artifacts),
                 saved.status, saved.reason, saved.status, saved.reason, saved.task_id, saved.attempt))
        return saved
