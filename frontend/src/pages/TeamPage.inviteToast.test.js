// Invite toast: a created invite whose email failed must warn, not say "sent".
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import TeamPage from './TeamPage';
import { teamAPI } from '../api';
import { toast } from 'sonner';

jest.mock('sonner', () => ({
  toast: { success: jest.fn(), warning: jest.fn(), error: jest.fn() },
}));
jest.mock('../components/Layout', () => ({ Layout: ({ children }) => <div>{children}</div> }));
jest.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u1', email: 'boss@example.com', role: 'admin' } }),
}));
jest.mock('../api', () => ({
  __esModule: true,
  default: {},
  teamAPI: {
    listMembers: jest.fn(),
    listInvitations: jest.fn(),
    invite: jest.fn(),
    updateRole: jest.fn(),
    removeMember: jest.fn(),
    cancelInvitation: jest.fn(),
  },
}));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });

let container;
let root;

beforeEach(() => {
  jest.clearAllMocks();
  teamAPI.listMembers.mockResolvedValue({
    data: [{ id: 'u1', email: 'boss@example.com', role: 'admin', isActive: true }],
  });
  teamAPI.listInvitations.mockResolvedValue({ data: [] });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

const q = (id) => document.querySelector(`[data-testid="${id}"]`);

function type(input, value) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  setter.call(input, value);
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

async function submitInvite(email, responseData) {
  teamAPI.invite.mockResolvedValue({ data: responseData });
  await act(async () => { root.render(<TeamPage />); });
  await flush();
  await act(async () => { q('invite-member-btn').click(); });
  await flush();
  await act(async () => { type(q('invite-email'), email); });
  await act(async () => {
    q('invite-submit').closest('form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });
  await flush();
}

test('email not sent: shows a warning toast and not the success toast', async () => {
  await submitInvite('new@example.com', { id: 'i1', email: 'new@example.com', emailSent: false });
  expect(teamAPI.invite).toHaveBeenCalledWith('new@example.com', 'user');
  expect(toast.warning).toHaveBeenCalledWith(
    'Invitation created for new@example.com, but the email was not sent.',
  );
  expect(toast.success).not.toHaveBeenCalled();
});

test('email sent: shows the success toast', async () => {
  await submitInvite('new@example.com', { id: 'i1', email: 'new@example.com', emailSent: true });
  expect(toast.success).toHaveBeenCalledWith('Invitation sent to new@example.com');
  expect(toast.warning).not.toHaveBeenCalled();
});

test('request fails: shows the error toast, no sent or warning toast', async () => {
  teamAPI.invite.mockRejectedValue({
    response: { data: { detail: 'A user with this email already exists' } },
  });
  await act(async () => { root.render(<TeamPage />); });
  await flush();
  await act(async () => { q('invite-member-btn').click(); });
  await flush();
  await act(async () => { type(q('invite-email'), 'taken@example.com'); });
  await act(async () => {
    q('invite-submit').closest('form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });
  await flush();
  expect(toast.error).toHaveBeenCalledWith('A user with this email already exists');
  expect(toast.success).not.toHaveBeenCalled();
  expect(toast.warning).not.toHaveBeenCalled();
});
