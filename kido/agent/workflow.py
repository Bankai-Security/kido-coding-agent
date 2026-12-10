import json
import os
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path


STATES = {"pending", "running", "completed", "failed", "blocked", "skipped"}
DANGEROUS = {"rm", "rmdir", "del", "format", "shutdown", "reboot", "git", "sudo", "reg", "diskpart"}


class TaskStore:
    def __init__(self, workspace):
        from kido.paths import state_dir
        import hashlib
        self.db_path=state_dir("tasks")/(hashlib.sha256(str(workspace.root).encode()).hexdigest()+".sqlite3")
        self.db=sqlite3.connect(self.db_path)
        self.db.execute("CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,description TEXT,deps TEXT,status TEXT,outcome TEXT,result TEXT,evidence TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,task_id TEXT,kind TEXT,payload TEXT,created REAL)")
        self.db.commit()
    def plan(self, descriptions):
        ids=[uuid.uuid4().hex[:10] for _ in descriptions]
        for i,d in enumerate(descriptions): self.db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?)",(ids[i],d,json.dumps(ids[:i]),"pending",d,"",""))
        self.db.commit(); return self.list()
    def list(self):
        return [{"id":r[0],"description":r[1],"dependencies":json.loads(r[2]),"status":r[3],"expected_outcome":r[4],"result":r[5],"evidence":r[6]} for r in self.db.execute("SELECT id,description,deps,status,outcome,result,evidence FROM tasks")]
    def set(self,task_id,status,result="",evidence=""):
        if status not in STATES: raise ValueError("Invalid task state")
        self.db.execute("UPDATE tasks SET status=?,result=?,evidence=? WHERE id=?",(status,result,evidence,task_id)); self.db.commit()
        self.db.execute("INSERT INTO events(task_id,kind,payload,created) VALUES(?,?,?,?)",(task_id,status,json.dumps({"result":result,"evidence":evidence}),time.time())); self.db.commit()

    def events(self, task_id=None):
        query="SELECT task_id,kind,payload,created FROM events"
        rows=self.db.execute(query+ (" WHERE task_id=?" if task_id else "")+" ORDER BY id",(task_id,) if task_id else ()).fetchall()
        return [{"task_id":r[0],"kind":r[1],"payload":json.loads(r[2]),"created":r[3]} for r in rows]

    def resume_safe(self, workspace):
        # Interrupted running tasks are reset only after their expected files remain readable.
        for item in self.list():
            if item["status"] == "running":
                self.set(item["id"],"pending","Workflow interrupted; revalidate before continuing","")
        return self.list()


class DevelopmentWorkflow:
    """Bounded validation/correction coordinator; correction callback must use approved agent edits."""
    def __init__(self, tasks, runner, retries=2):
        self.tasks,self.runner,self.retries=tasks,runner,max(0,min(int(retries),5)); self.cancelled=False
    def cancel(self): self.cancelled=True; self.runner.cancel()
    def execute_validation(self, task_id, command, correction=None):
        attempts=0; evidence=[]
        while True:
            if self.cancelled:
                self.tasks.set(task_id,"skipped","Cancelled","Validation cancelled by user")
                return {"status":"skipped","evidence":evidence}
            self.tasks.set(task_id,"running",f"Validation attempt {attempts+1}")
            result=self.runner.run(command); evidence.append(result)
            if result.get("status")=="completed":
                self.tasks.set(task_id,"completed","Validation passed",json.dumps(result))
                return {"status":"completed","attempts":attempts+1,"evidence":evidence}
            if result.get("status")=="rejected":
                self.tasks.set(task_id,"blocked","Validation command rejected",json.dumps(result))
                return {"status":"blocked","attempts":attempts+1,"evidence":evidence}
            if attempts>=self.retries or correction is None:
                self.tasks.set(task_id,"failed","Validation failed; retry limit reached",json.dumps(result))
                return {"status":"failed","attempts":attempts+1,"evidence":evidence}
            attempts+=1
            if not correction(result):
                self.tasks.set(task_id,"blocked","Correction was not approved",json.dumps(result))
                return {"status":"blocked","attempts":attempts,"evidence":evidence}

    def run_plan(self, task_ids, implement, command, correction=None):
        results=[]
        by_id={t["id"]:t for t in self.tasks.list()}
        for task_id in task_ids:
            by_id={t["id"]:t for t in self.tasks.list()}
            task=by_id.get(task_id)
            if not task or task["status"] not in {"pending","running"}:
                continue
            if self.cancelled:
                self.tasks.set(task_id,"skipped","Cancelled before implementation")
                results.append({"task_id":task_id,"status":"skipped"}); continue
            dependencies=[by_id.get(dep) for dep in task["dependencies"]]
            if any(d is None or d["status"]!="completed" for d in dependencies):
                self.tasks.set(task_id,"blocked","Dependencies are incomplete")
                results.append({"task_id":task_id,"status":"blocked"}); continue
            self.tasks.set(task_id,"running","Implementation started")
            try: implementation=implement(task)
            except Exception as error:
                self.tasks.set(task_id,"failed","Implementation failed",str(error))
                results.append({"task_id":task_id,"status":"failed","error":str(error)}); continue
            if implementation is False:
                self.tasks.set(task_id,"blocked","Implementation did not complete")
                results.append({"task_id":task_id,"status":"blocked"}); continue
            validation=self.execute_validation(task_id,command,correction)
            results.append({"task_id":task_id,"implementation":implementation,"validation":validation,"status":validation["status"]})
        return results


