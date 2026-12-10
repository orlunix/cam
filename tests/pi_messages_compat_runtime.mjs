// Real installed Pi adapter, generated CAM config, two synthetic turns, no network.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
const [modulePath, configPath] = process.argv.slice(2);
const { stream } = await import(pathToFileURL(modulePath));
globalThis.fetch = () => { throw new Error('Unexpected network access'); };
const provider = Object.values(JSON.parse(readFileSync(configPath, 'utf8')).providers)[0];
const selected = provider.models[0];
const model = { ...selected, api: selected.api || provider.api, provider: 'camc-ihub',
  baseUrl: provider.baseUrl, compat: { ...provider.compat, ...selected.compat },
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 } };
const event = (type, data) => `event: ${type}\ndata: ${JSON.stringify({ type, ...data })}\n\n`;
function response(tool) {
  return new Response([
    event('message_start', { message: { id: 'fixture', type: 'message', role: 'assistant',
      model: model.id, content: [], usage: { input_tokens: 10, output_tokens: 0 } } }),
    ...(tool ? [
      event('content_block_start', { index: 0, content_block: { type: 'thinking', thinking: '', signature: '' } }),
      event('content_block_delta', { index: 0, delta: { type: 'thinking_delta', thinking: 'fixture reasoning' } }),
      event('content_block_stop', { index: 0 }),
      event('content_block_start', { index: 1, content_block: { type: 'tool_use', id: 'call_fixture', name: 'probe', input: {} } }),
      event('content_block_delta', { index: 1, delta: { type: 'input_json_delta', partial_json: '{}' } }),
      event('content_block_stop', { index: 1 }),
    ] : [
      event('content_block_start', { index: 0, content_block: { type: 'text', text: '' } }),
      event('content_block_delta', { index: 0, delta: { type: 'text_delta', text: 'ok' } }),
      event('content_block_stop', { index: 0 }),
    ]),
    event('message_delta', { delta: { stop_reason: tool ? 'tool_use' : 'end_turn' }, usage: { output_tokens: 5 } }),
    event('message_stop', {}),
  ].join(''), { status: 200, headers: { 'content-type': 'text/event-stream' } });
}
const captured = [];
const options = { apiKey: 'fixture-not-a-real-key', sessionId: 'fixture-session',
  maxRetries: 0, maxTokens: 128, env: {},
  fetch: async (input, init) => {
    const request = new Request(input, init);
    captured.push({ body: await request.json(), headers: request.headers });
    return response(captured.length % 2 === 1);
  } };
for (const enabled of [true, false]) {
  model.compat.allowEmptySignature = enabled;
  const first = { role: 'user', content: 'Run probe', timestamp: 1 };
  const tools = [{ name: 'probe', description: 'fixture', parameters: { type: 'object', properties: {} } }];
  const assistant = await stream(model, { messages: [first], tools }, options).result();
  assert.equal(assistant.stopReason, 'toolUse', assistant.errorMessage);
  const call = assistant.content.find(block => block.type === 'toolCall');
  assert(call);
  const result = { role: 'toolResult', toolCallId: call.id, toolName: call.name,
    content: [{ type: 'text', text: 'result' }], isError: false, timestamp: 2 };
  const next = await stream(model, { messages: [first, assistant, result], tools }, options).result();
  assert.equal(next.stopReason, 'stop', next.errorMessage);
  const request = captured.at(-1);
  const replay = request.body.messages.find(message => message.role === 'assistant');
  assert.equal(replay.content[0].type, enabled ? 'thinking' : 'text');
  if (enabled) assert.equal(replay.content[0].signature, '');
  assert(replay.content.some(block => block.type === 'tool_use'));
  const header = selected.compat.sessionAffinityFormat === 'openrouter' ? 'x-session-id' : 'x-session-affinity';
  assert.equal(request.headers.get(header), 'fixture-session');
}
console.log(JSON.stringify({ adapter: 'anthropic-messages', requests: captured.length,
  unsignedThinkingPreserved: true, optOutReproducesTextConversion: true, toolUsePreserved: true,
  affinityHeaderVerified: true, networkRequests: 0 }));
