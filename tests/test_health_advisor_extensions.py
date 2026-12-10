"""Advisor-owned extensions and SDK adapter contracts, without paid calls."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from advisor_test_support import ADVISOR_SOURCE, CAMC_SOURCE, ENTRY, HELPER
from advisor import core as health
from advisor.adapters import camc as camc_adapter
from advisor import extensions


class ExtensionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='advisor-ext-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.owned = self.root / 'advisor'
        self.owned.mkdir(mode=0o700)
        self.cfg = dict(health.DEFAULTS, home=str(self.root), report_dir=str(self.root / 'reports'),
                        enabled=True, extensions=dict(root=str(self.owned)),
                        model_timeout_seconds=3)
        self.payload = dict(prompt='Review only the supplied facts.',
                            evidence=dict(findings=[dict(id='server/down')]))

    def write(self, relative, content):
        target = self.owned / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        target.chmod(0o600)
        return target

    def node(self):
        node = os.environ.get('CAM_HEALTH_TEST_NODE', '/opt/cam/shared/tools/node/latest/bin/node')
        if not Path(node).exists():
            self.skipTest('compatible Node runtime unavailable')
        return node

    def test_default_does_not_inherit_camc_home_or_project_skills(self):
        for folder in ('.claude/skills', '.codex/skills', '.cam/skills', '.agents/skills'):
            target = self.root / folder / 'foreign/SKILL.md'
            target.parent.mkdir(parents=True)
            target.write_text('DO NOT IMPORT THIS')
        loaded = extensions.load(self.cfg)
        self.assertEqual('', loaded['instructions'])
        self.assertEqual([], loaded['plugins'])

    def test_only_explicit_owned_skills_and_plugins_are_loaded(self):
        self.write('skills/health/SKILL.md', 'Selected rule')
        self.write('skills/ignored/SKILL.md', 'Ignored rule')
        self.write('plugins/review/plugin.json', json.dumps(dict(schema='advisor-plugin/1', prompt_files=['rules.md'])))
        self.write('plugins/review/rules.md', 'Plugin rule')
        self.cfg['extensions'].update(skills=['health'], plugins=['review'])
        first = extensions.load(self.cfg)
        self.assertIn('Selected rule', first['instructions'])
        self.assertIn('Plugin rule', first['instructions'])
        self.assertNotIn('Ignored rule', first['instructions'])
        self.write('skills/health/SKILL.md', 'Edited rule')
        self.assertNotEqual(first['fingerprint'], extensions.load(self.cfg)['fingerprint'])

    def test_escape_symlink_and_missing_explicit_skill_fail_closed(self):
        self.cfg['extensions']['skills'] = ['missing']
        with self.assertRaises(OSError):
            extensions.load(self.cfg)
        target = self.root / 'foreign.md'
        target.write_text('Not owned by Advisor')
        self.write('skills/missing/placeholder', '')
        (self.owned / 'skills/missing/SKILL.md').symlink_to(target)
        with self.assertRaises(ValueError):
            extensions.load(self.cfg)
        with self.assertRaises(ValueError):
            extensions.confined(str(self.owned), '../foreign.md')

    def test_invalid_harness_and_extension_names(self):
        for update in (dict(harness={'type':'unknown'}), dict(harness={'node':'node'}),
                       dict(extensions={'skills':['../bad']}), dict(extensions={'plugins':[{}]}),
                       dict(extensions={'root':'relative-to-terminal'})):
            with self.assertRaises(ValueError):
                extensions.options(dict(self.cfg, **update))

    def fake_sdk(self, kind):
        package = self.root / (kind + '-sdk')
        package.mkdir()
        name = '@anthropic-ai/claude-agent-sdk' if kind == 'claude' else '@openai/codex-sdk'
        (package / 'package.json').write_text(json.dumps(dict(name=name, version='fixture',
                                                            type='module', main='index.mjs')))
        value = json.dumps(dict(summary='ok', findings=[]))
        if kind == 'claude':
            code = '''export async function* query({prompt,options:o}) {
if(o.settingSources.length || o.plugins.length || o.tools.length || o.maxTurns!==1 ||
   o.disallowedTools[0]!=='*' || o.persistSession!==false || o.cwd!==process.cwd()) throw Error('isolation');
if(!o.systemPrompt.includes('dynamic plugin')) throw Error('plugin missing');
yield {type:'result',subtype:'success',is_error:false,result:%s};
}''' % json.dumps(value)
        else:
            code = '''export class Codex {
 constructor(o) {if(!o.env.CODEX_HOME.startsWith(process.cwd()) || o.config.features.shell_tool!==false) throw Error('isolation');}
 startThread(o) {
 if(o.sandboxMode!=='read-only' || o.networkAccessEnabled!==false || o.webSearchMode!=='disabled') throw Error('isolation');
 return {run:async (prompt,options)=>{
 if(!options.signal || !prompt.includes('dynamic plugin')) throw Error('plugin missing');
 return {finalResponse:%s,items:[{type:'agent_message'}]};}};
 }}''' % json.dumps(value)
        (package / 'index.mjs').write_text(code)
        self.write('plugins/dynamic/plugin.json', json.dumps(dict(schema='advisor-plugin/1', module='index.mjs')))
        self.write('plugins/dynamic/index.mjs', "export function instructions(e) {return 'dynamic plugin';}")
        self.cfg['extensions']['plugins'] = ['dynamic']
        self.cfg['harness'] = dict(type=kind, node=self.node(), sdk_dir=str(package))
        self.cfg['model'] = dict(id='fixture', api='anthropic-messages' if kind=='claude' else 'openai-responses',
            base_url='https://unused.invalid/v1', context_window=32768, keyless=True)

    def test_optional_claude_sdk_adapter_contract_and_plugin(self):
        self.fake_sdk('claude')
        result = health.model_review(self.cfg, self.payload)
        self.assertEqual('ok', result['assessment']['summary'])
        self.assertEqual('claude:fixture', result['sdk_version'])

    def test_optional_codex_sdk_adapter_contract_and_plugin(self):
        self.fake_sdk('codex')
        result = health.model_review(self.cfg, self.payload)
        self.assertEqual('ok', result['assessment']['summary'])
        self.assertEqual('codex:fixture', result['sdk_version'])

    def test_custom_harness_and_hung_plugin_are_bounded(self):
        entry = self.write('plugins/custom/harness.mjs', '''export async function review(input) {
return {assessment:{summary:'custom',findings:[]},usage:null,sdk_version:'custom-fixture'};
}''')
        self.cfg['harness'] = dict(type='custom', node=self.node(), entry=str(entry))
        self.cfg['model'] = dict(id='fixture', api='openai-responses', base_url='https://unused.invalid/v1',
                                context_window=32768, keyless=True)
        self.assertEqual('custom', health.model_review(self.cfg, self.payload)['assessment']['summary'])
        self.write('plugins/hung/plugin.json', json.dumps(dict(schema='advisor-plugin/1', module='index.mjs')))
        self.write('plugins/hung/index.mjs', 'export function instructions(){while(true){}}')
        self.cfg['extensions']['plugins'] = ['hung']
        self.cfg['model_timeout_seconds'] = .3
        with self.assertRaises(TimeoutError):
            health.model_review(self.cfg, self.payload)


if __name__ == '__main__':
    unittest.main()
