//! Linux CA files and OpenSSL-style hashed CA directories, without libssl.
//! Missing roots leave HTTPS verification unable to trust a server; they do
//! not prevent plain HTTP or the loopback health endpoint from working.
use std::{
    collections::BTreeSet,
    fs,
    io::BufReader,
    path::{Path, PathBuf},
};

fn read(path: &Path, roots: &mut BTreeSet<Vec<u8>>) {
    if let Ok(file) = fs::File::open(path) {
        if let Ok(certs) = rustls_pemfile::certs(&mut BufReader::new(file)) {
            roots.extend(certs);
        }
    }
}
pub(crate) fn roots() -> Vec<reqwest::Certificate> {
    let locations = openssl_probe::probe();
    // Explicit values remain authoritative, including missing/empty paths.
    let file = std::env::var_os("SSL_CERT_FILE")
        .map(PathBuf::from)
        .or(locations.cert_file);
    let directories = std::env::var_os("SSL_CERT_DIR")
        .map(|v| std::env::split_paths(&v).collect::<Vec<_>>())
        .unwrap_or_else(|| locations.cert_dir.into_iter().collect());
    let mut roots = BTreeSet::new();
    if let Some(file) = file {
        read(&file, &mut roots);
    }
    for directory in directories
        .into_iter()
        .filter(|p| !p.as_os_str().is_empty())
    {
        if let Ok(entries) = fs::read_dir(directory) {
            for entry in entries.flatten() {
                let name = entry.file_name();
                let name = name.to_string_lossy();
                if let Some((hash, suffix)) = name.split_once('.') {
                    if hash.len() == 8
                        && hash.bytes().all(|b| b.is_ascii_hexdigit())
                        && !suffix.is_empty()
                        && suffix.bytes().all(|b| b.is_ascii_digit())
                    {
                        read(&entry.path(), &mut roots);
                    }
                }
            }
        }
    }
    let mut validated = rustls::RootCertStore::empty();
    roots
        .into_iter()
        .filter(|der| validated.add(&rustls::Certificate(der.clone())).is_ok())
        .filter_map(|der| reqwest::Certificate::from_der(&der).ok())
        .collect()
}
