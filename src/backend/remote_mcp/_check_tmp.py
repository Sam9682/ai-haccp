from remote_mcp import metrics as m
m.set_known_tools(["a"]); m.observe_request("a", "ok", 0.3); m.observe_request("bob@x", "zzz", 1)
m.record_export("csv", "x"); m.set_open_incidents(3)
print(m.check_metrics_auth("Bearer s", "s"), m.check_metrics_auth("Bearer t", "s"), m.check_metrics_auth(None, ""))
t = m.render_metrics()[0].decode()
for l in t.splitlines():
    if l.startswith("haccp") and "bucket" not in l:
        print(l)
print('le="0.5"' in t, "bob" in t)
