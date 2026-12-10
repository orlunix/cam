// Shared by CLI and client transports. No Hub implementation, shell or registry reads.
import fs from 'node:fs';
import path from 'node:path';
import {spawn} from 'node:child_process';
import {ROOT} from './config.mjs';
import {read,fail} from './io.mjs';

const commands=new Set(['version','list','status','capture','run','reboot','stop','kill','rm','send','key']);
const reads=new Set(['version','list','status','capture']);
export const toolDefinitions=[
  {name:'camc',description:'Query or operate CAM agents using CAMC argv, never shell code. Discover exact Node:ID before operating; verify after changes. Change agents only when the user asks for that action. For an agent-scoped conversation, target operations are restricted to that agent.',parameters:{type:'object',properties:{command:{type:'string',enum:[...commands]},args:{type:'array',items:{type:'string'}}},required:['command','args'],additionalProperties:false}},
  {name:'skill',description:'Read a CAM skill/reference on demand. path="" lists names. Files are paginated: continue at next_offset when present. Read managing-camc first, then relevant messaging, diagnosis, connections, TUI or reboot references. No path outside the skill root.',parameters:{type:'object',properties:{path:{type:'string'},offset:{type:'integer',minimum:0},limit:{type:'integer',minimum:1,maximum:16384}},required:['path'],additionalProperties:false}},
];
export function skillsRoot(cfg) {
  const packaged=path.join(ROOT,'skills','camc');
  return cfg.assistant?.skills_root||(fs.existsSync(packaged)?packaged:path.resolve(ROOT,'../../src/camc_pkg/skills'));
}
export function skill(cfg,name='',offset=0,limit=8192) {
  const root=fs.realpathSync(skillsRoot(cfg));
  if(!name)return fs.readdirSync(root,{withFileTypes:true}).filter(d=>d.isDirectory()&&fs.existsSync(path.join(root,d.name,'SKILL.md'))).map(d=>d.name).sort().join('\n');
  if(typeof name!=='string'||name.includes('\0')||path.isAbsolute(name)||name.split(/[\\/]/).some(p=>p==='..'||p===''))fail('invalid_skill_path');
  const file=fs.realpathSync(path.join(root,name));
  if(!file.startsWith(root+path.sep)||!file.endsWith('.md'))fail('invalid_skill_path');
  if(!Number.isInteger(offset)||offset<0||offset>131072||!Number.isInteger(limit)||limit<1||limit>16384)fail('invalid_skill_page');
  const fd=fs.openSync(file,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW|fs.constants.O_NONBLOCK);
  try {
    const s=fs.fstatSync(fd);
    if(!s.isFile()||s.size>131072||s.mode&0o002||(s.uid!==process.getuid()&&s.mode&0o020))fail('unsafe_skill_file');
    const b=Buffer.alloc(Math.min(limit,Math.max(0,s.size-offset))),n=fs.readSync(fd,b,0,b.length,offset);
    return {path:name,text:b.subarray(0,n).toString(),next_offset:offset+n<s.size?offset+n:null,total_bytes:s.size};
  }finally{fs.closeSync(fd);}
}
function checkedArgs(scope,command,args,allow) {
  if(!commands.has(command)||!Array.isArray(args)||args.length>80||args.some(x=>typeof x!=='string'||x.length>16384||x.includes('\0')))fail('invalid_camc_request');
  if(!reads.has(command)&&!allow)fail('changes_require_user_permission');
  if(['version','list','status','capture'].includes(command)) {
    // A nominally read-only verb must not carry repair/import/other write flags.
    const flags=command==='list'?new Set(['--all','--json']):command==='capture'?new Set(['--lines','--json']):new Set(['--json']);
    for(let i=0;i<args.length;i++) {
      if(args[i]==='--lines'){if(!/^\d+$/.test(args[++i]||'')||Number(args[i])>200)fail('invalid_capture_limit');}
      else if(args[i].startsWith('-')&&!flags.has(args[i]))fail('unsupported_read_option');
    }
  }
  if(scope.kind==='agent') {
    if(command==='run')fail('outside_agent_scope');
    if(!['version','list'].includes(command)) {
      if(args[0]!==scope.node+':'+scope.agent_id)fail('outside_agent_scope');
    }
  }
  return args;
}
export async function callCamc(cfg,scope,input,allow,{signal}={}) {
  if(!input||Object.keys(input).some(k=>!['command','args'].includes(k)))fail('invalid_camc_request');
  const args=checkedArgs(scope,input.command,input.args,allow);
  const argv=cfg.assistant?.camc_argv||[path.join(cfg.home,'.cam','camc')];
  return new Promise((resolve,reject)=>{
    if(signal?.aborted)return reject(new Error('cancelled'));
    // Inherit the existing CAMC routing context, including launcher TLS config.
    // CAMC owns routing, identity, disambiguation and LSF policy.
    const child=spawn(argv[0],[...argv.slice(1),input.command,...args],{env:{...process.env,HOME:cfg.home},stdio:['ignore','pipe','pipe']});
    let stdout='',stderr='',bytes=0,truncated=false,expired=false;
    const halt=()=>child.kill('SIGTERM');
    const timer=setTimeout(()=>{expired=true;halt();},12000);
    const force=setTimeout(()=>child.kill('SIGKILL'),14000);
    signal?.addEventListener('abort',halt,{once:true});
    const collect=key=>b=>{const room=24576-bytes;if(room>0){const text=b.subarray(0,room).toString();if(key==='stdout')stdout+=text;else stderr+=text;bytes+=Math.min(b.length,room);}if(b.length>room)truncated=true;};
    child.stdout.on('data',collect('stdout'));child.stderr.on('data',collect('stderr'));
    child.on('error',()=>{cleanup();reject(new Error('camc_unavailable'));});
    function cleanup(){clearTimeout(timer);clearTimeout(force);signal?.removeEventListener('abort',halt);}
    child.on('close',code=>{cleanup();resolve({command:input.command,exit_code:code,stdout,stderr,truncated,outcome:expired||signal?.aborted?'unknown':code===0?'returned':'failed',note:reads.has(input.command)?'Observation only.':'A return code is not proof that startup/input/task completion succeeded. Verify; do not automatically resend an unknown outcome.'});});
  });
}
