import { describe, expect, it } from 'vitest';
import { findNonSyntheticValues } from '../syntheticFixtureCheck';
import { toolTestCases } from '../toolTestData';

const ID = 'call_example_1';
const TIMESTAMP = '2030-01-01T00:00:00+00:00';

const check = ({ args = {}, content = 'ok', id = ID, timestamp = TIMESTAMP, traceback = null }) =>
  findNonSyntheticValues({
    some_tool: [
      {
        tool_call: {
          id,
          type: 'function',
          function: { name: 'some_tool', arguments: JSON.stringify(args) },
        },
        tool_response: { tool_call_id: id, content, timestamp, error_traceback: traceback },
        timestamp,
      },
    ],
  });

describe('tool fixtures', () => {
  it('contain only values that follow the synthetic conventions', () => {
    expect(findNonSyntheticValues(toolTestCases)).toEqual([]);
  });

  it.each([
    ['person name', { content: JSON.stringify({ author_name: 'Sentinel Person' }) }],
    ['device name', { args: { name: 'Sentinel Lamp' } }],
    ['record title', { args: { title: 'Sentinel Title' } }],
    ['address in a list', { args: { origins: ['1 Sentinel Road'] } }],
    ['coordinate', { args: { location: { latitude: 12, longitude: 0 } } }],
    ['coordinate in text', { content: 'Seen near 12.34567' }],
    ['URL', { content: 'See https://sentinel.invalid/path' }],
    ['lookalike URL', { content: 'See https://example.com.sentinel.invalid/' }],
    ['email', { content: 'From sentinel@sentinel.invalid' }],
    ['UUID', { args: { uid: '12345678-1234-4234-8234-123456789abc' } }],
    ['UUID inside a task ID', { args: { id: 'task_12345678-1234-4234-8234-123456789abc' } }],
    ['chat ID', { args: { target_chat_id: 987654321 } }],
    ['phone number', { content: 'Call +99 987 654 321' }],
    ['date', { content: 'Start: 2001-02-03' }],
    ['date starting a task ID', { args: { task_id: 'task_2001-02-03T04:05:06' } }],
    ['timestamp', { timestamp: '2001-02-03T04:05:06+00:00' }],
    ['tool call ID', { id: 'call_SentinelProviderId' }],
    ['value in a traceback', { traceback: 'failed for sentinel@sentinel.invalid' }],
    ['doubly encoded JSON', { args: { metadata_json: JSON.stringify({ name: 'Sentinel' }) } }],
  ])('rejects a sentinel %s', (_kind, input) => {
    expect(check(input)).not.toEqual([]);
  });

  it('reports the location and rule without repeating the value', () => {
    const findings = check({ args: { name: 'Sentinel Lamp' } });

    expect(findings).toEqual([
      'some_tool[0].arguments.name: identifying field without an example marker',
    ]);
  });
});
