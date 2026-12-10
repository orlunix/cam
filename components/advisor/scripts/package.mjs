import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {spawnSync} from 'node:child_process';
import {ROOT,VERSION} from '../lib/config.mjs';
import {list,verify} from '../lib/engines.mjs';
const args=process.argv.slice(2);const option=n=>args[args.indexOf(n)+1];
const node=option('--node'),dest=option('--out');
if(!args.includes('--node')||!args.includes('--out')||!path.isAbsolute(node)||!path.isAbsolute(dest)||fs.existsSync(dest))throw Error('usage: --node /absolute/node --out /absolute/new-release-dir');
const info=spawnSync(node,['-p','JSON.stringify({node:process.versions.node,arch:process.arch,platform:process.platform,glibc:process.report.getReport().header.glibcVersionRuntime})'],{encoding:'utf8',timeout:10000});
if(info.status!==0)throw Error('runtime_cannot_start');const runtime=JSON.parse(info.stdout);
if(runtime.platform!=='linux'||runtime.arch!=='x64')throw Error('first_release_requires_linux_x64');
const versions=spawnSync('readelf',['--version-info',node],{encoding:'utf8',maxBuffer:4*1024*1024});
if(versions.status!==0)throw Error('readelf_required_for_abi_gate');
const greater=(a,b)=>{const x=a.split('.').map(Number),y=b.split('.').map(Number);for(let i=0;i<Math.max(x.length,y.length);i++){if((x[i]||0)!==(y[i]||0))return (x[i]||0)>(y[i]||0);}return false;};
for(const [kind,max] of [['GLIBC','2.28'],['GLIBCXX','3.4.25']])for(const m of versions.stdout.matchAll(new RegExp('Name: '+kind+'_([0-9.]+)','g')))if(greater(m[1],max))throw Error('runtime_exceeds_'+kind+'_baseline');
if(greater('22.19.0',runtime.node))throw Error('runtime_too_old');
const engines=list();if(!engines.length)throw Error('build_engines_first');engines.forEach(e=>{verify(e);if(greater(e.node_min,runtime.node))throw Error('packaged_node_incompatible_with_sdk');});
fs.mkdirSync(dest,{recursive:true,mode:0o755});fs.chmodSync(dest,0o755);
function copy(src,name,mode=0o644){const p=path.join(dest,name);fs.mkdirSync(path.dirname(p),{recursive:true,mode:0o755});fs.copyFileSync(src,p);fs.chmodSync(p,mode);}
for(const folder of ['lib','engines','adapters','skills']) {
  const src=path.join(ROOT,folder);if(!fs.existsSync(src))continue;
  for(const item of fs.readdirSync(src,{recursive:true,withFileTypes:true})){
    if(!item.isFile())continue;const file=path.join(item.parentPath,item.name),name=path.relative(ROOT,file);
    if(name.endsWith('pi-engine-entry.mjs')||!/[.](?:mjs|cjs|json|py|md)$/.test(name))continue;
    copy(file,name);
  }
}
for(const name of ['README.md','DESIGN.md','prompt.md','config.example.json','package.json'])copy(path.join(ROOT,name),name);
// Snapshot CAMC documentation into Advisor's own package; never install into
// or mutate a user's CAMC/vendor-tool skills. Progressive reads, no prompt dump.
const camSkills=path.resolve(ROOT,'../../src/camc_pkg/skills');
for(const item of fs.readdirSync(camSkills,{recursive:true,withFileTypes:true})) {
  if(item.isFile()&&item.name.endsWith('.md')){
    const src=path.join(item.parentPath,item.name);copy(src,'skills/camc/'+path.relative(camSkills,src));
  }
}
const connections=path.resolve(ROOT,'../../.agents/skills/managing-camc-connections');
if(fs.existsSync(connections))for(const item of fs.readdirSync(connections,{recursive:true,withFileTypes:true})){
  if(item.isFile()&&item.name.endsWith('.md')){const src=path.join(item.parentPath,item.name);copy(src,'skills/camc/managing-camc-connections/'+path.relative(connections,src));}
}
copy(path.join(ROOT,'bin/adv'),'bin/adv',0o755);copy(node,'runtime/node',0o755);
copy(path.join(path.dirname(path.dirname(fs.realpathSync(node))),'LICENSE'),'licenses/node.txt');
for(const name of fs.readdirSync(path.join(ROOT,'profiles'))) {
  const profile=path.join(ROOT,'profiles',name),lock=JSON.parse(fs.readFileSync(path.join(profile,'package-lock.json')));
  copy(path.join(profile,'package-lock.json'),'provenance/'+name+'.lock.json');
  for(const pkg of Object.keys(lock.packages).filter(p=>p.startsWith('node_modules/'))) {
    const folder=path.join(profile,pkg);if(!fs.existsSync(folder))continue;
    for(const f of fs.readdirSync(folder))if(/^(?:LICENSE|LICENCE|NOTICE)(?:[.][a-z]+)?$/i.test(f)&&fs.statSync(path.join(folder,f)).isFile())copy(path.join(folder,f),'licenses/'+name+'/'+pkg.slice(13)+'/'+f);
  }
}
const files={};
const digestFile=file=>{const sha=crypto.createHash('sha256'),fd=fs.openSync(file,'r'),buffer=Buffer.alloc(1024*1024);try{let n;while((n=fs.readSync(fd,buffer,0,buffer.length,null)))sha.update(buffer.subarray(0,n));}finally{fs.closeSync(fd);}return sha.digest('hex');};
for(const item of fs.readdirSync(dest,{recursive:true,withFileTypes:true})) {
  const file=path.join(item.parentPath,item.name);if(item.isDirectory()){fs.chmodSync(file,0o755);continue;}if(item.isFile())files[path.relative(dest,file)]=digestFile(file);
}
const manifest={schema:'advisor-release/1',version:VERSION,target:'linux-x64',baseline:{kernel:'4.18',glibc:'2.28',glibcxx:'3.4.25'},node:runtime.node,engines:engines.map(e=>({id:e.id,pi_version:e.pi_version})),files};
fs.writeFileSync(path.join(dest,'release.json'),JSON.stringify(manifest,null,2)+'\n',{mode:0o644});fs.chmodSync(path.join(dest,'release.json'),0o644);
const tests=fs.readdirSync(path.join(ROOT,'test')).filter(n=>n.endsWith('.test.mjs')).map(n=>path.join(ROOT,'test',n));
const gate=spawnSync(path.join(dest,'runtime/node'),['--v8-pool-size=2','--test',...tests],{env:{HOME:process.env.HOME,PATH:'/usr/bin:/bin',LANG:'C.UTF-8',UV_THREADPOOL_SIZE:'2',ADV_TEST_RELEASE:dest,ADV_TEST_CAMC_SDK:process.env.ADV_TEST_CAMC_SDK||path.resolve(ROOT,'../../src')},encoding:'utf8',timeout:180000,maxBuffer:2*1024*1024});
fs.writeFileSync(path.join(dest,'validation.log'),(gate.stdout||'')+(gate.stderr||''),{mode:0o644});fs.chmodSync(path.join(dest,'validation.log'),0o644);
if(gate.status!==0){fs.renameSync(path.join(dest,'release.json'),path.join(dest,'FAILED-release.json'));throw Error('packaged_runtime_tests_failed: '+path.join(dest,'validation.log'));}
manifest.validated=true;manifest.validation_sha256=digestFile(path.join(dest,'validation.log'));fs.writeFileSync(path.join(dest,'release.json'),JSON.stringify(manifest,null,2)+'\n');
console.log(JSON.stringify({status:'packaged',path:dest,node:runtime.node,engines:manifest.engines,files:Object.keys(files).length}));
