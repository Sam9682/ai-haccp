import React from 'react';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import Login from './Login';
import { BASE_PATH } from '../basePath';

const mockLogin = jest.fn();
const mockSsoLogin = jest.fn();
const mockNavigate = jest.fn();

jest.mock('react-router-dom', () => ({
  ...jest.requireActual('react-router-dom'),
  useNavigate: () => mockNavigate,
}));

jest.mock('../services/AuthContext', () => ({
  useAuth: () => ({ login: mockLogin, ssoLogin: mockSsoLogin, user: null }),
}));

jest.mock('../contexts/LanguageContext', () => ({
  useLanguage: () => ({ language: 'en' }),
}));

jest.mock('../components/LanguageSwitcher', () => () => null);

describe('Login with SSO redirect (bug condition exploration)', () => {
  const originalLocation = window.location;
  const originalEnv = process.env.REACT_APP_SSO_URL;

  beforeEach(() => {
    delete window.location;
    window.location = { origin: 'https://app.example.test', href: '', pathname: '/login' };
  });

  afterEach(() => {
    window.location = originalLocation;
    if (originalEnv === undefined) {
      delete process.env.REACT_APP_SSO_URL;
    } else {
      process.env.REACT_APP_SSO_URL = originalEnv;
    }
  });

  // Validates: Requirements 1.1, 1.2, 2.1
  test('redirects to the configured REACT_APP_SSO_URL', () => {
    process.env.REACT_APP_SSO_URL = 'https://sso.example.test';

    render(
      <MemoryRouter initialEntries={['/login']}>
        <Login />
      </MemoryRouter>
    );
    fireEvent.click(screen.getByText('Login with SSO'));

    expect(window.location.href).toMatch(
      /^https:\/\/sso\.example\.test\/sso\/auth\?redirect_uri=/
    );
  });
});

describe('Login with SSO redirect (preservation)', () => {
  const originalLocation = window.location;

  beforeEach(() => {
    delete window.location;
    window.location = { origin: 'https://app.example.test', href: '', pathname: '/login' };
  });

  afterEach(() => {
    window.location = originalLocation;
  });

  // Validates: Requirements 3.1
  test('redirect_uri query parameter decodes to origin + BASE_PATH + /sso/callback', () => {
    render(
      <MemoryRouter initialEntries={['/login']}>
        <Login />
      </MemoryRouter>
    );
    fireEvent.click(screen.getByText('Login with SSO'));

    const target = new URL(window.location.href);
    expect(target.pathname).toBe('/sso/auth');
    expect(target.searchParams.get('redirect_uri')).toBe(
      `https://app.example.test${BASE_PATH}/sso/callback`
    );
  });
});

describe('Login auth flows (preservation)', () => {
  beforeEach(() => {
    mockLogin.mockReset();
    mockSsoLogin.mockReset();
    mockNavigate.mockReset();
  });

  // Validates: Requirements 3.2
  test('URL with sso_token calls ssoLogin and navigates to / on success', async () => {
    mockSsoLogin.mockResolvedValue({ success: true });

    render(
      <MemoryRouter initialEntries={['/login?sso_token=abc123']}>
        <Login />
      </MemoryRouter>
    );

    await waitFor(() => expect(mockSsoLogin).toHaveBeenCalledWith('abc123'));
    await waitFor(() => expect(mockNavigate).toHaveBeenCalledWith('/'));
  });

  // Validates: Requirements 3.3
  test('submitting the email/password form calls login', async () => {
    mockLogin.mockResolvedValue({ success: true });

    render(
      <MemoryRouter initialEntries={['/login']}>
        <Login />
      </MemoryRouter>
    );
    fireEvent.change(document.getElementById('email'), { target: { value: 'a@b.test' } });
    fireEvent.change(document.getElementById('password'), { target: { value: 'secret' } });
    fireEvent.submit(document.getElementById('email').closest('form'));

    await waitFor(() => expect(mockLogin).toHaveBeenCalledWith('a@b.test', 'secret'));
    await waitFor(() => expect(mockNavigate).toHaveBeenCalledWith('/'));
  });
});
