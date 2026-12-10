package com.cam.app;
import org.json.JSONObject;
import org.json.JSONArray;
import java.nio.file.Files;
import java.nio.file.Path;

/** Real Hub auth/routing/target failure paths; no live agent or SSH touched. */
public final class TestAssistant {
    public static void main(String[] args) throws Exception {
        Path root=Files.createTempDirectory("mobile-assistant-");
        Path store=root.resolve("cam-hub");Files.createDirectories(store);
        JSONObject ctx=new JSONObject().put("id","local").put("name","local").put("machine",new JSONObject().put("type","local"));
        JSONObject data=new JSONObject().put("contexts",new JSONArray().put(ctx)).put("agents",new JSONArray().put(new JSONObject().put("id","abcdef12").put("context_name","local")));
        Files.writeString(store.resolve("embedded-hub.json"),data.toString());
        MobileEmbeddedHub hub=new MobileEmbeddedHub(new android.content.Context(root.toFile()));
        if(!hub.start().optBoolean("ok"))throw new AssertionError("Hub start failed");
        try {
            JSONObject r=hub.apiRequest("POST","/api/assistant","","{}");
            if(r.optInt("status")!=401)throw new AssertionError("Assistant must require bearer authentication");
            String auth="Bearer "+hub.currentToken();
            r=hub.apiRequest("POST","/api/assistant",auth,"{\"context_id\":\"missing\",\"request\":{\"op\":\"open\"}}");
            if(!"assistant_node_required".equals(r.getJSONObject("data").optString("error")))throw new AssertionError(r);
            r=hub.apiRequest("POST","/api/assistant",auth,"{\"agent_id\":\"not-an-agent\",\"request\":{\"op\":\"open\"}}");
            if(!"agent_not_found_or_ambiguous".equals(r.getJSONObject("data").optString("error")))throw new AssertionError(r);
            System.out.println("PASS: Mobile Assistant auth and target routing (3 cases)");
        }finally{hub.stop();try(var paths=Files.walk(root)){paths.sorted(java.util.Comparator.reverseOrder()).forEach(p->{try{Files.delete(p);}catch(Exception ignored){}});}}
        System.exit(0);
    }
}
