package com.cam.app;

import org.json.JSONObject;
import org.json.JSONArray;
import java.nio.file.Files;
import java.nio.file.Path;

/** Local-only Node removal through the real Direct Hub, with an offline SSH endpoint. */
public final class TestNodeRemoval {
    private static JSONObject context(String id, String host, String user, int port) throws Exception {
        return new JSONObject().put("id", id).put("name", id).put("path", "/tmp")
            .put("machine", new JSONObject().put("type", "ssh").put("host", host).put("user", user).put("port", port));
    }
    private static JSONObject agent(JSONObject ctx) throws Exception {
        JSONObject m = ctx.getJSONObject("machine");
        return new JSONObject().put("id", "same-id").put("name", ctx.getString("id"))
            .put("context_name", ctx.getString("name")).put("status", "running")
            .put("machine_host", m.getString("host")).put("machine_user", m.getString("user"))
            .put("machine_port", m.getInt("port"));
    }
    private static void check(boolean value, Object detail) {
        if (!value) throw new AssertionError(detail);
    }
    public static void main(String[] args) throws Exception {
        Path root = Files.createTempDirectory("mobile-node-removal-");
        Path store = root.resolve("cam-hub"); Files.createDirectories(store);
        JSONObject one = context("one", "offline.invalid", "owner", 22);
        JSONObject two = context("two", "offline.invalid", "owner", 2222);
        JSONObject three = context("three", "offline.invalid", "another", 22);
        JSONObject four = context("four", "another.invalid", "owner", 22);
        JSONObject five = context("five", "offline.invalid", "owner", 22);
        JSONObject data = new JSONObject().put("contexts", new JSONArray().put(one).put(two).put(three).put(four).put(five))
            .put("agents", new JSONArray().put(agent(one)).put(agent(two)).put(agent(three)).put(agent(four))
                .put(new JSONObject().put("id", "legacy").put("context_name", "one"))
                .put(new JSONObject().put("id", "orphan").put("machine_host", "offline.invalid")
                    .put("machine_user", "owner").put("machine_port", 22)));
        Files.writeString(store.resolve("embedded-hub.json"), data.toString());
        MobileEmbeddedHub hub = new MobileEmbeddedHub(new android.content.Context(root.toFile()));
        check(hub.start().optBoolean("ok"), "Hub start");
        try {
            String auth = "Bearer " + hub.currentToken();
            check(hub.apiRequest("DELETE", "/api/contexts/one/local", "", "").optInt("status") == 401, "authentication");
            check(hub.apiRequest("DELETE", "/api/contexts/missing/local", auth, "").optInt("status") == 404, "unknown node");
            check(hub.apiRequest("DELETE", "/api/contexts/one/unsupported", auth, "").optInt("status") == 404, "unknown subroute");
            JSONObject response = hub.apiRequest("DELETE", "/api/contexts/one/local", auth, "");
            check(response.optInt("status") == 200, response);
            JSONObject result = response.getJSONObject("data");
            check(result.optBoolean("local_only") && result.optInt("agents_removed") == 3, result);
            JSONObject saved = new JSONObject(Files.readString(store.resolve("embedded-hub.json")));
            check(saved.getJSONArray("contexts").length() == 4, saved);
            JSONArray agents = saved.getJSONArray("agents");
            check(agents.length() == 3, saved);
            for (int i = 0; i < agents.length(); i++) {
                JSONObject a = agents.getJSONObject(i);
                check("running".equals(a.optString("status")), a);
                check(!"one".equals(a.optString("name")), a);
            }
            check(hub.apiRequest("DELETE", "/api/contexts/one/local", auth, "").optInt("status") == 404, "repeat remove");
            check(hub.apiRequest("DELETE", "/api/contexts/five/local", auth, "").optInt("status") == 200, "second workspace");
            System.out.println("PASS: Direct Node removal auth, persistence, endpoint isolation and offline success (8 cases)");
        } finally {
            hub.stop();
            try (var paths = Files.walk(root)) {
                paths.sorted(java.util.Comparator.reverseOrder()).forEach(p -> { try { Files.delete(p); } catch (Exception ignored) {} });
            }
        }
        System.exit(0);
    }
}
