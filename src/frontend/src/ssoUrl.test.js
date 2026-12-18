import fs from 'fs';
import path from 'path';
import { buildSsoAuthUrl } from './ssoUrl';

describe('buildSsoAuthUrl', () => {
  const cb = 'https://app.example.com/sso/callback';

  test('defaults to the production SSO URL when unset', () => {
    expect(buildSsoAuthUrl(undefined, cb).startsWith(
      'https://agentic-ai-plateform.com/sso/auth?redirect_uri='
    )).toBe(true);
  });

  test('trailing slash in configured URL does not produce a double slash', () => {
    const url = buildSsoAuthUrl('https://sso.example.com/', cb);
    expect(url.startsWith('https://sso.example.com/sso/auth?redirect_uri=')).toBe(true);
    expect(url.replace('https://', '')).not.toContain('//');
  });
});

describe('configuration files', () => {
  test('.env.example declares REACT_APP_SSO_URL', () => {
    const envPath = path.resolve(process.cwd(), '../../.env.example');
    const lines = fs.readFileSync(envPath, 'utf8').split(/\r?\n/);
    expect(lines).toContain('REACT_APP_SSO_URL=https://agentic-ai-plateform.com');
  });

  test('Login.js no longer references port 8081', () => {
    const loginPath = path.resolve(process.cwd(), 'src/pages/Login.js');
    expect(fs.readFileSync(loginPath, 'utf8')).not.toContain(':8081');
  });
});
