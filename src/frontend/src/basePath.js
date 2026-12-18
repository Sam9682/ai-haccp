// URL prefix the app is served under, e.g. "/admin/ai-haccp" behind the platform
// reverse proxy. Set at build time through PUBLIC_URL (APP_BASE_PATH in
// docker-compose). The prefix is only used when the current URL actually carries
// it, so the same build also works when opened at the root of its own port.
const configured = (process.env.PUBLIC_URL || '').replace(/\/+$/, '');
const path = window.location.pathname;

export const BASE_PATH =
  configured.startsWith('/') && (path === configured || path.startsWith(`${configured}/`))
    ? configured
    : '';
