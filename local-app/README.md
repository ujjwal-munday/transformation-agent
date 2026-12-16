# Run everything on this computer

Double-click `start-app.cmd`. It starts the renderer, backend and UI, then opens the browser. Close it with Ctrl+C.

The UI must be in `transformation-agent-ui`, inside this project or beside it.

Needs Python 3.13, Node 24 LTS (or 22.22.3+), and Java 8 or newer. The first start downloads packages.

By default templates run in `renderer/`, a small local FreeMarker server that uses the same request format as Sculpt. It is not Sculpt, so
confirm with the real server before relying on a result. To use Sculpt instead, open PowerShell in the project folder:

```powershell
$env:JAVA_RUNTIME_URL='https://YOUR-SCULPT-HOST'
$env:JAVA_RUNTIME_BEARER_TOKEN='YOUR-TOKEN'
.\local-app\start-app.cmd
```

Data goes to `runtime-private/local.sqlite`, never to the organisation database. Logs are in `runtime-private/logs`.

Not for deployment. `renderer/lib` contains Apache FreeMarker 2.3.32 (Apache License 2.0) and Jaxen (BSD style licence).
