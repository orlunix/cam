package com.cam.app;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.lang.reflect.Method;
import org.json.JSONObject;

/** Real static bytes and real Mobile Hub version loading; no SSH connections. */
public final class TestCamcArtifact {
    private static void check(boolean value) {
        if (!value) throw new AssertionError("camc artifact contract failed");
    }
    private static void rejects(byte[] binary, byte[] metadata) {
        try {
            CamcArtifact.inspect(binary, metadata);
            throw new AssertionError("invalid native metadata accepted");
        } catch (IllegalArgumentException expected) {
            check(expected.getMessage().contains("metadata"));
        }
    }
    private static String hubVersion(Path root, byte[] binary, byte[] metadata) throws Exception {
        Path assets = root.resolve("assets/camc");
        Files.createDirectories(assets);
        Files.write(assets.resolve("camc"), binary);
        if (metadata != null) Files.write(assets.resolve("camc.json"), metadata);
        MobileEmbeddedHub hub = new MobileEmbeddedHub(new android.content.Context(root.toFile()));
        Method version = MobileEmbeddedHub.class.getDeclaredMethod("bundledCamcVersion");
        version.setAccessible(true);
        return (String) version.invoke(hub);
    }
    public static void main(String[] args) throws Exception {
        byte[] binary = Files.readAllBytes(Path.of(args[0]));
        byte[] metadata = Files.readAllBytes(Path.of(args[1]));
        Path root = Path.of(args[2]);
        CamcArtifact nativeArtifact = CamcArtifact.inspect(binary, metadata);
        check(nativeArtifact.engine.equals("rust"));
        check(nativeArtifact.probeCommand().equals("uname -m"));
        check(nativeArtifact.matchesHost(nativeArtifact.arch + "\n"));
        check(!nativeArtifact.matchesHost("unknown"));
        rejects(binary, null);
        rejects(binary, "{".getBytes(StandardCharsets.UTF_8));
        for (String key : new String[] {"format", "engine", "version", "target", "size", "sha256"}) {
            JSONObject bad = new JSONObject(new String(metadata, StandardCharsets.UTF_8));
            bad.put(key, key.equals("size") ? 1 : "invalid");
            rejects(binary, bad.toString().getBytes(StandardCharsets.UTF_8));
        }
        for (String key : new String[] {"format", "size"}) {
            JSONObject bad = new JSONObject(new String(metadata, StandardCharsets.UTF_8));
            bad.put(key, key.equals("format") ? 1.5 : binary.length + 0.5);
            rejects(binary, bad.toString().getBytes(StandardCharsets.UTF_8));
        }
        JSONObject wrongCpu = new JSONObject(new String(metadata, StandardCharsets.UTF_8));
        wrongCpu.put("target", nativeArtifact.arch.equals("aarch64")
            ? "x86_64-unknown-linux-musl" : "aarch64-unknown-linux-musl");
        rejects(binary, wrongCpu.toString().getBytes(StandardCharsets.UTF_8));
        byte[] legacy = "#!/usr/bin/env python3\n__version__ = \"1.2.3\"\n".getBytes(StandardCharsets.UTF_8);
        CamcArtifact python = CamcArtifact.inspect(legacy, null);
        check(python.engine.equals("python") && python.version.equals("1.2.3"));
        check(python.probeCommand().equals("command -v python3"));
        check(nativeArtifact.version.equals(hubVersion(root.resolve("native"), binary, metadata)));
        Path invalid = root.resolve("invalid");
        check(hubVersion(invalid, binary, null) == null);
        // Invalid native releases must fail before SSH. Null credentials make
        // an accidental transport call fail the test rather than reach a host.
        MobileEmbeddedHub rejected = new MobileEmbeddedHub(new android.content.Context(invalid.toFile()));
        Method deploy = MobileEmbeddedHub.class.getDeclaredMethod("deployBundledCamcForSync",
            MobileSshAuth.Options.class, String.class);
        deploy.setAccessible(true);
        JSONObject failed = (JSONObject) deploy.invoke(rejected, null, null);
        check(!failed.getBoolean("ok") && failed.getString("error").equals("bundled_camc_invalid"));
        check("1.2.3".equals(hubVersion(root.resolve("legacy"), legacy, null)));
        System.out.println("PASS: Mobile artifact validation, prerequiprovider/CPU policy, 3 real Hub version cases and deploy-before-SSH guard");
    }
}
