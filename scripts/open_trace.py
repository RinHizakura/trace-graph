#!/usr/bin/env python3
"""Open a trace in Perfetto UI by serving it once over HTTP."""

import argparse
import http.server
import os
import shutil
import socketserver
import threading
import webbrowser

# Perfetto UI's content security policy only allows this local port.
PORT = 9001
UI = "https://ui.perfetto.dev"

# For --host: the policy above stops Perfetto UI from fetching a remote address,
# so this page fetches the trace itself and hands it over with postMessage.
PAGE = b"""<!DOCTYPE html>
<html lang="en">
<meta charset="utf-8">
<title>trace-graph</title>
<button id="open">Open in Perfetto</button>
<p id="status" role="status"></p>
<script>
const UI = "https://ui.perfetto.dev";
const status = document.getElementById("status");
let trace;

async function download() {
  const res = await fetch("/trace");
  if (!res.ok) throw new Error("HTTP " + res.status);
  return res.arrayBuffer();
}

document.getElementById("open").onclick = async () => {
  const ui = window.open(UI);
  if (!ui) {
    status.textContent = "Popup blocked: allow popups for this page and retry.";
    return;
  }
  // Perfetto UI answers PING with PONG once it is ready to take a trace.
  const ready = new Promise((resolve) => {
    const ping = setInterval(() => ui.postMessage("PING", UI), 100);
    window.addEventListener("message", function onPong(e) {
      if (e.source !== ui || e.data !== "PONG") return;
      clearInterval(ping);
      window.removeEventListener("message", onPong);
      resolve();
    });
  });
  status.textContent = "Loading...";
  try {
    trace ??= await download();
  } catch (e) {
    status.textContent = "Could not download the trace (" + e.message +
      "). It is served only once: rerun open_trace.py and reload this page.";
    return;
  }
  await ready;
  ui.postMessage({perfetto: {buffer: trace, title: "trace-graph"}}, UI);
  status.textContent = "Sent. Confirm in the Perfetto tab.";
};
</script>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(PAGE)))
            self.end_headers()
            self.wfile.write(PAGE)
            return
        if self.path != "/trace":
            self.send_error(404)
            return
        with open(self.server.trace, "rb") as f:
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", UI)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.end_headers()
            shutil.copyfileobj(f, self.wfile)
        self.server.shutdown()


class Server(socketserver.ThreadingTCPServer):
    """Threaded, as browsers open idle connections that would block one thread.

    Not http.server's class: its reverse DNS lookup can stall startup.
    """

    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", nargs="?", default="trace.pftrace")
    parser.add_argument(
        "--host",
        help="IP of this machine to serve on, for a browser elsewhere; anyone who "
        "can reach it can download the trace (default: 127.0.0.1 only)",
    )
    args = parser.parse_args()
    if not os.path.isfile(args.trace):
        exit(f"Error: {args.trace} not found")

    host = args.host or "127.0.0.1"
    try:
        server = Server((host, PORT), Handler)
    except OSError as e:
        exit(f"Error: cannot listen on {host}:{PORT}: {e}")
    with server:
        server.trace = args.trace
        url = f"{UI}/#!/?url=http://127.0.0.1:{PORT}/trace"
        if args.host:
            shown = "<IP of this machine>" if host == "0.0.0.0" else host
            print(f"Visit: http://{shown}:{PORT}/", flush=True)
        elif "SSH_CONNECTION" in os.environ:
            print("Remote session: on your own machine, run")
            print(f"  ssh -L {PORT}:127.0.0.1:{PORT} <this host>")
            print(f"and visit: {url}")
            print("or, on a trusted network, rerun with --host <IP of this machine>", flush=True)
        else:
            print(f"If no browser opens, visit: {url}", flush=True)
            # Finding the browser can take many seconds; serve meanwhile.
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
