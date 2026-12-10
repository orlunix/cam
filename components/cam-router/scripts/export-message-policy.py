#!/usr/bin/env python3
"""Export literal message UI policy without importing or executing camc."""
import argparse,ast,json
from pathlib import Path

def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--check',action='store_true');args=parser.parse_args()
    workspace=Path(__file__).resolve().parents[1];source=workspace.parents[1]/'src/camc_pkg'
    names=['_MSG_SCHEMA','_MSG_PROMPT_CHARS','_MSG_TUI_PROMPT_PREFIXES','_MSG_GENERIC_BUSY_RE','_MSG_HRULE_RE','_MSG_STATUS_BAR_RE','_MSG_SUBMIT_DELAY_DEFAULT','_MSG_REPLY_INSTRUCTION']
    result={}
    for node in ast.parse((source/'cli.py').read_text()).body:
        if isinstance(node,ast.Assign):
            for target in node.targets:
                if isinstance(target,ast.Name) and target.id in names:
                    value=node.value.args[0] if isinstance(node.value,ast.Call) else node.value
                    result[target.id]=ast.literal_eval(value)
        elif isinstance(node,ast.FunctionDef) and node.name in ('_msg_wait_loop','_msg_wait_ledger'):
            defaults=dict(zip([p.arg for p in node.args.args][-len(node.args.defaults):],node.args.defaults))
            for key in ('poll','stable_for'):
                if key in defaults:result[node.name+'.'+key]=ast.literal_eval(defaults[key])
        elif isinstance(node,ast.FunctionDef) and node.name=='cmd_msg':
            for item in ast.walk(node):
                if isinstance(item,ast.Call) and isinstance(item.func,ast.Attribute) and item.func.attr=='write':
                    result['usage']=ast.literal_eval(item.args[0])
    for node in ast.parse((source/'transport.py').read_text()).body:
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='FAST_PROMPT_SUBMIT_DELAY' for t in node.targets):result['fast_submit_delay']=ast.literal_eval(node.value)
    assert set(names).issubset(result)
    text=json.dumps(result,ensure_ascii=False,indent=2)+'\n';path=workspace/'crates/cam-core/assets/message-policy.json'
    if args.check:
        if not path.exists() or path.read_text()!=text:raise SystemExit('Message policy drift; run export-message-policy.py')
    else:path.write_text(text)
if __name__=='__main__':main()
