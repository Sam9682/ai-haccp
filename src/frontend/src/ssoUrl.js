export const DEFAULT_SSO_URL = 'https://agentic-ai-plateform.com';

// Returns the base URL with surrounding whitespace and trailing slashes removed.
// Unset, empty or whitespace-only input yields DEFAULT_SSO_URL.
export function normalizeSsoBase(configured) {
  if (typeof configured !== 'string') {
    return DEFAULT_SSO_URL;
  }
  const base = configured.trim().replace(/\/+$/, '');
  return base === '' ? DEFAULT_SSO_URL : base;
}

// Returns `${base}/sso/auth?redirect_uri=${encodeURIComponent(callbackUri)}`.
export function buildSsoAuthUrl(configured, callbackUri) {
  return `${normalizeSsoBase(configured)}/sso/auth?redirect_uri=${encodeURIComponent(callbackUri)}`;
}
