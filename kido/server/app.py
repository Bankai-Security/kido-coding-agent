"""``kido serve``: Kido over HTTP for a trusted backend (for example Bankai).

Every route except ``/v1/health`` needs ``Authorization: Bearer <KIDO_SERVICE_TOKEN>``.
Do not expose this service to browsers or the internet; put your own
authenticated API in front of it.
"""

import asyncio
import contextlib
import hmac
import json
import os

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from kido.configuration import build_provider, check_service_config, load_config
from kido.server.runs import RunError, RunManager, TERMINAL, capabilities

MAX_BODY_BYTES = 2_000_000
KEEPALIVE_SECONDS = 15


def _writable(path):
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".kido-write-test")
        with open(probe, "w", encoding="utf-8") as stream:
            stream.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def prepare_runtime():
    """Make sure state and temp directories exist and are writable. A mounted volume (Railway, Kubernetes)
    hides directories created at build time and may be owned by root; fall back rather than fail every run."""
    import tempfile
    state = os.getenv("KIDO_STATE_DIR")
    if state and not _writable(state):
        fallback = os.path.join(tempfile.gettempdir(), "kido-state")
        print(f"kido serve: WARNING {state} is not writable by this user; using {fallback}. Finished results will "
              "not survive a restart. On Railway, set RAILWAY_RUN_UID=0 or remove the volume.", flush=True)
        os.environ["KIDO_STATE_DIR"] = fallback
        state = fallback
    temp = os.getenv("TMPDIR")
    if temp and not _writable(temp):
        fallback = os.path.join(state or "/tmp", "tmp")
        os.environ["TMPDIR"] = fallback if _writable(fallback) else "/tmp"
        print(f"kido serve: WARNING TMPDIR {temp} is not writable; using {os.environ['TMPDIR']}", flush=True)
    tempfile.tempdir = None  # re-read TMPDIR


def default_provider_factory(model=None):
    return build_provider(load_config(None, trust_workspace=False), model)


