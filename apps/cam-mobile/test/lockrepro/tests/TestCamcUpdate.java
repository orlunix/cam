package com.cam.app;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.lang.reflect.Method;
import java.util.concurrent.TimeUnit;

/** Real Mobile decisions and real shared installer; no Android/SSH/user Home. */
public final class TestCamcUpdate {
    private static void check(boolean value, String message) {
        if (!value) throw new AssertionError(message);
    }
    private static byte[] cli(String version) {
        return ("#!/bin/sh\nprintf 'camc v" + version + "\\n'\n").getBytes(StandardCharsets.UTF_8);
    }
    private static String run(Path home, String command, int expected) throws Exception {
        ProcessBuilder pb = new ProcessBuilder("/bin/sh", "-c", command).redirectErrorStream(true);
        pb.environment().put("HOME", home.toString());
        Process p = pb.start();
        check(p.waitFor(10, TimeUnit.SECONDS), "installer timeout");
        String output = new String(p.getInputStream().readAllBytes(), StandardCharsets.UTF_8);
        check(expected == 0 ? p.exitValue() == 0 : p.exitValue() != 0, output);
        return output;
    }
    public static void main(String[] args) throws Exception {
        byte[] guard = Files.readAllBytes(Path.of(args[0]));
        Path root = Path.of(args[1]);
        Method missing = MobileEmbeddedHub.class.getDeclaredMethod("isCamcMissing", MobileSshExec.Result.class);
        missing.setAccessible(true);
        MobileSshExec.Result r = new MobileSshExec.Result(); r.error = "remote_nonzero";
        check(!(Boolean) missing.invoke(null, r), "exec failure is not file absence");
        r.ok = true; r.stdout = CamcArtifact.MISSING + "\n";
        check((Boolean) missing.invoke(null, r), "explicit absence marker");
        Method version = MobileEmbeddedHub.class.getDeclaredMethod("parseRemoteVersion", String.class);
        version.setAccessible(true);
        for (String bad : new String[] {"", "Python 3.12.2", "1.2.228", CamcArtifact.MISSING,
                "camc v1.2.228\ncamc v1.2.194"}) {
            check(version.invoke(null, bad) == null, "untrusted version accepted: " + bad);
        }
        int[] parsed = (int[]) version.invoke(null, "banner 3.6.0\ncamc v1.2.228 (fixture)\n");
        check(parsed != null && parsed[2] == 228, "parse actual camc version line");
        int count = 8;
        for (String before : new String[] {"missing", "1.2.190", "1.2.194", "1.2.228", "1.2.244", "broken"}) {
            Path home = root.resolve(before); Files.createDirectories(home.resolve(".cam"));
            Path target = home.resolve(".cam/camc");
            if (!before.equals("missing")) {
                Files.write(target, before.equals("broken") ? "#!/bin/sh\nexit 1\n".getBytes(StandardCharsets.UTF_8) : cli(before));
                target.toFile().setExecutable(true, true);
            }
            String relative = ".cam/camc-update-mobile-fixture.tmp";
            Files.write(home.resolve(relative), cli("1.2.194"));
            String command = CamcArtifact.installCommand(guard, "1.2.194", relative, cli("1.2.194"));
            check(!command.contains("\n"), "csh login command must be one line");
            run(home, command, before.equals("broken") ? 1 : 0);
            if (!before.equals("broken")) {
                String expected = (before.equals("1.2.228") || before.equals("1.2.244")) ? before : "1.2.194";
                check(run(home, "\"$HOME/.cam/camc\" version", 0).contains(expected), "version changed incorrectly");
            } else check(Files.readString(target).contains("exit 1"), "broken existing CLI overwritten");
            check(!Files.exists(home.resolve(relative)), "staging file leaked");
            count++;
        }
        System.out.println("PASS: " + count + " Mobile version/absence and real guarded installation cases");
    }
}
