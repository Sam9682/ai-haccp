import React, { useState, useEffect, useCallback } from 'react';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Divider,
  FormControlLabel,
  FormGroup,
  IconButton,
  MenuItem,
  Paper,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography
} from '@mui/material';
import { Add as AddIcon, Edit as EditIcon, Delete as DeleteIcon } from '@mui/icons-material';
import { useLanguage } from '../contexts/LanguageContext';
import { useAuth } from '../services/AuthContext';
import { t } from '../translations/translations';
import api from '../services/api';

const ROLES = ['admin', 'manager', 'user'];

const HACCP_ACCESS_KEY = { admin: 'haccpAccessAdmin', manager: 'haccpAccessManager', user: 'haccpAccessUser' };

// Same order as SUPPORTED_SCOPES in src/backend/oauth/settings.py
const MCP_SCOPES = [
  'haccp.profile.read',
  'haccp.config.read',
  'haccp.config.write',
  'haccp.records.read',
  'haccp.records.write',
  'haccp.incidents.read',
  'haccp.incidents.write',
  'haccp.records.correct',
  'haccp.export',
  'haccp.audit.read',
];
const EMPTY_FORM = { name: '', email: '', password: '', role: 'user', is_active: true, mcp_scopes: [...MCP_SCOPES] };

const errorText = (error, fallback) => {
  const detail = error.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map((d) => d.msg).join(', ');
  return fallback;
};

