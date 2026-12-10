use cam_core::process;
use std::{fs, path::Path, time::Duration};

#[tokio::test]
async fn canceling_a_preflight_process_kills_and_reaps_before_returning() {
    let directory = std::env::temp_dir().join(format!("cam-cancel-{}", uuid::Uuid::new_v4()));
    fs::create_dir(&directory).unwrap();
    let pidfile = directory.join("pid");
    let body = format!(
        "echo $$ > {}; exec /bin/sleep 30",
        shell_words::quote(&pidfile.to_string_lossy())
    );
    let (sender, receiver) = tokio::sync::watch::channel(false);
    let task = tokio::spawn(process::with_cancellation(receiver, async move {
        process::run(
            Path::new("/bin/sh"),
            &["-c".into(), body.into()],
            Duration::from_secs(30),
        )
        .await
    }));
    for _ in 0..200 {
        if pidfile.exists() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let pid = fs::read_to_string(&pidfile)
        .unwrap()
        .trim()
        .parse::<i32>()
        .unwrap();
    sender.send(true).unwrap();
    let error = task
        .await
        .unwrap()
        .err()
        .expect("canceled preflight must fail");
    assert!(error.to_string().contains("cancelled"));
    assert!(!Path::new(&format!("/proc/{pid}")).exists());
    fs::remove_dir_all(directory).unwrap();
}
