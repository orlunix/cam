package com.cam.app;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.json.JSONObject;

/** Public release metadata, validated against the bundled Linux ELF bytes. */
final class CamcArtifact {
    static final String MISSING = "__CAMC_MISSING__";
    static String quote(String value) { return "'" + value.replace("'", "'\\''") + "'"; }
    static String versionProbe() {
        return "/bin/sh -c " + quote("if [ ! -e \"$HOME/.cam/camc\" ] && [ ! -L \"$HOME/.cam/camc\" ]; then printf '%s\\n' "
            + MISSING + "; else \"$HOME/.cam/camc\" version; fi");
    }
    static String installCommand(byte[] script, String version, String relative, byte[] content) throws Exception {
        if (script == null || script.length == 0) throw new IllegalArgumentException("camc update guard missing from APK");
        StringBuilder hash = new StringBuilder();
        for (byte b : MessageDigest.getInstance("SHA-256").digest(content)) hash.append(String.format("%02x", b & 255));
        String encoded = android.util.Base64.encodeToString(script, android.util.Base64.NO_WRAP);
        return "/bin/sh -c " + quote("printf %s \"$1\" | base64 -d | /bin/sh -s -- \"$2\" \"$3\" \"$4\" \"$5\"")
            + " camc-update " + quote(encoded) + " " + quote(version) + " " + quote(relative)
            + " 'mobile' " + quote(hash.toString());
    }
    final String engine;
    final String version;
    final String arch;

    private CamcArtifact(String engine, String version, String arch) {
        this.engine = engine;
        this.version = version;
        this.arch = arch;
    }

    static CamcArtifact inspect(byte[] content, byte[] sidecar) {
        if (content == null || content.length == 0) throw new IllegalArgumentException("bundled camc is empty");
        boolean elf = content.length >= 4 && content[0] == 127 && content[1] == 'E'
            && content[2] == 'L' && content[3] == 'F';
        if (!elf) {
            String head = new String(content, 0, Math.min(content.length, 8192), StandardCharsets.UTF_8);
            Matcher match = Pattern.compile("__version__\\s*=\\s*\"([0-9]+\\.[0-9]+\\.[0-9]+)\"").matcher(head);
            return new CamcArtifact("python", match.find() ? match.group(1) : null, null);
        }
        try {
            if (sidecar == null || sidecar.length > 65536 || content.length < 20
                || content[4] != 2 || content[5] != 1) throw new Exception();
            JSONObject meta = new JSONObject(new String(sidecar, StandardCharsets.UTF_8));
            String version = meta.getString("version"), target = meta.getString("target");
            String arch = target.split("-", 2)[0];
            int machine = "x86_64".equals(arch) ? 62 : "aarch64".equals(arch) ? 183
                : "riscv64gc".equals(arch) ? 243 : -1;
            if (!(meta.get("format") instanceof Number) || ((Number) meta.get("format")).doubleValue() != 1
                || !"rust".equals(meta.getString("engine")) || !version.matches("[0-9]+\\.[0-9]+\\.[0-9]+")
                || machine < 0 || !target.equals(arch + "-unknown-linux-musl")
                || ((content[18] & 255) | ((content[19] & 255) << 8)) != machine
                || !(meta.get("size") instanceof Number) || meta.getLong("size") != content.length
                || ((Number) meta.get("size")).doubleValue() != content.length) throw new Exception();
            StringBuilder sha = new StringBuilder();
            for (byte b : MessageDigest.getInstance("SHA-256").digest(content)) {
                sha.append(Character.forDigit((b >>> 4) & 15, 16)).append(Character.forDigit(b & 15, 16));
            }
            if (!sha.toString().equals(meta.getString("sha256"))) throw new Exception();
            return new CamcArtifact("rust", version, arch);
        } catch (Exception e) {
            throw new IllegalArgumentException("native camc needs matching, valid camc.json release metadata");
        }
    }

    String probeCommand() {
        return "rust".equals(engine) ? "uname -m" : "command -v python3";
    }

    boolean matchesHost(String output) {
        String actual = output == null ? "" : output.trim();
        if (actual.equals("amd64")) actual = "x86_64";
        if (actual.equals("arm64")) actual = "aarch64";
        if (actual.equals("riscv64")) actual = "riscv64gc";
        return arch != null && arch.equals(actual);
    }
}
