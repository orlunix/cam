use std::{env, fs, path::PathBuf};

fn main() {
    let directory = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").unwrap())
        .join("../../../../src/cam/adapters/configs");
    println!("cargo:rerun-if-changed={}", directory.display());
    let mut files = fs::read_dir(&directory)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().and_then(|s| s.to_str()) == Some("toml"))
        .collect::<Vec<_>>();
    files.sort();
    let mut generated = String::from("pub const ADAPTER_ASSETS: &[(&str,&str)] = &[\n");
    for file in files {
        println!("cargo:rerun-if-changed={}", file.display());
        generated.push_str(&format!(
            "({:?},include_str!({:?})),\n",
            file.file_name().unwrap().to_str().unwrap(),
            file.canonicalize().unwrap().to_str().unwrap()
        ));
    }
    generated.push_str("];\n");
    fs::write(
        PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("adapter_assets.rs"),
        generated,
    )
    .unwrap();

    let skills = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").unwrap())
        .join("../../../../src/camc_pkg/skills");
    println!("cargo:rerun-if-changed={}", skills.display());
    let mut entries = fs::read_dir(&skills)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.is_dir())
        .collect::<Vec<_>>();
    entries.sort();
    let mut generated = String::from("pub const SKILL_ASSETS: &[(&str,&[(&str,&str)])] = &[\n");
    for skill in entries {
        let mut files = Vec::new();
        skill_files(&skill, &mut files);
        files.sort();
        if files.is_empty() {
            continue;
        }
        generated.push_str(&format!(
            "({:?}, &[\n",
            skill.file_name().unwrap().to_str().unwrap()
        ));
        for path in files {
            println!("cargo:rerun-if-changed={}", path.display());
            generated.push_str(&format!(
                "({:?},include_str!({:?})),\n",
                path.strip_prefix(&skill).unwrap().to_str().unwrap(),
                path.canonicalize().unwrap().to_str().unwrap()
            ));
        }
        generated.push_str("]),\n");
    }
    generated.push_str("];\n");
    fs::write(
        PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("skill_assets.rs"),
        generated,
    )
    .unwrap();
}

fn skill_files(root: &std::path::Path, result: &mut Vec<PathBuf>) {
    for entry in fs::read_dir(root).unwrap() {
        let entry = entry.unwrap();
        if entry.file_type().unwrap().is_dir() {
            skill_files(&entry.path(), result);
        } else if entry.path().is_file() && fs::read_to_string(entry.path()).is_ok() {
            result.push(entry.path());
        }
    }
}