export default function UserManagement() {
  const { language } = useLanguage();
  const { user: currentUser } = useAuth();
  const [users, setUsers] = useState([]);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState({ type: '', text: '' });
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState(null);
  const [form, setForm] = useState(EMPTY_FORM);
  const [dialogError, setDialogError] = useState('');
  const [toDelete, setToDelete] = useState(null);

  const fetchUsers = useCallback(async () => {
    try {
      const response = await api.get('/admin/users');
      setUsers(response.data);
    } catch (error) {
      setMessage({ type: 'error', text: errorText(error, t('userLoadError', language)) });
    } finally {
      setLoading(false);
    }
  }, [language]);

  useEffect(() => {
    fetchUsers();
  }, [fetchUsers]);

  const openCreate = () => {
    setEditing(null);
    setForm(EMPTY_FORM);
    setDialogError('');
    setDialogOpen(true);
  };

  const openEdit = (u) => {
    setEditing(u);
    setForm({
      name: u.name, email: u.email, password: '', role: u.role, is_active: u.is_active,
      mcp_scopes: u.mcp_scopes || [],
    });
    setDialogError('');
    setDialogOpen(true);
  };

  const handleSave = async () => {
    const payload = {
      name: form.name, email: form.email, role: form.role, is_active: form.is_active,
      mcp_scopes: form.mcp_scopes,
    };
    if (form.password) payload.password = form.password;
    try {
      if (editing) {
        await api.put(`/admin/users/${editing.id}`, payload);
        setMessage({ type: 'success', text: t('userUpdated', language) });
      } else {
        await api.post('/admin/users', payload);
        setMessage({ type: 'success', text: t('userCreated', language) });
      }
      setDialogOpen(false);
      fetchUsers();
    } catch (error) {
      setDialogError(errorText(error, t('userSaveError', language)));
    }
  };

  const handleDelete = async () => {
    try {
      await api.delete(`/admin/users/${toDelete.id}`);
      setMessage({ type: 'success', text: t('userDeleted', language) });
      fetchUsers();
    } catch (error) {
      setMessage({ type: 'error', text: errorText(error, t('userDeleteError', language)) });
    } finally {
      setToDelete(null);
    }
  };

  const toggleScope = (scope) => {
    const has = form.mcp_scopes.includes(scope);
    setForm({
      ...form,
      mcp_scopes: has ? form.mcp_scopes.filter((s) => s !== scope) : [...form.mcp_scopes, scope],
    });
  };

  const allScopes = form.mcp_scopes.length === MCP_SCOPES.length;

  const canSave = form.name && form.email && (editing || form.password.length >= 8);

  if (loading) {
    return <Typography>{t('loading', language)}</Typography>;
  }

  return (
    <Box>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 2 }}>
        <Typography variant="h4">{t('userManagement', language)}</Typography>
        <Button variant="contained" startIcon={<AddIcon />} onClick={openCreate}>
          {t('addUser', language)}
        </Button>
      </Box>

      {message.text && (
        <Alert severity={message.type} sx={{ mb: 2 }} onClose={() => setMessage({ type: '', text: '' })}>
          {message.text}
        </Alert>
      )}

      <TableContainer component={Paper}>
        <Table>
          <TableHead>
            <TableRow>
              <TableCell>{t('name', language)}</TableCell>
              <TableCell>{t('emailAddress', language)}</TableCell>
              <TableCell>{t('role', language)}</TableCell>
              <TableCell>{t('status', language)}</TableCell>
              <TableCell>{t('mcpPermissions', language)}</TableCell>
              <TableCell align="right">{t('actions', language)}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {users.map((u) => (
              <TableRow key={u.id}>
                <TableCell>{u.name}</TableCell>
                <TableCell>{u.email}</TableCell>
                <TableCell>{u.role}</TableCell>
                <TableCell>
                  <Chip
                    size="small"
                    color={u.is_active ? 'success' : 'default'}
                    label={u.is_active ? t('active', language) : t('inactive', language)}
                  />
                </TableCell>
                <TableCell>
                  <Tooltip
                    title={(u.mcp_scopes || []).map((s) => t(`scope.${s}`, language)).join(' • ') || '—'}
                  >
                    <Chip size="small" variant="outlined"
                      label={`${(u.mcp_scopes || []).length} / ${MCP_SCOPES.length}`} />
                  </Tooltip>
                </TableCell>
                <TableCell align="right">
                  <IconButton aria-label={t('edit', language)} onClick={() => openEdit(u)}>
                    <EditIcon />
                  </IconButton>
                  <IconButton
                    aria-label={t('delete', language)}
                    color="error"
                    disabled={u.id === currentUser?.id}
                    onClick={() => setToDelete(u)}
                  >
                    <DeleteIcon />
                  </IconButton>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>

      <Dialog open={dialogOpen} onClose={() => setDialogOpen(false)} fullWidth maxWidth="sm">
        <DialogTitle>{editing ? t('editUser', language) : t('addUser', language)}</DialogTitle>
        <DialogContent>
          {dialogError && <Alert severity="error" sx={{ mb: 2 }}>{dialogError}</Alert>}
          <TextField
            margin="normal" fullWidth required label={t('name', language)}
            value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })}
          />
          <TextField
            margin="normal" fullWidth required type="email" label={t('emailAddress', language)}
            value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })}
          />
          <TextField
            margin="normal" fullWidth type="password" required={!editing}
            label={t('password', language)}
            helperText={editing ? t('passwordKeepHint', language) : t('passwordMinHint', language)}
            value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })}
            autoComplete="new-password"
          />
          <TextField
            margin="normal" fullWidth select label={t('role', language)}
            value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value })}
          >
            {ROLES.map((r) => <MenuItem key={r} value={r}>{r}</MenuItem>)}
          </TextField>
          <Alert severity="info" sx={{ mt: 1, mb: 1 }}>
            {t(HACCP_ACCESS_KEY[form.role] || 'haccpAccessUser', language)}
          </Alert>
          <FormControlLabel
            control={
              <Switch
                checked={form.is_active}
                onChange={(e) => setForm({ ...form, is_active: e.target.checked })}
              />
            }
            label={t('active', language)}
          />
          <Divider sx={{ my: 2 }} />
          <Typography variant="subtitle1">{t('mcpPermissions', language)}</Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
            {t('mcpPermissionsHint', language)}
          </Typography>
          <FormControlLabel
            control={
              <Checkbox
                checked={allScopes}
                indeterminate={!allScopes && form.mcp_scopes.length > 0}
                onChange={() => setForm({ ...form, mcp_scopes: allScopes ? [] : [...MCP_SCOPES] })}
              />
            }
            label={t('selectAll', language)}
          />
          <FormGroup sx={{ pl: 2 }}>
            {MCP_SCOPES.map((scope) => (
              <FormControlLabel
                key={scope}
                control={
                  <Checkbox
                    size="small"
                    checked={form.mcp_scopes.includes(scope)}
                    onChange={() => toggleScope(scope)}
                  />
                }
                label={t(`scope.${scope}`, language)}
              />
            ))}
          </FormGroup>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDialogOpen(false)}>{t('cancel', language)}</Button>
          <Button variant="contained" onClick={handleSave} disabled={!canSave}>
            {t('save', language)}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog open={Boolean(toDelete)} onClose={() => setToDelete(null)}>
        <DialogTitle>{t('deleteUser', language)}</DialogTitle>
        <DialogContent>
          <DialogContentText>
            {t('deleteUserConfirm', language)} {toDelete?.email}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setToDelete(null)}>{t('cancel', language)}</Button>
          <Button color="error" variant="contained" onClick={handleDelete}>{t('delete', language)}</Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
