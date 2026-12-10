import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {builtinModules} from 'node:module';
import * as esbuild from 'esbuild';
import semver from 'semver';
const root=path.resolve(import.meta.dirname,'..');
fs.mkdirSync(path.join(root,'engines'),{recursive:true});
const built=[];
for(const name of fs.readdirSync(path.join(root,'profiles')).sort()) {
  const profile=path.join(root,'profiles',name),spec=JSON.parse(fs.readFileSync(path.join(profile,'package.json')));
  const entries=Object.entries(spec.dependencies);const core=entries.find(([p])=>p.endsWith('/pi-agent-core')),ai=entries.find(([p])=>p.endsWith('/pi-ai'));
  if(!core||!ai||core[1]!==ai[1]||!/^\d+\.\d+\.\d+$/.test(core[1]))throw Error('exact_matching_pi_versions_required');
  let nodeMin='22.19.0';
  for(const [pkg,version] of [core,ai]){const info=JSON.parse(fs.readFileSync(path.join(profile,'node_modules',pkg,'package.json')));if(info.version!==version)throw Error('installed_pi_version_mismatch');const required=info.engines?.node||'>=22.19.0';if(!semver.satisfies(process.versions.node,required))throw Error('build_node_incompatible_with_sdk');const min=semver.minVersion(required);if(min&&semver.gt(min,nodeMin))nodeMin=min.version;}
  const aliases={'advisor-pi-agent':path.join(profile,'node_modules',core[0],'dist/agent.js')};
  for(const [key,file] of Object.entries({completions:'openai-completions',responses:'openai-responses',anthropic:'anthropic-messages'}))aliases['advisor-pi-'+key]=path.join(profile,'node_modules',ai[0],'dist/api',file+'.js');
  const legacy=core[0].startsWith('@mariozechner/');
  const legacyRoot=path.join(profile,'node_modules',ai[0],'dist');
  const legacyExports={completions:['openai-completions','streamSimpleOpenAICompletions'],responses:['openai-responses','streamSimpleOpenAIResponses'],anthropic:['anthropic','streamSimpleAnthropic']};
  const result=await esbuild.build({entryPoints:[path.join(root,'lib/pi-engine-entry.mjs')],bundle:true,platform:'node',format:'cjs',target:'node22',write:false,minify:true,metafile:true,define:{__PI_VERSION__:JSON.stringify(core[1])},plugins:[{name:'pi-version',setup(b){
    b.onResolve({filter:/^advisor-pi-/},a=>legacy&&a.path!=='advisor-pi-agent'?{path:a.path,namespace:'legacy-provider'}:{path:aliases[a.path]});
    b.onLoad({filter:/.*/,namespace:'legacy-provider'},a=>{
      const [file,fn]=legacyExports[a.path.replace('advisor-pi-','')];
      return {contents:'export {'+fn+' as streamSimple} from '+JSON.stringify(path.join(legacyRoot,'providers',file+'.js'))+';',resolveDir:profile};
    });
    if(legacy){
      b.onResolve({filter:/^@mariozechner\/pi-ai$/},()=>({path:'legacy-ai',namespace:'legacy-ai'}));
      b.onLoad({filter:/.*/,namespace:'legacy-ai'},()=>({contents:
        'export {EventStream} from '+JSON.stringify(path.join(legacyRoot,'utils/event-stream.js'))+';'+
        'export {validateToolArguments} from '+JSON.stringify(path.join(legacyRoot,'utils/validation.js'))+';'+
        'import {streamSimple as c} from "advisor-pi-completions";'+
        'import {streamSimple as r} from "advisor-pi-responses";'+
        'import {streamSimple as a} from "advisor-pi-anthropic";'+
        'export function streamSimple(m,ctx,o){const f={"openai-completions":c,"openai-responses":r,"anthropic-messages":a}[m.api];if(!f)throw Error("unsupported_protocol");return f(m,ctx,o);}',resolveDir:profile}));
    }
  }}]});
  for(const output of Object.values(result.metafile.outputs))for(const i of output.imports)if(i.external&&!builtinModules.includes(i.path)&&!i.path.startsWith('node:'))throw Error('unbundled_dependency:'+i.path);
  const code=result.outputFiles[0].contents;const sha=crypto.createHash('sha256').update(code).digest('hex');
  const id='pi-'+core[1]+'-'+sha.slice(0,12),entry=id+'.cjs';
  const manifest={schema:'advisor-engine/1',id,pi_version:core[1],sdk_package:core[0],node_min:nodeMin,entry,sha256:sha,assistant:true,lock_sha256:crypto.createHash('sha256').update(fs.readFileSync(path.join(profile,'package-lock.json'))).digest('hex')};
  const file=path.join(root,'engines',entry);
  if(fs.existsSync(file)&&crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex')!==sha)throw Error('immutable_engine_collision');
  fs.writeFileSync(file,code,{mode:0o644});fs.writeFileSync(path.join(root,'engines',id+'.json'),JSON.stringify(manifest,null,2)+'\n');
  built.push(manifest);
  console.log(JSON.stringify({id,bytes:code.length,sha256:sha}));
}

const sorted=[...built].sort((a,b)=>b.pi_version.localeCompare(a.pi_version,undefined,{numeric:true}));
fs.writeFileSync(path.join(root,'engines/catalog.json'),JSON.stringify({schema:'advisor-engine-catalog/1',default:sorted[0].id,profiles:Object.fromEntries(built.map(m=>[m.pi_version,m.id]))},null,2)+'\n');

for(const name of fs.readdirSync(path.join(root,'engines')))fs.chmodSync(path.join(root,'engines',name),0o644);
