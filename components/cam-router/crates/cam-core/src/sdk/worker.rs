//! Native private framed SDK process. Stdout contains protocol frames only;
//! side effects run in bounded native children using structured JSON input.
use super::{invalid, text, Context, Output};
use crate::{paths::CamPaths, Result};
use futures_util::FutureExt;
use serde_json::{json, Value};
use std::{path::PathBuf, sync::Arc};
use tokio::{
    io::BufReader,
    sync::{Mutex, Semaphore},
    task::JoinSet,
};
pub fn context() -> Result<Context> {
    let paths = CamPaths::from_env()?;
    let mut env = crate::runtime::Runtime::inherited();
    env.insert("HOME".into(), paths.home.as_os_str().to_owned());
    let node = env
        .get_str("CAM_SERVER_WORKER_NODE")
        .map(str::to_owned)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| invalid("CAM_SERVER_WORKER_NODE is required"))?;
    let state = env
        .get("CAM_SERVER_WORKER_STATE")
        .map(PathBuf::from)
        .ok_or_else(|| invalid("CAM_SERVER_WORKER_STATE is required"))?;
    let executable = crate::process::current_executable()?;
    Ok(Context {
        paths,
        env,
        executable,
        node,
        state,
    })
}
pub async fn operation() -> Result<()> {
    let ctx = context()?;
    let mut input = BufReader::new(tokio::io::stdin());
    let (message, _) = cam_protocol::read_frame(&mut input)
        .await
        .map_err(|e| invalid(e.to_string()))?;
    let output = match ctx.native_operation(&message).await {
        Ok(output) => output,
        Err(error) => Output::error(1, format!("{error}\n")),
    };
    let mut stdout = tokio::io::stdout();
    cam_protocol::write_frame(
        &mut stdout,
        &serde_json::to_value(output).map_err(|e| invalid(e.to_string()))?,
    )
    .await
    .map_err(|e| invalid(e.to_string()))
}
pub async fn stdio() -> Result<()> {
    use tokio::signal::unix::{signal, SignalKind};
    let mut terminate = signal(SignalKind::terminate()).map_err(|e| invalid(e.to_string()))?;
    let ctx = Arc::new(context()?);
    ctx.connection()?;
    let output = Arc::new(Mutex::new(tokio::io::stdout()));
    cam_protocol::write_frame(
        &mut *output.lock().await,
        &json!({"type":"backend.ready","version":1,"node_id":ctx.node}),
    )
    .await
    .map_err(|e| invalid(e.to_string()))?;
    let slots = Arc::new(Semaphore::new(8));
    let mut tasks = JoinSet::new();
    let mut reader = BufReader::new(tokio::io::stdin());
    loop {
        let message = tokio::select! {
            _=terminate.recv()=>{
                if unsafe{libc::getpgrp()}==std::process::id() as i32 {
                    unsafe{libc::signal(libc::SIGTERM,libc::SIG_IGN);libc::killpg(libc::getpgrp(),libc::SIGTERM);}
                }
                tasks.abort_all();while tasks.join_next().await.is_some(){}return Ok(());
            },
            message=cam_protocol::read_frame(&mut reader)=>match message {Ok((message,_))=>message,Err(_)=>break},
        };
        let permit = slots
            .clone()
            .acquire_owned()
            .await
            .map_err(|_| invalid("SDK capacity closed"))?;
        let ctx = ctx.clone();
        let output = output.clone();
        tasks.spawn(async move {
            let _permit=permit;
            let answer=if message["type"]=="backend.control" {
                match ctx.control(text(&message,"action"),message.get("args").unwrap_or(&Value::Null)).await {Ok(value)=>Ok(value),Err(error)=>Ok(json!({"error":error.to_string()}))}
            }else{ctx.execute(&message).await};
            let value=match answer {
                Ok(answer)=>json!({"type":"backend.result","source_node":message["source"]["node_id"],"request_id":message["message_id"],"message":answer}),
                Err(_)=>json!({"type":"backend.error","source_node":message["source"]["node_id"],"request_id":message["message_id"],"error":"native backend failed"}),
            };
            let _=cam_protocol::write_frame(&mut *output.lock().await,&value).await;
        });
        while tasks.join_next().now_or_never().flatten().is_some() {}
    }
    while tasks.join_next().await.is_some() {}
    Ok(())
}
