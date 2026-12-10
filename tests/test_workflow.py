import tempfile
import unittest
from pathlib import Path

from kido.tools.workspace import Workspace
from kido.agent.workflow import CommandRunner, TaskStore, DevelopmentWorkflow, detect_test_command
from kido.sessions import SessionStore


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.root=Path(self.temp.name); self.workspace=Workspace(self.root)
    def tearDown(self): self.temp.cleanup()
    def test_command_approval_rejection_and_execution(self):
        rejected=CommandRunner(self.workspace,lambda argv:False)
        self.assertEqual(rejected.run(["python","-c","print('no')"])["status"],"rejected")
        allowed=CommandRunner(self.workspace,lambda argv:True,timeout=5)
        result=allowed.run(["python","-c","print('ok')"])
        self.assertEqual(result["returncode"],0); self.assertIn("ok",result["stdout"])
    def test_dangerous_command_and_timeout(self):
        runner=CommandRunner(self.workspace,lambda argv:True,timeout=.05)
        with self.assertRaises(PermissionError): runner.run(["powershell","-Command","echo bad"])
        self.assertEqual(runner.run(["python","-c","import time;time.sleep(2)"])["status"],"failed")
    def test_task_states_and_session_roundtrip(self):
        store=TaskStore(self.workspace); task=store.plan(["fix issue"])[0]
        store.set(task["id"],"running"); store.set(task["id"],"completed","done","test passed")
        self.assertEqual(store.list()[0]["evidence"],"test passed"); store.db.close()
        sessions=SessionStore(False); sid=sessions.create("smoke"); sessions.save(sid,[{"role":"user","content":"hello"}])
        self.assertEqual(sessions.load(sid)[0]["content"],"hello"); sessions.delete(sid); sessions.close()
    def test_validation_retries_are_bounded(self):
        class FakeRunner:
            def __init__(self): self.calls=0
            def run(self,argv): self.calls+=1; return {"status":"failed","returncode":1,"stderr":"failure"}
            def cancel(self): pass
        tasks=TaskStore(self.workspace); task=tasks.plan(["validate"])[0]; runner=FakeRunner()
        workflow=DevelopmentWorkflow(tasks,runner,retries=1)
        result=workflow.execute_validation(task["id"],["pytest"],correction=lambda evidence:True)
        self.assertEqual(result["status"],"failed"); self.assertEqual(runner.calls,2)
        tasks.db.close()
    def test_framework_detection(self):
        (self.root/"go.mod").write_text("module demo")
        self.assertEqual(detect_test_command(self.root),["go","test","./..."])
    def test_plan_dependency_order_and_resume(self):
        tasks=TaskStore(self.workspace); plan=tasks.plan(["first","second"])
        runner=CommandRunner(self.workspace,lambda argv:True,timeout=3)
        workflow=DevelopmentWorkflow(tasks,runner,retries=0)
        results=workflow.run_plan([p["id"] for p in plan],lambda task:True,["python","-c","print('pass')"])
        self.assertEqual([r["status"] for r in results],["completed","completed"])
        self.assertEqual(tasks.events(plan[0]["id"])[-1]["kind"],"completed")
        tasks.db.close()


if __name__=="__main__": unittest.main()
