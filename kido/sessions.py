import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
import os


class SessionStore:
    def __init__(self, enabled=True):
        from kido.paths import state_dir
        root=state_dir("sessions")
        self.db=sqlite3.connect(root/"sessions.sqlite3") if enabled else sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,name TEXT,created TEXT,updated TEXT,history TEXT)")
        self.db.commit()
    def create(self,name="Session"):
        sid=uuid.uuid4().hex[:12]; now=datetime.now(timezone.utc).isoformat()
        self.db.execute("INSERT INTO sessions VALUES(?,?,?,?,?)",(sid,name,now,now,"[]"));self.db.commit();return sid
    def list(self): return self.db.execute("SELECT id,name,updated FROM sessions ORDER BY updated DESC").fetchall()
    def load(self,sid):
        row=self.db.execute("SELECT history FROM sessions WHERE id=?",(sid,)).fetchone()
        if not row: raise KeyError(sid)
        return json.loads(row[0])
    def save(self,sid,history):
        self.db.execute("UPDATE sessions SET history=?,updated=? WHERE id=?",(json.dumps(history[-20:]),datetime.now(timezone.utc).isoformat(),sid));self.db.commit()
    def delete(self,sid): self.db.execute("DELETE FROM sessions WHERE id=?",(sid,));self.db.commit()
    def rename(self,sid,name): self.db.execute("UPDATE sessions SET name=?,updated=? WHERE id=?",(name,datetime.now(timezone.utc).isoformat(),sid));self.db.commit()
    def export(self,sid,path): Path(path).write_text(json.dumps(self.load(sid),indent=2),encoding="utf-8")
    def close(self): self.db.close()
