import { describe, expect, it } from 'vitest';
import {
  initialInputDrafts,
  zonedDateTime,
  inputResponse,
  validateInput,
} from '../extensionInputs.js';

it('sends exact integers only within the safe range', () => {
  const request = {
    payload: { requestedSchema: { properties: { id: { type: 'integer' } } } },
  };
  for (const id of ['42', '9007199254740991', '-9007199254740991']) {
    expect(validateInput(request, { id })).toEqual({});
    expect(inputResponse(request, { id }).content.id).toBe(Number(id));
  }
  for (const id of [
    '1.5',
    '1.0000000000000001',
    '9007199254740992',
    '9007199254740993',
    '-9007199254740993',
  ]) {
    expect(validateInput(request, { id }).id).toBeTruthy();
    expect(() => inputResponse(request, { id })).toThrow();
  }

  const choices = JSON.parse(
    '[42,9007199254740992,9007199254740993,-9007199254740993]',
  );
  request.payload.requestedSchema.properties = {
    one: { type: 'integer', oneOf: choices.map((value) => ({ const: value })) },
    many: { type: 'array', items: { type: 'integer', enum: choices } },
  };
  for (const drafts of [{ one: '2' }, { many: ['0', '3'] }]) {
    expect(Object.keys(validateInput(request, drafts))).toEqual(
      Object.keys(drafts),
    );
    expect(() => inputResponse(request, drafts)).toThrow();
  }
  const valid = { one: '0', many: ['0'] };
  expect(validateInput(request, valid)).toEqual({});
  expect(inputResponse(request, valid).content).toEqual({
    one: 42,
    many: [42],
  });
});

describe('Extension input date and time', () => {
  it.each([
    ['2026-07-01T09:30', 'Europe/Berlin', '2026-07-01T09:30:00+02:00'],
    ['2026-01-15T09:30:15', 'Europe/Berlin', '2026-01-15T09:30:15+01:00'],
    ['2026-01-15T09:30', 'America/St_Johns', '2026-01-15T09:30:00-03:30'],
    ['2026-03-08T01:30', 'America/New_York', '2026-03-08T01:30:00-05:00'],
    ['2026-03-08T02:30', 'America/New_York', ''],
    ['2026-03-08T03:30', 'America/New_York', '2026-03-08T03:30:00-04:00'],
    ['2026-03-29T02:30', 'Europe/Berlin', ''],
    ['2026-10-04T02:15', 'Australia/Lord_Howe', ''],
    ['2026-01-15', 'UTC', ''],
  ])('reads the wall time %s in %s as %s', (text, timeZone, expected) => {
    expect(zonedDateTime(text, timeZone)).toBe(expected);
  });

  it('identifies a skipped minute in the application time zone', () => {
    const request = {
      payload: {
        requestedSchema: {
          properties: { when: { type: 'string', format: 'date-time' } },
        },
      },
    };
    const options = { timeZone: 'America/New_York' };
    const drafts = { when: '2026-03-08T02:30' };
    expect(validateInput(request, drafts, options).when).toContain(
      options.timeZone,
    );
    expect(() => inputResponse(request, drafts, 'accept', options)).toThrow();
  });

  it.each([
    ['2026-07-01T07:30:42.250Z', '2026-07-01T09:30'],
    ['2026-10-25T02:30:00+02:00', '2026-10-25T02:30'],
    ['2026-10-25T02:30:00+01:00', '2026-10-25T02:30'],
  ])('shows and preserves the exact default instant %s', (instant, wall) => {
    const request = {
      kind: 'elicitation',
      payload: {
        requestedSchema: {
          properties: {
            when: {
              type: 'string',
              format: 'date-time',
              minLength: 20,
              default: instant,
            },
          },
        },
      },
    };
    const options = { timeZone: 'Europe/Berlin' };
    const drafts = initialInputDrafts(request, options);
    expect(drafts).toEqual({ when: wall });
    expect(validateInput(request, drafts, options)).toEqual({});
    expect(inputResponse(request, drafts, 'accept', options).content).toEqual({
      when: instant,
    });
  });
});