def create_app(token, provider_factory=None, **manager_options):
    if not token or len(token) < 16:
        raise ValueError("A service token of at least 16 characters is required")
    manager = RunManager(provider_factory or default_provider_factory, **manager_options)
    expected = f"Bearer {token}".encode()

    def authorized(request):
        return hmac.compare_digest(request.headers.get("authorization", "").encode(), expected)

    def guarded(handler):
        async def wrapper(request):
            if not authorized(request):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            try:
                return await handler(request)
            except RunError as error:
                return JSONResponse({"error": str(error)}, status_code=error.status)
        return wrapper

    async def read_json(request):
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            raise RunError(413, "Request body too large")
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            raise RunError(400, "Body must be JSON")
        if not isinstance(data, dict):
            raise RunError(400, "Body must be a JSON object")
        return data

    async def health(request):
        return JSONResponse({"ok": True, "active_runs": manager.active_count()})

    async def get_capabilities(request):
        # Asking the container engine can block for seconds.
        return JSONResponse(await asyncio.to_thread(capabilities))

    async def create_run(request):
        run = manager.start(await read_json(request))
        return JSONResponse(run.summary(), status_code=202)

    async def get_run(request):
        return JSONResponse(manager.get(request.path_params["run_id"]).summary())

    async def get_result(request):
        run = manager.get(request.path_params["run_id"])
        if run.mode != "interactive" and run.status not in TERMINAL:
            return JSONResponse({"status": run.status}, status_code=202)
        result = run.result.to_dict() if run.result else None
        return JSONResponse({"status": run.status, "head_sha": run.head_sha, "result": result,
                             "changed_files": manager.changes(run.id)})

    async def post_message(request):
        data = await read_json(request)
        manager.send_message(request.path_params["run_id"], data.get("message"))
        return JSONResponse({"accepted": True}, status_code=202)

    async def post_approval(request):
        data = await read_json(request)
        manager.approve(request.path_params["run_id"], data.get("change_id"), data.get("decision"))
        return JSONResponse({"accepted": True})

    async def resume_run(request):
        data = await read_json(request)
        repo = data.get("repo") if isinstance(data.get("repo"), dict) else {}
        return JSONResponse(manager.resume(request.path_params["run_id"], token=repo.get("token")).summary(), status_code=202)

    async def cancel_run(request):
        return JSONResponse(manager.cancel(request.path_params["run_id"]).summary())

    async def stream_events(request: Request):
        run = manager.get(request.path_params["run_id"])
        start = request.headers.get("last-event-id") or request.query_params.get("after") or "0"
        try:
            index = int(start) + (1 if request.headers.get("last-event-id") else 0)
        except ValueError:
            raise RunError(400, "Invalid event cursor")

        async def generate():
            nonlocal index
            idle = 0.0
            while True:
                if await request.is_disconnected():
                    return
                events = run.events_after(index)
                for item in events:
                    index = item["id"] + 1
                    yield f"id: {item['id']}\nevent: {item['event']}\ndata: {json.dumps(item['data'])}\n\n"
                if events:
                    idle = 0.0
                if run.status in TERMINAL and index >= run.next_event_id:
                    return
                await asyncio.sleep(0.25)
                idle += 0.25
                if idle >= KEEPALIVE_SECONDS:
                    idle = 0.0
                    yield ": keepalive\n\n"

        return StreamingResponse(generate(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    routes = [
        Route("/v1/health", health),
        Route("/v1/capabilities", guarded(get_capabilities)),
        Route("/v1/runs", guarded(create_run), methods=["POST"]),
        Route("/v1/runs/{run_id}", guarded(get_run)),
        Route("/v1/runs/{run_id}/result", guarded(get_result)),
        Route("/v1/runs/{run_id}/events", guarded(stream_events)),
        Route("/v1/runs/{run_id}/messages", guarded(post_message), methods=["POST"]),
        Route("/v1/runs/{run_id}/approvals", guarded(post_approval), methods=["POST"]),
        Route("/v1/runs/{run_id}/cancel", guarded(cancel_run), methods=["POST"]),
        Route("/v1/runs/{run_id}/resume", guarded(resume_run), methods=["POST"]),
    ]
    @contextlib.asynccontextmanager
    async def lifespan(app):
        yield
        manager.shutdown()

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.manager = manager
    return app


def serve(host="127.0.0.1", port=8765):
    try:
        import uvicorn
    except ImportError as error:
        raise SystemExit("kido serve needs the server extra: pip install 'kido-cli[server]'") from error
    token = os.getenv("KIDO_SERVICE_TOKEN")
    if not token:
        raise SystemExit("Set KIDO_SERVICE_TOKEN (at least 16 characters) before running kido serve")
    prepare_runtime()
    config = load_config(None, trust_workspace=False)
    problems = check_service_config(config)
    if problems:
        raise SystemExit("kido serve cannot start:\n- " + "\n- ".join(problems))
    print(f"kido serve: provider={config['provider']} model={config['model']} endpoint={config['endpoint']} "
          f"state={os.getenv('KIDO_STATE_DIR') or '(default)'} max_runs={os.getenv('KIDO_MAX_RUNS', '4')}", flush=True)
    from kido.telemetry import configure_exporter
    if configure_exporter():
        print("kido serve: exporting traces over OTLP", flush=True)
    app = create_app(token, max_active=int(os.getenv("KIDO_MAX_RUNS", "4")))
    recovered = app.state.manager.recover(automatic=os.getenv("KIDO_AUTO_RESUME", "1") != "0")
    if recovered:
        print(f"kido serve: resuming {len(recovered)} interrupted run(s)", flush=True)
    app.state.manager.start_sweeper()
    uvicorn.run(app, host=host, port=port, log_level=os.getenv("KIDO_LOG_LEVEL", "info"))