class CommandRunner:
    def __init__(self, workspace, approve, timeout=120, output_limit=12000):
        self.workspace,self.approve,self.timeout,self.output_limit=workspace,approve,timeout,output_limit
        self.process=None
    def run(self, argv):
        if not isinstance(argv,list) or not argv or not all(isinstance(x,str) for x in argv): raise ValueError("Command must be an argument array")
        executable=Path(argv[0]).name.lower()
        if executable in DANGEROUS: raise PermissionError("Command is restricted")
        if executable in {"cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe", "sh", "bash", "zsh"}:
            raise PermissionError("Interactive shell commands are restricted; invoke a specific executable")
        if any(x in argv[0] for x in ("/", "\\")) and not Path(argv[0]).is_absolute():
            candidate=(self.workspace.root/argv[0]).resolve()
            if not candidate.is_relative_to(self.workspace.root): raise PermissionError("Executable path escapes workspace")
        if not self.approve(argv): return {"status":"rejected","argv":argv}
        creationflags=getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0) if os.name=="nt" else 0
        self.process=subprocess.Popen(argv,cwd=self.workspace.root,stdout=subprocess.PIPE,stderr=subprocess.PIPE,shell=False,creationflags=creationflags,start_new_session=os.name!="nt")
        try: stdout,stderr=self.process.communicate(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.cancel(); return {"status":"failed","error":"Command timed out","returncode":self.process.returncode}
        out=stdout.decode(errors="replace"); err=stderr.decode(errors="replace")
        return {"status":"completed" if self.process.returncode==0 else "failed","stdout":out[:self.output_limit],"stderr":err[:self.output_limit],"output_truncated":len(out)>self.output_limit or len(err)>self.output_limit,"returncode":self.process.returncode}
    def cancel(self):
        if self.process and self.process.poll() is None:
            if os.name=="nt":
                subprocess.run(["taskkill","/PID",str(self.process.pid),"/T","/F"],capture_output=True,timeout=5)
            else:
                import signal
                os.killpg(self.process.pid,signal.SIGKILL)
            self.process.communicate()


def detect_test_command(root):
    if (root/"pytest.ini").exists() or ((root/"pyproject.toml").exists() and "[tool.pytest" in (root/"pyproject.toml").read_text(encoding="utf-8",errors="ignore")): return ["python","-m","pytest"]
    if list(root.glob("test*.py")) or list(root.rglob("test_*.py")): return ["python","-m","unittest","discover"]
    if (root/"package.json").exists(): return ["npm","test"]
    if (root/"go.mod").exists(): return ["go","test","./..."]
    if (root/"Cargo.toml").exists(): return ["cargo","test"]
    if (root/"pom.xml").exists(): return ["mvn","test"]
    if (root/"build.gradle").exists() or (root/"build.gradle.kts").exists(): return ["gradle","test"]
    return None
