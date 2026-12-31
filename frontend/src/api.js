import axios from 'axios';
import { authRedirectTarget } from './lib/hostRouting';

// Guard against a missing REACT_APP_BACKEND_URL: previously this produced the
// literal string "undefined/api/v1" and every request failed with a confusing
// 404 instead of a clear configuration error.
const BACKEND_URL = (process.env.REACT_APP_BACKEND_URL || '').replace(/\/+$/, '');
// When unset, use a relative URL so the bundle talks to the same origin
// that served it (single-container deploy where the backend serves the SPA).
const API_URL = `${BACKEND_URL}/api/v1`;

const api = axios.create({
  baseURL: API_URL,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Add auth token to requests
api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token');
  // Remember which token this request carried so a late 401 can't wipe a
  // newer session established while the request was in flight.
  config._sentToken = token;
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// Endpoints where a 401 means "wrong credentials", not "session expired".
// The calling page shows its own error for these, so the interceptor must not
// clear the session and hard-reload /login (that wiped the toast).
const AUTH_ENDPOINT_PATTERN = /\/auth\/(login|register|forgot-password|reset-password)\/?(\?.*)?$/;

export function isAuthEndpoint(url) {
  return typeof url === 'string' && AUTH_ENDPOINT_PATTERN.test(url);
}

export function shouldRedirectOnUnauthorized(error) {
  return error?.response?.status === 401 && !isAuthEndpoint(error?.config?.url);
}

/** True when the request was sent with a token other than the one now stored. */
export function isStaleSessionError(error) {
  const config = error?.config;
  if (!config || !Object.prototype.hasOwnProperty.call(config, '_sentToken')) return false;
  let current = null;
  try { current = localStorage.getItem('token'); } catch { /* ignore */ }
  return config._sentToken !== current;
}

// Handle auth errors
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (shouldRedirectOnUnauthorized(error) && !isStaleSessionError(error)) {
      localStorage.removeItem('token');
      localStorage.removeItem('user');
      // On the landing host a cross-host navigation to the app host is (or will
      // be) in flight; a landing-origin /login reload would override it.
      if (!authRedirectTarget()) window.location.href = '/login';
    }
    return Promise.reject(error);
  }
);

// Auth API
export const authAPI = {
  login: (email, password) => api.post('/auth/login', { email, password }),
  register: (data) => api.post('/auth/register', data),
  getMe: () => api.get('/auth/me'),
  logout: () => api.post('/auth/logout'),
  forgotPassword: (email) => api.post('/auth/forgot-password', { email }),
  resetPassword: (token, password) => api.post('/auth/reset-password', { token, password }),
};

// Contracts API
export const contractsAPI = {
  list: (params) => api.get('/contracts', { params }),
  get: (id) => api.get(`/contracts/${id}`),
  upload: (formData) => api.post('/contracts', formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
  }),
  bulkUpload: (formData) => api.post('/contracts/bulk', formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
  }),
  update: (id, data) => api.patch(`/contracts/${id}`, data),
  delete: (id) => api.delete(`/contracts/${id}`),
  chat: (id, question) => api.post(`/contracts/${id}/chat`, { question }),
  getText: (id) => api.get(`/contracts/${id}/text`),
  getFile: (id) => api.get(`/contracts/${id}/file`),
};

// Team API
export const teamAPI = {
  listMembers: () => api.get('/team/members'),
  listInvitations: () => api.get('/team/invitations'),
  invite: (email, role) => api.post('/team/invite', { email, role }),
  cancelInvitation: (id) => api.delete(`/team/invitations/${id}`),
  updateRole: (memberId, role) => api.patch(`/team/members/${memberId}/role`, { role }),
  removeMember: (memberId) => api.delete(`/team/members/${memberId}`),
  // Public (no auth): the invite token is the credential. It always travels in
  // a POST body, never a query string, so it stays out of API access logs.
  previewInvite: (token) => api.post('/team/accept-invite/preview', { token }),
  // payload: { token, password, firstName?, lastName? } (see lib/inviteFlow.mjs)
  acceptInvite: (payload) => api.post('/team/accept-invite', payload),
};

// Dashboard API
export const dashboardAPI = {
  getStats: () => api.get('/dashboard/stats'),
  getActivity: () => api.get('/dashboard/activity'),
};

// Alerts API
export const alertsAPI = {
  getSettings: () => api.get('/alerts/settings'),
  updateSettings: (alertDays, emailEnabled) => 
    api.put('/alerts/settings', { alertDays, emailEnabled }),
  getExpiring: (days = 30) => api.get('/alerts/expiring', { params: { days } }),
  checkAndSend: () => api.post('/alerts/check-and-send'),
  getHistory: (limit = 50) => api.get('/alerts/history', { params: { limit } }),
};

// Contract Versions API
export const versionsAPI = {
  getVersions: (contractId) => api.get(`/contracts/${contractId}/versions`),
  getVersion: (contractId, versionNum) => api.get(`/contracts/${contractId}/versions/${versionNum}`),
  restore: (contractId, versionNum) => api.post(`/contracts/${contractId}/restore/${versionNum}`),
};

// Templates API
export const templatesAPI = {
  list: (params) => api.get('/templates', { params }),
  get: (id) => api.get(`/templates/${id}`),
  getDefault: () => api.get('/templates/default'),
  create: (data) => api.post('/templates', data),
  delete: (id) => api.delete(`/templates/${id}`),
};

// Export API
export const exportAPI = {
  contractPDF: (contractId) => api.get(`/export/contract/${contractId}/pdf`, { responseType: 'blob' }),
  analyticsPDF: () => api.get('/export/analytics/pdf', { responseType: 'blob' }),
};

// Analytics API
export const analyticsAPI = {
  getOverview: () => api.get('/analytics/overview'),
  compare: (id1, id2) => api.get(`/analytics/contracts/${id1}/compare/${id2}`),
};

// Workflow API
export const workflowAPI = {
  getStates: () => api.get('/contracts/workflow/states'),
  performAction: (contractId, action, comment) =>
    api.post(`/contracts/${contractId}/workflow/${action}`, null, { params: { comment } }),
  getHistory: (contractId) => api.get(`/contracts/${contractId}/workflow/history`),
};

// Notifications API
export const notificationsAPI = {
  list: (limit = 30) => api.get('/notifications', { params: { limit } }),
  unreadCount: () => api.get('/notifications/unread-count'),
  markRead: (id) => api.post(`/notifications/${id}/read`),
  markAllRead: () => api.post('/notifications/read-all'),
};

// Audit API
export const auditAPI = {
  list: (params) => api.get('/audit', { params }),
};

// Billing API
export const billingAPI = {
  getSubscription: () => api.get('/billing/subscription'),
  getCapabilities: () => api.get('/billing/capabilities'),
  // Checkout by plan + interval; the server maps it to one of its six Stripe prices.
  createCheckout: ({ planId, interval = 'monthly' }, successUrl, cancelUrl) =>
    api.post('/billing/checkout', { planId, interval, successUrl, cancelUrl }),
  getConfig: () => api.get('/billing/config'),
  createPortal: (returnUrl) => api.post('/billing/portal', { returnUrl }),
  getPlans: () => api.get('/billing/plans'),
};

export default api;
