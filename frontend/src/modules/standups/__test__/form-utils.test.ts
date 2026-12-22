import { describe, expect, it } from 'vitest';

import { utcOffsetMinutes, westernmostZone } from '../form-utils';

describe('westernmostZone', () => {
  it('picks the zone furthest west and ignores unknown or empty ones', () => {
    expect(
      westernmostZone([
        'Asia/Tokyo',
        null,
        'Not/AZone',
        'America/Los_Angeles',
        'Europe/London',
      ]),
    ).toBe('America/Los_Angeles');
    expect(westernmostZone([null, undefined])).toBeUndefined();
  });

  it('reads half and quarter hour offsets', () => {
    const winter = new Date('2026-12-16T12:00:00Z');
    expect(utcOffsetMinutes('Asia/Kolkata', winter)).toBe(330);
    expect(utcOffsetMinutes('Asia/Kathmandu', winter)).toBe(345);
    expect(utcOffsetMinutes('America/Los_Angeles', winter)).toBe(-480);
    expect(utcOffsetMinutes('UTC', winter)).toBe(0);
  });
});
