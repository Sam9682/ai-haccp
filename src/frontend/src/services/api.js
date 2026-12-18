import axios from 'axios';
import { BASE_PATH } from '../basePath';

const CONFIGURED_API_URL = process.env.REACT_APP_API_URL || '/api';
// Relative API paths follow the app's URL prefix (see basePath.js).
const API_URL = CONFIGURED_API_URL.startsWith('/') ? `${BASE_PATH}${CONFIGURED_API_URL}` : CONFIGURED_API_URL;

const api = axios.create({
  baseURL: API_URL,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Request interceptor for API calls
api.interceptors.request.use(
  (config) => {
    const token = localStorage.getItem('token');
    if (token) {
      config.headers = config.headers || {};
      config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
  },
  (error) => {
    return Promise.reject(error);
  }
);

// Response interceptor for API calls
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      localStorage.removeItem('token');
      delete api.defaults.headers.common['Authorization'];

    }
    return Promise.reject(error);
  }
);

export default api;