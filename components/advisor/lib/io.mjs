import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import {spawn} from 'node:child_process';
export const uid = process.getuid();
export const hash = x => crypto.createHash('sha256').update(typeof x === 'string' || Buffer.isBuffer(x) ? x : JSON.stringify(x)).digest('hex');
export const expand = p => p.startsWith('~/') ? path.join(os.homedir(), p.slice(2)) : p;
export function fail(code) {throw new Error(code);}
export function read(file, limit=131072, owned=true) {
  const fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
  try {
    const s=fs.fstatSync(fd);
    if (!s.isFile() || (owned && s.uid!==uid) || s.mode & 0o022 || s.size>limit) fail('unsafe_file');
    const b=Buffer.alloc(limit+1); let n=0,k;
    while(n<b.length && (k=fs.readSync(fd,b,n,b.length-n,null))) n+=k;
    if(n>limit) fail('file_limit');
    return b.subarray(0,n).toString();
  } finally {fs.closeSync(fd);}
}
export const json = (p,limit,owned) => JSON.parse(read(p,limit,owned));
export function optional(p, fallback={}) {try{return json(p);}catch(e){if(e.code==='ENOENT') return fallback;throw e;}}
export function privateDir(p) {
  fs.mkdirSync(p,{recursive:true,mode:0o700});
  const s=fs.lstatSync(p);
  if(!s.isDirectory() || s.uid!==uid || s.mode&0o077) fail('unsafe_directory');
}
export function save(p,data) {
  const temp=p+'.'+crypto.randomUUID()+'.tmp';
  try {const fd=fs.openSync(temp,'wx',0o600);try{fs.writeFileSync(fd,JSON.stringify(data)+'\n');fs.fsyncSync(fd);}finally{fs.closeSync(fd);}fs.renameSync(temp,p);}
  finally {try{fs.unlinkSync(temp);}catch(e){if(e.code!=='ENOENT')throw e;}}
}
export function identity(pid) {
  if(!Number.isInteger(pid)||pid<2) return null;
  try {
    if(fs.statSync('/proc/'+pid).uid!==uid) return null;
    const fields=fs.readFileSync('/proc/'+pid+'/stat','utf8').split(') ').slice(1).join(') ').split(' ');
    if(fields[0]==='Z') return null;
    return {pid,start:fields[19],args:fs.readFileSync('/proc/'+pid+'/cmdline','utf8').split('\0').filter(Boolean)};
  } catch {return null;}
}
export const matches = s => {const p=identity(s?.pid);return !!(p && p.start===s.start && (!s.token || p.args.includes(s.token)));};
export function lock(file, fn) {
  let fd;
  try {fd=fs.openSync(file,'wx',0o600);}
  catch(e) {
    if(e.code!=='EEXIST')throw e;
    const before=fs.lstatSync(file); if(before.uid!==uid || !before.isFile() || before.mode&0o077) fail('unsafe_lock');
    let owner;try{owner=json(file);}catch {if(Date.now()-before.mtimeMs<30000) fail('busy');}
    if(owner && matches(owner)) fail('busy');
    if(fs.lstatSync(file).ino!==before.ino)fail('busy');
    fs.unlinkSync(file);return lock(file,fn);
  }
  fs.writeFileSync(fd,JSON.stringify(identity(process.pid)));fs.fsyncSync(fd);
  const release=()=>{fs.closeSync(fd);fs.unlinkSync(file);};
  let result;try{result=fn();}catch(e){release();throw e;}
  if(result&&typeof result.then==='function')return result.finally(release);
  release();return result;
}
export function safeEnv(cfg) {
  const env={HOME:cfg.home,TMPDIR:cfg.tmp_dir||os.tmpdir(),PATH:'/usr/bin:/bin',LANG:'C.UTF-8',UV_THREADPOOL_SIZE:'2',OMP_NUM_THREADS:'1',PI_TELEMETRY:'0',PI_OFFLINE:'1'};
  const name=cfg.model?.key_env;if(name && process.env[name])env[name]=process.env[name];return env;
}
export function command(argv,{timeout=10000,env=process.env,input='',limit=131072,cwd,detached=false}={}) {
  return new Promise((resolve,reject)=>{
    if(!Array.isArray(argv)||!argv.length||!path.isAbsolute(argv[0])||argv.some(x=>typeof x!=='string'||x.includes('\0')))return reject(new Error('absolute_argv_required'));
    const child=spawn(argv[0],argv.slice(1),{env,cwd,detached,stdio:['pipe','pipe','ignore']});
    let data=Buffer.alloc(0),error;
    const kill=()=>{try{detached?process.kill(-child.pid,'SIGKILL'):child.kill('SIGKILL');}catch{}};
    const timer=setTimeout(()=>{error=new Error('command_timeout');kill();},timeout);
    child.stdin.on('error',()=>{});child.on('error',e=>{error=new Error(e.code||'spawn_failed');});
    child.stdout.on('data',b=>{if(data.length+b.length>limit){error=new Error('output_limit');kill();}else data=Buffer.concat([data,b]);});
    child.on('close',code=>{clearTimeout(timer);if(error)reject(error);else if(code!==0)reject(new Error('command_failed'));else resolve(data.toString());});
    child.stdin.end(input);
  });
}
