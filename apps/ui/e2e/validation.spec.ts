// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Unit tests for the IP/CIDR validators in src/lib/validation.ts, run as a
 * browserless Playwright spec (the repo has no separate unit-test runner).
 * These mirror the backend's `ipaddress` semantics: `ip_address` for bare
 * IPs, `ip_network(strict=False)` for CIDR.
 */

import { test, expect } from '@playwright/test';

import { isValidIp, isValidIpOrCidr, isValidIpv4, isValidIpv6 } from '../src/lib/validation';

test.describe('isValidIpv4', () => {
  test('accepts dotted quads', () => {
    for (const value of ['0.0.0.0', '10.0.0.1', '192.168.1.254', '255.255.255.255']) {
      expect(isValidIpv4(value), value).toBe(true);
    }
  });

  test('rejects malformed addresses', () => {
    for (const value of [
      '',
      '10.0.0',
      '10.0.0.0.1',
      '256.1.1.1',
      '10.0.0.-1',
      '10.0.0.01a',
      '10.0.0.1/24',
      'example.com',
    ]) {
      expect(isValidIpv4(value), value).toBe(false);
    }
  });
});

test.describe('isValidIpv6', () => {
  test('accepts full and compressed forms', () => {
    for (const value of ['2001:db8:0:0:0:0:0:1', '2001:db8::1', '::1', '::', 'fe80::a:b:c:d']) {
      expect(isValidIpv6(value), value).toBe(true);
    }
  });

  test('accepts embedded IPv4 tails', () => {
    for (const value of ['::ffff:192.168.0.1', '2001:db8::192.168.0.1', '::192.168.0.1']) {
      expect(isValidIpv6(value), value).toBe(true);
    }
  });

  test('rejects malformed forms', () => {
    for (const value of [
      '',
      ':::',
      '2001:db8:::1',
      '2001::db8::1', // two compressions
      '2001:db8:0:0:0:0:0:0:1', // too many groups
      '2001:db8::zzzz',
      '2001:db8::1::',
      '::ffff:999.1.1.1', // bad embedded IPv4
      '1:2:3:4:5:6:7:8:9',
    ]) {
      expect(isValidIpv6(value), value).toBe(false);
    }
  });
});

test.describe('isValidIp', () => {
  test('accepts either family, rejects CIDR and junk', () => {
    expect(isValidIp('10.1.2.3')).toBe(true);
    expect(isValidIp('2001:db8::1')).toBe(true);
    expect(isValidIp('10.1.2.3/32')).toBe(false);
    expect(isValidIp('not-an-ip')).toBe(false);
  });
});

test.describe('isValidIpOrCidr', () => {
  test('accepts bare IPs and valid prefixes', () => {
    for (const value of [
      '10.0.0.1',
      '10.0.0.0/8',
      '192.168.1.1/32',
      '0.0.0.0/0',
      '2001:db8::/32',
      '2001:db8::1/128',
      '::/0',
    ]) {
      expect(isValidIpOrCidr(value), value).toBe(true);
    }
  });

  test('rejects out-of-range or malformed prefixes', () => {
    for (const value of [
      '10.0.0.0/33',
      '10.0.0.0/-1',
      '10.0.0.0/1a',
      '10.0.0.0/',
      '2001:db8::/129',
      'example.com/24',
    ]) {
      expect(isValidIpOrCidr(value), value).toBe(false);
    }
  });
});
