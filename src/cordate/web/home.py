"""Local workbench entry point. Project discovery does not open project databases."""
import asyncio
from contextlib import closing
import errno
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
from pathlib import Path
import socket
import secrets
import threading
import webbrowser
import sys
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from .onboarding import project_list, register_project_actions
from .local_session import is_owner_browser, register_browser_sessions
from .library import register_library
from ..auth import Auth
from ..config.sources import profile_library
from ..errors import ResearchError

STATIC = Path(__file__).with_name("static")


def _is_running_workbench(port):
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as connection:
            connection.request("GET", "/")
            with connection.getresponse() as response:
                if response.status != 200:
                    return False
                service = response.getheader("X-Cordate-Service")
                if service is not None:
                    return service == "workbench"
                # Older standalone workbenches already serving this port have no header.
                if response.headers.get_content_type() != "text/html":
                    return False
                head = response.read(1024)
                return (
                    b'data-node="false"' in head
                    and "<title>Cordate 科研工作台</title>".encode() in head
                )
    except (OSError, HTTPException):
        return False


def run_workbench(port, *, developer=False, open_browser=False):
    import uvicorn
    from ..config.workbench import remember_interpreter
    from ..operator_locale import operator_text

    text = operator_text()
    if not 1 <= port <= 65535:
        raise ResearchError("invalid_port", text("端口应在 1–65535 之间", "The port must be between 1 and 65535."))
    host = "127.0.0.1"
    url = f"http://{host}:{port}/"
    try:
        listener = socket.create_server((host, port))
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        if not developer and _is_running_workbench(port):
            print(text(f"Cordate 工作台已在运行：{url}", f"Cordate Workbench is already running at {url}"))
            return
        raise ResearchError("port_busy", text(f"端口 {port} 已被占用。请用 --port 指定其他端口。",
                                              f"Port {port} is already in use. Choose another port with --port.")) from None

    with listener:
        if not developer:
            remember_interpreter()
        if developer:
            from .developer import provision
            password_file = provision()
            print(text(f"开发者提示词编辑页 {url}developer/  用户名 developer，密码文件 {password_file}",
                       f"Developer prompt editor at {url}developer/ · username developer · password file {password_file}"),
                  file=sys.stderr, flush=True)
        ticket = secrets.token_urlsafe(32) if developer and open_browser else None
        application = create_home_app(port, developer=developer, launch_ticket=ticket)
        config = uvicorn.Config(application, host=host, port=port, access_log=False)
        print(text(f"Cordate 工作台网址：{url}", f"Cordate Workbench is available at {url}"), file=sys.stderr, flush=True)
        server = uvicorn.Server(config)
        if ticket:
            # The listening socket is already ours. The fragment stays in the
            # browser until a same-origin POST consumes it; it never enters HTTP logs.
            threading.Thread(target=webbrowser.open, args=(url + "developer/#login=" + ticket,), daemon=True).start()
        server.run(sockets=[listener])
        if not server.started:
            raise ResearchError("workbench_unavailable", text("工作台未完成启动", "The workbench did not finish starting."))


def landing_page(*, node=False):
    html = (STATIC / "home.html").read_text(encoding="utf-8")
    if node:
        html = html.replace('data-node="false"', 'data-node="true"', 1)
    return HTMLResponse(html, headers={"Cache-Control":"no-store"})


def register_public_info(app):
    @app.get("/maintenance/")
    async def maintenance_page():
        from fastapi.responses import FileResponse
        return FileResponse(STATIC / "maintenance.html")

    @app.get("/api/workbench/maintenance")
    async def maintenance_list():
        import tomllib
        return tomllib.loads((STATIC.parent.parent / "maintenance.toml").read_text(encoding="utf-8"))

    @app.get("/prices/")
    async def prices_page():
        from fastapi.responses import FileResponse
        return FileResponse(STATIC / "prices.html")

    @app.get("/api/workbench/prices")
    async def prices():
        from ..pricing import catalog_at
        catalog = catalog_at()
        if not catalog:
            return {"as_of":None,"sources":{},"models":{}}
        from ..catalog_updates import effort_reference, latest_review
        return {**{key:catalog[key] for key in ("as_of","sources","models")},
                "effective_at":catalog.get("effective_at"), "effort_reference":effort_reference(catalog),
                "last_review":latest_review(catalog)}



def create_home_app(port, *, developer=False, launch_ticket=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    hosts = {f"localhost:{port}", f"127.0.0.1:{port}", f"[::1]:{port}"}
    if port == 80:
        hosts.update({"localhost", "127.0.0.1", "[::1]"})

    @app.middleware("http")
    async def local_only(request: Request, next_handler):
        if (request.headers.get("host","").lower() not in hosts or not request.client
                or request.client.host not in {"localhost","127.0.0.1","::1"}
                or any(key in {"forwarded","via","x-real-ip"} or key.startswith("x-forwarded-") for key in request.headers)):
            return JSONResponse({"error":{"message":"仅本机可访问工作台首页"}},status_code=403)
        if request.url.path.startswith("/api/") and (request.headers.get("sec-fetch-site")=="cross-site" or
                request.headers.get("origin") not in {None,"http://"+request.headers["host"]}):
            return JSONResponse({"error":{"message":"仅接受本机同源请求"}},status_code=403)
        response=await next_handler(request)
        response.headers["Content-Security-Policy"]="default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        response.headers["X-Content-Type-Options"]="nosniff"
        response.headers["Cache-Control"]="no-store"
        return response

    @app.get("/")
    async def home():
        response = landing_page()
        response.headers["X-Cordate-Service"] = "workbench"
        return response

    @app.get("/api/workbench/projects")
    async def available_projects():
        return {"items":await asyncio.to_thread(project_list)}

    # The middleware above verifies direct loopback access on every request.
    authorized_browser = register_browser_sessions(app, port, lambda request: None, is_owner_browser)

    @lru_cache(maxsize=1)
    def operator_auth():
        return Auth(None, profile_library().parent / "workbench")

    @app.exception_handler(ResearchError)
    async def domain_error(request, exc):
        status = {"unauthorized":401, "too_large":413, "version_conflict":409}.get(exc.code, 400)
        return JSONResponse({"error":exc.to_dict()}, status_code=status)

    def library_scope(request):
        if authorized_browser(request):
            return None
        auth = operator_auth()
        bearer = request.headers.get("authorization","")
        if bearer.startswith("Bearer "):
            auth.authenticate(bearer[7:], "operator")
            return None
        raise ResearchError("unauthorized", "请使用本机工作台凭证连接", {"credential_path":str(auth.token_file)})

    register_library(app, library_scope, lambda: None)
    register_project_actions(app, library_scope)
    register_public_info(app)
    if developer:
        from .developer import register_developer
        register_developer(app, port=port, launch_ticket=launch_ticket)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
